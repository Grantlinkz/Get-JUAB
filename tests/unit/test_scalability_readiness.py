"""Unit tests for Stage 1 scalability readiness hardening (Phases 1-4)."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from playwright_runner.server import (
    _classify_artifact_rejection,
    _configure_json_logging,
    create_playwright_app,
)
from src.billing.pricing import compute_daily_playwright_limit
from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings, validate_startup_config
from src.core.db import SpendLedgerRow
from src.core.rate_limit import (
    build_playwright_submit_burst_limiter,
    check_playwright_burst_limit_pg,
)
from src.core.schemas.domain import JobState
from src.execution import ats_rpc_client as ats_mod
from src.execution.ats_rpc_client import AtsRpcClient, playwright_daily_cap_for_plan

# ---------------------------------------------------------------------------
# Phase 1: Config & startup validation
# ---------------------------------------------------------------------------


def test_single_tenant_rejects_monthly_caps_above_50() -> None:
    with pytest.raises(ValidationError, match="BUDGET_MONTHLY_CAP_USD"):
        Settings(_env_file=None, AUTH_MODE="single_tenant", BUDGET_MONTHLY_CAP_USD=51.0)
    with pytest.raises(ValidationError, match="PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD"):
        Settings(
            _env_file=None,
            AUTH_MODE="single_tenant",
            PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD=51.0,
        )


def test_clerk_mode_allows_saas_monthly_caps_above_50() -> None:
    cfg = Settings(
        _env_file=None,
        AUTH_MODE="clerk",
        BUDGET_MONTHLY_CAP_USD=120.0,
        PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD=80.0,
        PLATFORM_MONTHLY_BUDGET_CAP_USD=250.0,
    )
    gov = BudgetGovernor(cfg)
    assert gov.effective_monthly_cap_usd == 250.0

    single_cfg = Settings(_env_file=None, AUTH_MODE="single_tenant", BUDGET_MONTHLY_CAP_USD=45.0)
    assert BudgetGovernor(single_cfg).effective_monthly_cap_usd == 45.0


def test_validate_startup_config_requires_handoff_url_in_serverless_mode() -> None:
    cfg = Settings(
        _env_file=None,
        AUTH_MODE="single_tenant",
        PLAYWRIGHT_RPC_MODE="serverless",
        JUAB_HANDOFF_BASE_URL="",
    )
    with pytest.raises(ValueError, match="JUAB_HANDOFF_BASE_URL"):
        validate_startup_config(cfg)

    ok_cfg = Settings(
        _env_file=None,
        AUTH_MODE="single_tenant",
        PLAYWRIGHT_RPC_MODE="serverless",
        JUAB_HANDOFF_BASE_URL="https://app.getjuab.com",
    )
    validate_startup_config(ok_cfg)


def test_playwright_runner_lifespan_requires_handoff_url_in_serverless_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PLAYWRIGHT_RPC_MODE", "serverless")
    monkeypatch.delenv("JUAB_HANDOFF_BASE_URL", raising=False)
    app = create_playwright_app()
    with pytest.raises(RuntimeError, match="JUAB_HANDOFF_BASE_URL"), TestClient(app):
        pass


# ---------------------------------------------------------------------------
# Phase 2: Atomic reservation, multi-tenant attribution, settlement & rollback
# ---------------------------------------------------------------------------


class _FakeLedgerStore:
    """In-memory serialized store mimicking PostgreSQL advisory lock `748201`."""

    def __init__(self) -> None:
        self.rows: dict[UUID, SpendLedgerRow] = {}
        self.lock = asyncio.Lock()
        self.lock_acquired_count = 0


def _make_fake_ledger_session_factory(
    store: _FakeLedgerStore,
    *,
    on_spend_read: Any | None = None,
) -> Any:
    """Monkeypatch target for `BudgetGovernor._new_ledger_session`."""

    class _FakeScalar:
        def __init__(self, val: Any) -> None:
            self._val = val

        def scalar_one(self) -> Any:
            return self._val

        def scalar_one_or_none(self) -> Any:
            return self._val

    class _FakeLedgerSession:
        def __init__(self) -> None:
            self._locked = False
            self._pending: list[SpendLedgerRow] = []

        async def __aenter__(self) -> _FakeLedgerSession:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            if self._locked:
                store.lock.release()
                self._locked = False

        @asynccontextmanager
        async def begin(self) -> Any:
            try:
                yield self
                for row in self._pending:
                    store.rows[row.spend_id] = row
                self._pending.clear()
            except BaseException:
                self._pending.clear()
                raise

        def add(self, row: SpendLedgerRow) -> None:
            self._pending.append(row)

        async def execute(self, stmt: Any) -> _FakeScalar:
            sql = str(stmt)
            if "pg_advisory_xact_lock" in sql:
                await store.lock.acquire()
                self._locked = True
                store.lock_acquired_count += 1
                return _FakeScalar(None)
            if "FOR UPDATE" in sql.upper() and "spend_ledger" in sql.lower():
                # Look up single row by spend_id parameter
                params = stmt.compile().params
                sid = next(iter(params.values()), None)
                return _FakeScalar(store.rows.get(sid))
            non_released = [r for r in store.rows.values() if r.status != "released"]
            if "service = :service_1" in sql or "playwright_serverless" in str(
                getattr(stmt.compile(), "params", {})
            ):
                if on_spend_read is not None:
                    await on_spend_read()
                pw_total = sum(
                    r.cost_usd for r in non_released if r.service == "playwright_serverless"
                )
                return _FakeScalar(pw_total)
            if "vps_fixed" in sql:
                return _FakeScalar(sum(r.cost_usd for r in non_released))
            return _FakeScalar(
                sum(
                    r.cost_usd
                    for r in non_released
                    if r.service in {"llm_cloud", "serper", "resend", "playwright_serverless"}
                )
            )

    return _FakeLedgerSession


@pytest.mark.asyncio
async def test_concurrent_reservations_respect_serverless_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _FakeLedgerStore()
    monkeypatch.setattr(
        BudgetGovernor,
        "_new_ledger_session",
        staticmethod(lambda _s: _make_fake_ledger_session_factory(store)()),
    )
    settings = Settings(
        _env_file=None,
        AUTH_MODE="clerk",
        PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD=0.005,
        PLATFORM_MONTHLY_BUDGET_CAP_USD=100.0,
    )
    gov = BudgetGovernor(settings)
    user_ids = [uuid4() for _ in range(5)]

    async def _try_reserve(uid: UUID) -> UUID | None:
        try:
            return await gov.reserve_playwright_serverless(
                SimpleNamespace(),  # type: ignore[arg-type]
                estimated_cost_usd=0.002,
                job_id=uuid4(),
                user_id=uid,
            )
        except BudgetExceededError:
            return None

    results = await asyncio.gather(*[_try_reserve(uid) for uid in user_ids])
    succeeded = [r for r in results if r is not None]
    assert len(succeeded) == 2  # 2 * 0.002 = 0.004 <= 0.005 < 3 * 0.002
    assert store.lock_acquired_count == 5
    for sid in succeeded:
        assert store.rows[sid].user_id in user_ids
        assert store.rows[sid].status == "reserved"


@pytest.mark.asyncio
async def test_reservation_ordering_prevents_overcommit_under_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-before-lock overcommits (>2); production lock-before-read admits strictly 2."""
    settings = Settings(
        _env_file=None,
        AUTH_MODE="clerk",
        PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD=0.005,
        PLATFORM_MONTHLY_BUDGET_CAP_USD=100.0,
    )
    gov = BudgetGovernor(settings)

    # 1. Naive read-before-lock with a barrier lets all 5 callers observe $0 and overcommit.
    naive_store = _FakeLedgerStore()
    ready = 0
    release_barrier = asyncio.Event()

    async def _barrier() -> None:
        nonlocal ready
        ready += 1
        if ready >= 5:
            release_barrier.set()
        await asyncio.wait_for(release_barrier.wait(), timeout=2.0)

    monkeypatch.setattr(
        BudgetGovernor,
        "_new_ledger_session",
        staticmethod(
            lambda _s: _make_fake_ledger_session_factory(naive_store, on_spend_read=_barrier)()
        ),
    )

    async def _naive_reserve(uid: UUID) -> UUID:
        s = BudgetGovernor._new_ledger_session(SimpleNamespace())  # type: ignore[arg-type]
        assert s is not None
        async with s, s.begin():
            await gov.check_playwright_serverless_allowed(s, estimated_cost_usd=0.002)
            sid = uuid4()
            s.add(
                SpendLedgerRow(
                    spend_id=sid,
                    user_id=uid,
                    service="playwright_serverless",
                    stage="playwright_submit",
                    model_or_provider="playwright_serverless",
                    cost_usd=0.002,
                    status="reserved",
                )
            )
            return sid

    naive_results = await asyncio.gather(*[_naive_reserve(uuid4()) for _ in range(5)])
    assert len(naive_results) == 5  # Overcommit reproduced!

    # 2. Production ordering acquires advisory lock BEFORE spend read -> strictly 2 admitted.
    prod_store = _FakeLedgerStore()
    reads_inside_lock = 0

    async def _yield_hook() -> None:
        nonlocal reads_inside_lock
        assert prod_store.lock.locked(), "spend read must happen while advisory lock is held"
        reads_inside_lock += 1
        await asyncio.sleep(0)

    monkeypatch.setattr(
        BudgetGovernor,
        "_new_ledger_session",
        staticmethod(
            lambda _s: _make_fake_ledger_session_factory(prod_store, on_spend_read=_yield_hook)()
        ),
    )

    async def _prod_reserve(uid: UUID) -> UUID | None:
        try:
            return await gov.reserve_playwright_serverless(
                SimpleNamespace(),  # type: ignore[arg-type]
                estimated_cost_usd=0.002,
                job_id=uuid4(),
                user_id=uid,
            )
        except BudgetExceededError:
            return None

    prod_results = await asyncio.gather(*[_prod_reserve(uuid4()) for _ in range(5)])
    assert len([r for r in prod_results if r is not None]) == 2
    assert reads_inside_lock >= 5


