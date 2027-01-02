"""Unit tests for Stage 1 `AtsRpcClient` mailto & redirect re-routing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest

from src.core.config import Settings
from src.core.db import JobRow
from src.core.schemas.domain import JobState
from src.execution.ats_rpc_client import AtsRpcClient


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def scalar_one(self) -> Any:
        return self._rows[0] if self._rows else self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else self._scalar

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeAsyncSession:
    def __init__(
        self,
        job: JobRow,
        *,
        suppressed_emails: set[str] | None = None,
        applied_urls: set[str] | None = None,
    ) -> None:
        self.job = job
        self.suppressed_emails = {e.lower() for e in (suppressed_emails or set())}
        self.applied_urls = set(applied_urls or set())

    async def __aenter__(self) -> _FakeAsyncSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def begin(self) -> _FakeAsyncSession:
        return self

    async def execute(self, stmt: Any) -> _FakeResult:
        sql = str(stmt)
        params = stmt.compile().params
        if "FROM jobs" in sql:
            if "jobs.job_id !=" in sql:
                return _FakeResult([])
            return _FakeResult([self.job])
        if "FROM bounce_suppression" in sql:
            for val in params.values():
                if isinstance(val, str) and val.lower() in self.suppressed_emails:
                    return _FakeResult([uuid4()])
            return _FakeResult([])
        if "FROM applied_ledger" in sql:
            for val in params.values():
                if isinstance(val, str) and val in self.applied_urls:
                    return _FakeResult([uuid4()])
            return _FakeResult([])
        return _FakeResult([])

    async def flush(self) -> None:
        return None


def _make_job(*, canonical_url: str = "https://www.myjobmag.com/job/123") -> JobRow:
    now = datetime.now(UTC)
    return JobRow(
        job_id=uuid4(),
        source_tier="tier_a",
        connector="myjobmag",
        canonical_url=canonical_url,
        ats_req_id=None,
        content_hash="abc123",
        company_name="Acme Corp",
        employer_entity="acme",
        role_title="Senior Backend Engineer",
        normalized_role_title="senior backend engineer",
        raw_description_sanitized="Backend role",
        state=JobState.VERIFIED.value,
        channel="playwright_ats",
        pdf_path="artifacts/resume.pdf",
        approved_at=now,
        trace_id="trace-reroute",
        discovered_at=now,
        updated_at=now,
    )


def _mock_client(rpc_payload: dict[str, Any]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=rpc_payload)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_reroute_mailto_unsuppressed_to_awaiting_approval() -> None:
    job = _make_job()
    session = _FakeAsyncSession(job)
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client(
            {"status": "NO_CHANNEL", "redirect_url": "mailto:Careers@Acme.com?subject=Hi"}
        ),
        url_validator=lambda _: True,
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="myjobmag",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.AWAITING_APPROVAL
    assert job.channel == "resend_email"
    assert job.recipient_email == "careers@acme.com"
    assert job.approved_at is None


@pytest.mark.asyncio
async def test_reroute_mailto_suppressed_stays_no_channel() -> None:
    job = _make_job()
    session = _FakeAsyncSession(job, suppressed_emails={"careers@acme.com"})
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client({"status": "NO_CHANNEL", "redirect_url": "mailto:careers@acme.com"}),
        url_validator=lambda _: True,
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="myjobmag",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.NO_CHANNEL
    assert job.channel is None


@pytest.mark.asyncio
async def test_reroute_http_redirect_to_greenhouse_sets_awaiting_approval() -> None:
    job = _make_job()
    session = _FakeAsyncSession(job)
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client(
            {
                "status": "NO_CHANNEL",
                "redirect_url": "https://boards.greenhouse.io/acme/jobs/999?utm_source=myjobmag",
            }
        ),
        url_validator=lambda _: True,
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="myjobmag",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.AWAITING_APPROVAL
    assert job.channel == "playwright_ats"
    assert job.ats_platform == "greenhouse"
    assert job.canonical_url == "https://boards.greenhouse.io/acme/jobs/999"
    assert job.approved_at is None


@pytest.mark.asyncio
async def test_reroute_ssrf_blocked_redirect_stays_no_channel() -> None:
    job = _make_job()
    session = _FakeAsyncSession(job)
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client(
            {"status": "NO_CHANNEL", "redirect_url": "http://127.0.0.1:8080/admin"}
        ),
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="myjobmag",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.NO_CHANNEL
    assert "ssrf_blocked_redirect" in (job.reconcile_notes or "")


@pytest.mark.asyncio
async def test_reroute_already_applied_redirect_marks_duplicate_applied() -> None:
    job = _make_job()
    target = "https://boards.greenhouse.io/acme/jobs/999"
    session = _FakeAsyncSession(job, applied_urls={target})
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client({"status": "NO_CHANNEL", "redirect_url": target}),
        url_validator=lambda _: True,
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="myjobmag",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.DUPLICATE_APPLIED


@pytest.mark.asyncio
async def test_ready_to_submit_persists_handoff_url() -> None:
    job = _make_job(canonical_url="https://boards.greenhouse.io/acme/jobs/1")
    session = _FakeAsyncSession(job)
    handoff = f"http://100.64.0.20:3000/leads/{job.job_id}/handoff"
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client({"status": "READY_TO_SUBMIT", "handoff_url": handoff}),
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="greenhouse",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.CAPTCHA_PAUSED
    assert job.handoff_url == handoff


@pytest.mark.asyncio
async def test_unrecognized_redirect_promotes_canonical_url_for_no_channel() -> None:
    job = _make_job()
    session = _FakeAsyncSession(job)
    external_url = "https://acme.example.com/careers/apply?utm_source=indeed"
    client = AtsRpcClient(
        settings=Settings(PLAYWRIGHT_RPC_SECRET="test-secret"),
        client=_mock_client({"status": "NO_CHANNEL", "redirect_url": external_url}),
        url_validator=lambda _: True,
    )
    outcome = await client.submit_application(
        lambda: session,  # type: ignore[arg-type]
        job_id=job.job_id,
        ats_platform="indeed",
        target_url=job.canonical_url,
        pdf_path=job.pdf_path or "",
        screening_answers={},
    )
    assert outcome.job_state == JobState.NO_CHANNEL
    assert job.canonical_url == "https://acme.example.com/careers/apply"
    assert job.reconcile_notes == "offsite_redirect: https://acme.example.com/careers/apply"
