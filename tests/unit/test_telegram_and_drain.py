"""Unit tests for PII-free Telegram summary bot and SIGTERM 30s drain coordinator."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from src.core.config import Settings
from src.core.db import JobRow, TelegramInterruptLogRow
from src.core.schemas.domain import JobState
from src.interfaces.telegram_bot import (
    TelegramLeadSummary,
    TelegramSummaryBot,
    current_lagos_date,
    current_local_date,
    format_digest_summary,
    format_high_priority_alert,
)
from src.queue.worker import DrainCoordinator, LeaseWorker


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def scalar_one(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else self._scalar

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def begin(self) -> _FakeSession:
        return self

    def add(self, obj: Any) -> None:
        if isinstance(obj, TelegramInterruptLogRow):
            self.store["interrupts"].append(obj)

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any) -> _FakeResult:
        sql_str = str(stmt)
        if "FROM telegram_interrupt_log" in sql_str:
            params = stmt.compile().params
            day: date = next(iter(params.values()))
            count = sum(1 for r in self.store["interrupts"] if r.local_date == day)
            return _FakeResult(scalar=count)

        if "FROM jobs" in sql_str:
            jobs: list[JobRow] = self.store["jobs"]
            params = stmt.compile().params
            for key, val in params.items():
                if key.startswith("state"):
                    jobs = [j for j in jobs if j.state == val]
                elif key.startswith("job_id"):
                    jobs = [j for j in jobs if j.job_id == val]
            if len(stmt.selected_columns) == 1 and stmt.selected_columns[0].key == "job_id":
                return _FakeResult(rows=[j.job_id for j in jobs])
            return _FakeResult(rows=jobs)

        return _FakeResult()


def test_telegram_messages_are_strictly_pii_free() -> None:
    lead = TelegramLeadSummary(
        job_id=uuid4(),
        role_title="Staff Platform Engineer (contact alice@example.com)",
        company_name="Acme +2348012345678",
        state=JobState.CAPTCHA_PAUSED,
    )
    alert = format_high_priority_alert(lead, "http://100.64.0.20:3000")
    assert str(lead.job_id) in alert
    assert "http://100.64.0.20:3000/leads/" in alert
    assert "alice@example.com" not in alert
    assert "+2348012345678" not in alert
    assert "[REDACTED]" in alert

    digest = format_digest_summary([lead], "http://100.64.0.20:3000")
    assert "alice@example.com" not in digest
    assert "+2348012345678" not in digest


@pytest.mark.asyncio
async def test_telegram_enforces_durable_lagos_daily_cap() -> None:
    sent_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append({"url": str(request.url)})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    settings = Settings(
        ENVIRONMENT="test",
        TELEGRAM_BOT_TOKEN="123456:fake-token",
        TELEGRAM_CHAT_ID="99999",
        HITL_MAX_DAILY_INTERRUPTS=12,
    )
    bot = TelegramSummaryBot(settings=settings, client=client)
    store: dict[str, Any] = {"interrupts": [], "jobs": []}
    session = _FakeSession(store)

    # 22:50 UTC = 23:50 UTC+1 (same Lagos day)
    day1_now = datetime(2026, 12, 15, 22, 50, tzinfo=UTC)
    assert current_lagos_date(day1_now) == date(2026, 12, 15)

    for idx in range(12):
        ok = await bot.send_high_priority_alert(
            session,  # type: ignore[arg-type]
            TelegramLeadSummary(
                job_id=uuid4(),
                role_title=f"Backend Engineer {idx}",
                company_name="Acme",
                state=JobState.SUBMIT_UNKNOWN,
            ),
            now=day1_now,
        )
        assert ok is True

    # 13th interrupt on same Lagos date must be blocked
    blocked = await bot.send_digest(
        session,  # type: ignore[arg-type]
        [
            TelegramLeadSummary(
                job_id=uuid4(),
                role_title="Backend Engineer 13",
                company_name="Acme",
                state=JobState.AWAITING_APPROVAL,
            )
        ],
        now=day1_now,
    )
    assert blocked is False
    assert len(sent_payloads) == 12

    # 23:05 UTC = 00:05 UTC+1 (next Lagos day -> cap resets)
    day2_now = datetime(2026, 12, 15, 23, 5, tzinfo=UTC)
    assert current_lagos_date(day2_now) == date(2026, 12, 16)
    allowed_next_day = await bot.send_digest(
        session,  # type: ignore[arg-type]
        [
            TelegramLeadSummary(
                job_id=uuid4(),
                role_title="Backend Engineer Next Day",
                company_name="Acme",
                state=JobState.GEO_REVIEW,
            )
        ],
        now=day2_now,
    )
    assert allowed_next_day is True
    assert len(sent_payloads) == 13
    await client.aclose()


@pytest.mark.asyncio
async def test_drain_coordinator_waits_and_marks_submitting_unknown() -> None:
    now = datetime.now(UTC)
    submitting_job = JobRow(
        job_id=uuid4(),
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        content_hash="h1",
        company_name="Acme",
        employer_entity="acme",
        role_title="Engineer",
        normalized_role_title="engineer",
        raw_description_sanitized="desc",
        state=JobState.SUBMITTING.value,
        state_entered_at=now,
        trace_id="t1",
        discovered_at=now,
        updated_at=now,
    )
    sending_job = JobRow(
        job_id=uuid4(),
        source_tier="tier_a",
        connector="email_inbox",
        canonical_url="https://acme.com/jobs/2",
        content_hash="h2",
        company_name="Acme",
        employer_entity="acme",
        role_title="Engineer 2",
        normalized_role_title="engineer 2",
        raw_description_sanitized="desc",
        state=JobState.SENDING.value,
        state_entered_at=now,
        trace_id="t2",
        discovered_at=now,
        updated_at=now,
    )
    store: dict[str, Any] = {"jobs": [submitting_job, sending_job], "interrupts": []}
    app_state = SimpleNamespace(draining=False)

    def _sf() -> _FakeSession:
        return _FakeSession(store)

    completed_in_flight = False

    async def _slow_task() -> None:
        nonlocal completed_in_flight
        await asyncio.sleep(0.05)
        completed_in_flight = True

    worker = LeaseWorker(
        session_factory=_sf,  # type: ignore[arg-type]
        database_url="postgresql+asyncpg://u:p@localhost/db",
        worker_id="w1",
        claim_states=[JobState.AWAITING_APPROVAL],
        handler=lambda _job: asyncio.sleep(0),
    )
    in_flight = asyncio.create_task(_slow_task())
    worker._active_tasks.add(in_flight)
    in_flight.add_done_callback(worker._active_tasks.discard)

    coordinator = DrainCoordinator(
        session_factory=_sf,  # type: ignore[arg-type]
        workers=[worker],
        timeout_seconds=5.0,
        on_drain_start=lambda: setattr(app_state, "draining", True),
    )

    marked = await coordinator.drain()
    assert app_state.draining is True
    assert completed_in_flight is True
    assert await worker.run_once() == 0
    assert marked == 1
    assert submitting_job.state == JobState.SUBMIT_UNKNOWN.value
    assert sending_job.state == JobState.SENDING.value


def test_current_local_date_across_timezones() -> None:
    """Verify local calendar date rollovers for Africa/Lagos, America/New_York, and Asia/Tokyo."""
    ref = datetime(2026, 12, 15, 23, 30, tzinfo=UTC)
    assert current_local_date("Africa/Lagos", now=ref) == date(2026, 12, 16)  # UTC+1 -> 00:30
    assert current_local_date("America/New_York", now=ref) == date(2026, 12, 15)  # UTC-5 -> 18:30
    assert current_local_date("Asia/Tokyo", now=ref) == date(2026, 12, 16)  # UTC+9 -> 08:30