@pytest.mark.asyncio
async def test_settle_reservation_persists_actual_cost_on_needs_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _FakeLedgerStore()
    spend_id = uuid4()
    store.rows[spend_id] = SpendLedgerRow(
        spend_id=spend_id,
        user_id=uuid4(),
        job_id=uuid4(),
        service="playwright_serverless",
        stage="playwright_submit",
        model_or_provider="playwright_serverless",
        cost_usd=0.0015,
        status="reserved",
        recorded_at=datetime.now(UTC),
    )
    monkeypatch.setattr(
        BudgetGovernor,
        "_new_ledger_session",
        staticmethod(lambda _s: _make_fake_ledger_session_factory(store)()),
    )
    gov = BudgetGovernor(Settings(_env_file=None, AUTH_MODE="single_tenant"))
    await gov.settle_reservation(
        SimpleNamespace(),  # type: ignore[arg-type]
        spend_id=spend_id,
        status="needs_reconciliation",
        stage="playwright_submit",
        model_or_provider="playwright_serverless",
        actual_cost_usd=0.00075,
        route="serverless",
        service="playwright_serverless",
    )
    assert store.rows[spend_id].status == "needs_reconciliation"
    assert store.rows[spend_id].cost_usd == pytest.approx(0.00075)


def _make_job_session_factory(
    job: Any, *, sub_limit: int | None = None, fail_commit: bool = False
) -> Any:
    class _Scalar:
        def __init__(self, v: Any) -> None:
            self._v = v

        def scalar_one_or_none(self) -> Any:
            return self._v

        def scalar_one(self) -> Any:
            return self._v

        def scalars(self) -> _Scalar:
            return self

        def all(self) -> list[Any]:
            return self._v if isinstance(self._v, list) else []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        @asynccontextmanager
        async def begin(self) -> Any:
            yield self
            if fail_commit:
                raise RuntimeError("simulated commit failure")

        async def execute(self, stmt: Any) -> _Scalar:
            sql = str(stmt).lower()
            if "from subscriptions" in sql:
                return _Scalar(sub_limit)
            if "from jobs" in sql:
                return _Scalar(job)
            return _Scalar(0)

    return _Session


@pytest.mark.asyncio
async def test_submit_timeout_and_cancel_record_needs_reconciliation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\ntest\n")
    job_id = uuid4()
    tenant_id = uuid4()
    job = SimpleNamespace(
        job_id=job_id,
        user_id=tenant_id,
        state=JobState.VERIFIED.value,
        approved_at=datetime.now(UTC),
        channel="playwright_ats",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        pdf_path=str(pdf),
        approve_sensitive_fields=False,
        screening_answers_override=None,
        lease_owner=None,
        lease_expires_at=None,
        retry_count=0,
        next_retry_at=None,
        updated_at=datetime.now(UTC),
    )

    reserved_ids: list[UUID] = []
    settled_calls: list[tuple[str, float | None]] = []

    async def _fake_reserve(_self: Any, _s: Any, **kwargs: Any) -> UUID:
        assert kwargs["user_id"] == tenant_id
        sid = uuid4()
        reserved_ids.append(sid)
        return sid

    async def _fake_settle(_self: Any, _s: Any, **kwargs: Any) -> None:
        settled_calls.append((kwargs["status"], kwargs.get("actual_cost_usd")))

    async def _fake_transition(_s: Any, _jid: UUID, target: JobState, **_kwargs: Any) -> Any:
        job.state = target.value
        return job

    monkeypatch.setattr(BudgetGovernor, "reserve_playwright_serverless", _fake_reserve)
    monkeypatch.setattr(BudgetGovernor, "settle_reservation", _fake_settle)
    monkeypatch.setattr(ats_mod, "transition_job_state", _fake_transition)
    monkeypatch.setattr(
        ats_mod, "count_daily_playwright_attempts_pg", lambda *_a, **_kw: _async_val(0)
    )
    monkeypatch.setattr(
        ats_mod,
        "check_playwright_burst_limit_pg",
        lambda *_a, **_kw: _async_val((True, None)),
    )

    def _timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as http_client:
        rpc = AtsRpcClient(
            settings=Settings(
                _env_file=None,
                AUTH_MODE="clerk",
                PLAYWRIGHT_RPC_MODE="serverless",
                JUAB_HANDOFF_BASE_URL="https://app.getjuab.com",
            ),
            base_url="https://runner.example.com",
            client=http_client,
        )
        outcome = await rpc.submit_application(
            _make_job_session_factory(job, sub_limit=15),
            job_id=job_id,
            ats_platform="greenhouse",
            target_url=job.canonical_url,
            pdf_path=str(pdf),
            screening_answers={},
            auto_submit=False,
        )

    assert outcome.job_state == JobState.SUBMIT_UNKNOWN
    assert len(reserved_ids) == 1
    assert len(settled_calls) == 1
    assert settled_calls[0][0] == "needs_reconciliation"
    assert settled_calls[0][1] is not None and settled_calls[0][1] >= 0.0


@pytest.mark.asyncio
async def test_submit_releases_reservation_if_pre_dispatch_commit_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\ntest\n")
    job_id = uuid4()
    job = SimpleNamespace(
        job_id=job_id,
        user_id=uuid4(),
        state=JobState.VERIFIED.value,
        approved_at=datetime.now(UTC),
        channel="playwright_ats",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        pdf_path=str(pdf),
        approve_sensitive_fields=False,
        screening_answers_override=None,
        lease_owner=None,
        lease_expires_at=None,
    )
    settled_statuses: list[str] = []

    async def _fake_reserve(_self: Any, _s: Any, **_kwargs: Any) -> UUID:
        return uuid4()

    async def _fake_settle(_self: Any, _s: Any, **kwargs: Any) -> None:
        settled_statuses.append(kwargs["status"])

    async def _fake_transition(_s: Any, _jid: UUID, target: JobState, **_kwargs: Any) -> Any:
        job.state = target.value
        return job

    monkeypatch.setattr(BudgetGovernor, "reserve_playwright_serverless", _fake_reserve)
    monkeypatch.setattr(BudgetGovernor, "settle_reservation", _fake_settle)
    monkeypatch.setattr(ats_mod, "transition_job_state", _fake_transition)
    monkeypatch.setattr(
        ats_mod, "count_daily_playwright_attempts_pg", lambda *_a, **_kw: _async_val(0)
    )
    monkeypatch.setattr(
        ats_mod,
        "check_playwright_burst_limit_pg",
        lambda *_a, **_kw: _async_val((True, None)),
    )

    rpc = AtsRpcClient(
        settings=Settings(
            _env_file=None,
            AUTH_MODE="clerk",
            PLAYWRIGHT_RPC_MODE="serverless",
            JUAB_HANDOFF_BASE_URL="https://app.getjuab.com",
        ),
    )
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await rpc.submit_application(
            _make_job_session_factory(job, sub_limit=15, fail_commit=True),
            job_id=job_id,
            ats_platform="greenhouse",
            target_url=job.canonical_url,
            pdf_path=str(pdf),
            screening_answers={},
            auto_submit=False,
        )
    assert settled_statuses == ["released"]


async def _async_val(val: Any) -> Any:
    return val


# ---------------------------------------------------------------------------
# Phase 3: Daily caps, burst limit, and config-driven helpers
# ---------------------------------------------------------------------------


def test_daily_caps_are_config_driven() -> None:
    cfg = Settings(
        _env_file=None,
        AUTH_MODE="single_tenant",
        PLAYWRIGHT_RPC_MODE="serverless",
        PLAYWRIGHT_DAILY_CAP_FLEX_T3=6,
        PLAYWRIGHT_DAILY_CAP_FLEX_T12=11,
        PLAYWRIGHT_DAILY_CAP_MANAGED=19,
        PLAYWRIGHT_BURST_MAX_SUBMITS=4,
        PLAYWRIGHT_BURST_WINDOW_SECONDS=900,
    )
    assert compute_daily_playwright_limit("free", "tier_1", cfg) == 0
    assert compute_daily_playwright_limit("flexible", "tier_3", cfg) == 6
    assert compute_daily_playwright_limit("flexible", "tier_1", cfg) == 11
    assert compute_daily_playwright_limit("managed", "tier_1", cfg) == 19
    assert playwright_daily_cap_for_plan("flexible_t3", cfg) == 6
    assert playwright_daily_cap_for_plan("flexible_t2", cfg) == 11
    assert playwright_daily_cap_for_plan("managed", cfg) == 19
    limiter = build_playwright_submit_burst_limiter(cfg)
    assert limiter.max_requests == 4
    assert limiter.window_seconds == 900.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sub_limit", "used_today"),
    [(0, 0), (8, 8), (15, 15), (20, 20)],
)
async def test_daily_cap_defers_without_incrementing_retry_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sub_limit: int, used_today: int
) -> None:
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\ntest\n")
    job_id = uuid4()
    job = SimpleNamespace(
        job_id=job_id,
        user_id=uuid4(),
        state=JobState.VERIFIED.value,
        approved_at=datetime.now(UTC),
        channel="playwright_ats",
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        pdf_path=str(pdf),
        approve_sensitive_fields=False,
        screening_answers_override=None,
        lease_owner=None,
        lease_expires_at=None,
        retry_count=0,
        next_retry_at=None,
    )

    async def _fake_transition(_s: Any, _jid: UUID, target: JobState, **kwargs: Any) -> Any:
        job.state = target.value
        job.next_retry_at = kwargs.get("next_retry_at")
        return job

    monkeypatch.setattr(ats_mod, "transition_job_state", _fake_transition)
    monkeypatch.setattr(
        ats_mod,
        "count_daily_playwright_attempts_pg",
        lambda *_a, **_kw: _async_val(used_today),
    )

    rpc = AtsRpcClient(
        settings=Settings(
            _env_file=None,
            AUTH_MODE="clerk",
            PLAYWRIGHT_RPC_MODE="serverless",
            JUAB_HANDOFF_BASE_URL="https://app.getjuab.com",
        ),
    )
    outcome = await rpc.submit_application(
        _make_job_session_factory(job, sub_limit=sub_limit),
        job_id=job_id,
        ats_platform="greenhouse",
        target_url=job.canonical_url,
        pdf_path=str(pdf),
        screening_answers={},
    )
    assert outcome.rpc_status == "RATE_LIMITED"
    assert outcome.job_state == JobState.RETRY
    assert job.retry_count == 0
    assert job.next_retry_at is not None


@pytest.mark.asyncio
async def test_pg_burst_limiter_uses_recorded_at_timestamps() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)
    recent = [
        now - timedelta(seconds=300),
        now - timedelta(seconds=180),
        now - timedelta(seconds=60),
    ]

    class _Res:
        def scalars(self) -> _Res:
            return self

        def all(self) -> list[datetime]:
            return recent

    class _Session:
        async def execute(self, _stmt: Any) -> _Res:
            return _Res()

    allowed, retry_after = await check_playwright_burst_limit_pg(
        _Session(),  # type: ignore[arg-type]
        user_id=uuid4(),
        max_submits=3,
        window_seconds=600,
        now=now,
    )
    assert allowed is False
    assert retry_after == now + timedelta(seconds=300)


# ---------------------------------------------------------------------------
# Phase 4: Log hygiene in playwright_runner/server.py
# ---------------------------------------------------------------------------


def test_artifact_rejection_uses_fixed_codes() -> None:
    assert (
        _classify_artifact_rejection(ValueError("Invalid base64 PDF payload")) == "invalid_base64"
    )
    assert _classify_artifact_rejection(ValueError("Empty PDF payload")) == "empty_pdf"
    assert (
        _classify_artifact_rejection(ValueError("PDF payload exceeds maximum allowed size"))
        == "pdf_too_large"
    )
    assert (
        _classify_artifact_rejection(ValueError("PDF SHA-256 checksum mismatch"))
        == "sha256_mismatch"
    )
    assert (
        _classify_artifact_rejection(ValueError("Artifact path escapes /app/artifacts: ../x"))
        == "path_traversal"
    )


def test_playwright_json_formatter_redacts_secrets_and_paths() -> None:
    logger = _configure_json_logging()
    formatter = logger.handlers[0].formatter
    assert formatter is not None
    record = logging.LogRecord(
        name="juab_playwright",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="error reading /app/artifacts/secret.pdf",
        args=(),
        exc_info=None,
    )
    record.extra_fields = {
        "pdf_bytes_b64": "JVBERi0xLjQK...",
        "screening_answers": {"email": "me@example.com"},
        "authorization": "Bearer abc",
        "detail": r"failed at C:\Users\demo\resume.pdf",
        "safe_code": "path_traversal",
    }
    parsed = json.loads(formatter.format(record))
    assert "/app/artifacts/secret.pdf" not in parsed["message"]
    assert "[PATH_REDACTED]" in parsed["message"]
    assert parsed["pdf_bytes_b64"] == "[REDACTED]"
    assert parsed["screening_answers"] == "[REDACTED]"
    assert parsed["authorization"] == "[REDACTED]"
    assert "C:\\Users\\demo" not in parsed["detail"]
    assert parsed["safe_code"] == "path_traversal"
