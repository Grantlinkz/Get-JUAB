"""Unit and API tests for `/v1/leads*`, `/v1/observability/summary`, and `/metrics`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.config import Settings
from src.core.db import (
    LEGACY_TENANT_UUID,
    AppliedLedgerRow,
    CandidateFactsRow,
    JobRow,
    TailoringAuditRow,
)
from src.core.schemas.domain import JobState
from src.main import create_app
from src.queue.state_machine import transition_job_state
from src.synthesis.renderer import PDFRenderer, RenderedPDF, ResumeSynthesizer


class _FakePdfRenderer(PDFRenderer):
    def __init__(self) -> None:
        self.rendered_htmls: list[str] = []

    def render_pdf(self, html: str) -> RenderedPDF:
        self.rendered_htmls.append(html)
        return RenderedPDF(pdf_bytes=b"%PDF-1.4\n%fake\n", page_count=1)


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def scalar_one(self) -> Any:
        if self._rows:
            return self._rows[0]
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        if self._rows:
            return self._rows[0]
        return self._scalar

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def one(self) -> Any:
        return self._rows[0]


class _FakeSession:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store
        self.added: list[Any] = []
        self.bind = None

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def begin(self) -> _FakeSession:
        return self

    def add(self, obj: Any) -> None:
        self.added.append(obj)
        if isinstance(obj, AppliedLedgerRow):
            self.store["applied_ledger"].append(obj)
        elif isinstance(obj, CandidateFactsRow):
            self.store.setdefault("candidate_facts", {})[obj.user_id] = obj

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any) -> _FakeResult:
        sql_str = str(stmt)
        jobs: list[JobRow] = self.store["jobs"]
        audits: list[TailoringAuditRow] = self.store["audits"]
        ledger: list[AppliedLedgerRow] = self.store["applied_ledger"]

        if "INSERT INTO candidate_facts" in sql_str:
            facts_map = self.store.setdefault("candidate_facts", {})
            params = stmt.compile().params
            user_id = params.get("user_id")
            if user_id is not None and user_id not in facts_map:
                facts_map[user_id] = CandidateFactsRow(
                    user_id=user_id,
                    low_stakes_facts=dict(params.get("low_stakes_facts") or {}),
                    updated_at=params.get("updated_at") or datetime.now(UTC),
                )
            return _FakeResult()

        if "FROM candidate_facts" in sql_str:
            facts_map: dict[Any, CandidateFactsRow] = self.store.setdefault("candidate_facts", {})
            params = stmt.compile().params
            for key, val in params.items():
                if key.startswith("user_id"):
                    row = facts_map.get(val)
                    return _FakeResult(rows=[row] if row is not None else [])
            return _FakeResult(rows=list(facts_map.values()))

        if "FROM applied_ledger" in sql_str:
            return _FakeResult(rows=ledger)

        if "FROM tailoring_audits" in sql_str:
            if "count(" in sql_str.lower():
                total = len(audits)
                nli_rej = sum(
                    1
                    for a in audits
                    if a.entailment_verdict != "ENTAILED" and a.numeric_check_passed
                )
                fallbacks = sum(1 for a in audits if a.fallback_to_master)
                return _FakeResult(
                    rows=[SimpleNamespace(total=total, nli_rejected=nli_rej, fallbacks=fallbacks)]
                )
            params = stmt.compile().params
            filtered_audits = list(audits)
            for key, val in params.items():
                if key.startswith("user_id"):
                    filtered_audits = [
                        a
                        for a in filtered_audits
                        if (getattr(a, "user_id", None) or LEGACY_TENANT_UUID) == val
                    ]
                elif key.startswith("job_id"):
                    filtered_audits = [a for a in filtered_audits if a.job_id == val]
            return _FakeResult(rows=filtered_audits)

        if "FROM spend_ledger" in sql_str:
            if "service IN" in sql_str:
                return _FakeResult(scalar=self.store["daily_spend"])
            return _FakeResult(scalar=self.store["monthly_spend"])

        if "FROM jobs" in sql_str:
            if "GROUP BY jobs.state" in sql_str:
                counts: dict[str, int] = {}
                for j in jobs:
                    counts[j.state] = counts.get(j.state, 0) + 1
                return _FakeResult(rows=list(counts.items()))
            if "GROUP BY jobs.connector, jobs.state" in sql_str:
                grouped: dict[tuple[str, str], int] = {}
                for j in jobs:
                    key = (j.connector, j.state)
                    grouped[key] = grouped.get(key, 0) + 1
                return _FakeResult(rows=[(k[0], k[1], v) for k, v in grouped.items()])
            if "jobs.dwell_seconds IS NOT NULL" in sql_str:
                return _FakeResult(
                    rows=[j.dwell_seconds for j in jobs if j.dwell_seconds is not None]
                )
            if "count(" in sql_str.lower():
                return _FakeResult(scalar=len(self._filtered_jobs(stmt)))
            return _FakeResult(rows=self._filtered_jobs(stmt))

        return _FakeResult()

    def _filtered_jobs(self, stmt: Any) -> list[JobRow]:
        jobs: list[JobRow] = list(self.store["jobs"])
        params = stmt.compile().params
        for key, val in params.items():
            if key.startswith("job_id"):
                jobs = [j for j in jobs if j.job_id == val]
            elif key.startswith("user_id"):
                jobs = [j for j in jobs if j.user_id == val]
            elif key.startswith("state"):
                jobs = [j for j in jobs if j.state == val]
            elif key.startswith("channel"):
                jobs = [j for j in jobs if j.channel == val]
            elif key.startswith("archetype"):
                jobs = [j for j in jobs if j.archetype == val]
        return jobs


def _make_job(
    *,
    state: JobState = JobState.AWAITING_APPROVAL,
    channel: str | None = "playwright_ats",
    archetype: str | None = "backend_platform",
    user_id: Any = LEGACY_TENANT_UUID,
) -> JobRow:
    now = datetime.now(UTC)
    return JobRow(
        job_id=uuid4(),
        user_id=user_id,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url="https://boards.greenhouse.io/acme/jobs/123",
        ats_req_id="123",
        content_hash="abc123",
        company_name="Acme Corp",
        employer_entity="acme corp",
        role_title="Senior Backend Engineer",
        normalized_role_title="senior backend engineer",
        raw_description_sanitized="<untrusted_job_description>Build APIs</untrusted_job_description>",
        state=state.value,
        state_entered_at=now,
        channel=channel,
        archetype=archetype,
        geo_evaluation={
            "eligible": True,
            "authorization_verdict": "ELIGIBLE",
            "timezone_overlap_hours": 6.0,
            "evidence_span": "Remote EMEA",
            "confidence_method": "pava_isotonic",
            "calibrated_score": 0.92,
        },
        pdf_page_count=1,
        ats_parse_accuracy=0.98,
        approve_sensitive_fields=False,
        trace_id="trace-test-1",
        discovered_at=now,
        updated_at=now,
    )


def _build_test_app(store: dict[str, Any], tmp_path: Path) -> tuple[FastAPI, _FakePdfRenderer]:
    settings = Settings(ENVIRONMENT="test")

    def _session_factory() -> _FakeSession:
        return _FakeSession(store)

    app = create_app(settings=settings, session_factory=_session_factory)  # type: ignore[arg-type]
    renderer = _FakePdfRenderer()
    app.state.resume_synthesizer = ResumeSynthesizer(pdf_renderer=renderer)
    app.state.artifacts_dir = tmp_path / "artifacts"
    facts_src = Path("seed/candidate_facts.json").read_text(encoding="utf-8")
    facts_copy = tmp_path / "candidate_facts.json"
    facts_copy.write_text(facts_src, encoding="utf-8")
    app.state.candidate_facts_path = facts_copy

    async def _default_tenant() -> AuthenticatedTenant:
        return AuthenticatedTenant(
            user_id=LEGACY_TENANT_UUID,
            clerk_user_id="test_user",
            email="test@example.com",
            country="NG",
            timezone="Africa/Lagos",
            working_hours="09:00-18:00",
            onboarding_completed=True,
            plan="managed",
        )

    app.dependency_overrides[get_current_tenant] = _default_tenant
    return app, renderer


@pytest.mark.asyncio
async def test_leads_list_diff_and_approve_rerenders_pdf(tmp_path: Path) -> None:
    job = _make_job(state=JobState.AWAITING_APPROVAL, channel="playwright_ats")
    audit = TailoringAuditRow(
        audit_id=uuid4(),
        job_id=job.job_id,
        bullet_id="finbridge_b1",
        original_text=(
            "Designed a PostgreSQL 16 FOR UPDATE SKIP LOCKED transactional outbox "
            "processing 120000 daily settlement events with 0 duplicate dispatches across worker restarts."
        ),
        tailored_text=(
            "Engineered a PostgreSQL 16 FOR UPDATE SKIP LOCKED outbox "
            "processing 120000 daily settlement events with 0 duplicate dispatches."
        ),
        entailment_verdict="ENTAILED",
        numeric_check_passed=True,
        relevance_score=0.9,
        retry_count=0,
        fallback_to_master=False,
    )
    store: dict[str, Any] = {
        "jobs": [job],
        "audits": [audit],
        "applied_ledger": [],
        "daily_spend": 0.42,
        "monthly_spend": 18.50,
    }
    app, renderer = _build_test_app(store, tmp_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        list_res = await client.get("/v1/leads?state=AWAITING_APPROVAL&archetype=backend_platform")
        assert list_res.status_code == 200
        assert list_res.json()["total"] == 1

        diff_res = await client.get(f"/v1/leads/{job.job_id}/diff")
        assert diff_res.status_code == 200
        diff_body = diff_res.json()
        assert len(diff_body["diffs"]) == 1
        assert diff_body["geo_evaluation"]["calibrated_score"] == 0.92

        # Numeric inflation must be rejected with 422
        bad_approve = await client.post(
            f"/v1/leads/{job.job_id}/approve",
            json={
                "edited_bullets": {
                    "finbridge_b1": "Designed a PostgreSQL 16 outbox processing 500000 daily settlement events."
                },
                "approve_sensitive_fields": True,
                "dwell_seconds": 15.0,
            },
        )
        assert bad_approve.status_code == 422

        # Valid edit re-renders PDF to a new immutable path, leaving any prior PDF untouched
        prior_pdf = tmp_path / "artifacts" / f"{job.job_id}.pdf"
        prior_pdf.parent.mkdir(parents=True, exist_ok=True)
        prior_pdf.write_bytes(b"%PDF-1.4 prior-committed")
        job.pdf_path = str(prior_pdf)

        ok_approve = await client.post(
            f"/v1/leads/{job.job_id}/approve",
            json={
                "edited_bullets": {
                    "finbridge_b1": "Designed a PostgreSQL 16 outbox processing 100000 daily settlement events."
                },
                "approve_sensitive_fields": True,
                "dwell_seconds": 24.5,
            },
        )
        assert ok_approve.status_code == 200
        assert ok_approve.json()["state"] == "VERIFIED"
        assert job.approve_sensitive_fields is True
        assert job.dwell_seconds == 24.5
        assert len(renderer.rendered_htmls) == 1
        assert "100000 daily settlement events" in renderer.rendered_htmls[0]
        assert job.pdf_path != str(prior_pdf)
        assert prior_pdf.read_bytes() == b"%PDF-1.4 prior-committed"
        assert Path(job.pdf_path or "").is_file()


@pytest.mark.asyncio
async def test_reject_geo_channel_screening_and_reconcile_endpoints(tmp_path: Path) -> None:
    geo_job = _make_job(state=JobState.GEO_REVIEW, channel=None)
    no_chan_job = _make_job(state=JobState.NO_CHANNEL, channel=None)
    paused_job = _make_job(state=JobState.PAUSED_QUESTION, channel="playwright_ats")
    unknown_job = _make_job(state=JobState.SUBMIT_UNKNOWN, channel="playwright_ats")
    awaiting_job = _make_job(state=JobState.AWAITING_APPROVAL, channel=None)

    store: dict[str, Any] = {
        "jobs": [geo_job, no_chan_job, paused_job, unknown_job, awaiting_job],
        "audits": [],
        "applied_ledger": [],
        "daily_spend": 0.25,
        "monthly_spend": 17.25,
    }
    app, _ = _build_test_app(store, tmp_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Approve with missing channel returns 409
        res_no_chan = await client.post(
            f"/v1/leads/{awaiting_job.job_id}/approve",
            json={"approve_sensitive_fields": False},
        )
        assert res_no_chan.status_code == 409

        # Reject AWAITING_APPROVAL -> EXPIRED (never FAILED)
        res_reject = await client.post(
            f"/v1/leads/{awaiting_job.job_id}/reject",
            json={"reason": "Role not aligned"},
        )
        assert res_reject.status_code == 200
        assert res_reject.json()["state"] == "EXPIRED"

        # Reject SUBMIT_UNKNOWN -> 409
        res_reject_unknown = await client.post(
            f"/v1/leads/{unknown_job.job_id}/reject",
            json={"reason": "Invalid"},
        )
        assert res_reject_unknown.status_code == 409

        # Geo-review -> GEO_APPROVED
        res_geo = await client.post(
            f"/v1/leads/{geo_job.job_id}/geo-review",
            json={"decision": "GEO_APPROVED", "notes": "Confirmed EMEA"},
        )
        assert res_geo.status_code == 200
        assert res_geo.json()["state"] == "GEO_APPROVED"

        # Supply channel -> AWAITING_APPROVAL
        res_chan = await client.post(
            f"/v1/leads/{no_chan_job.job_id}/channel",
            json={"recruiter_email": "Hiring@Acme.com"},
        )
        assert res_chan.status_code == 200
        assert res_chan.json()["state"] == "AWAITING_APPROVAL"
        assert no_chan_job.channel == "resend_email"
        assert no_chan_job.recipient_email == "hiring@acme.com"

        # Screening answer with persist_to_facts=False stores per-job override only
        res_screen_local = await client.post(
            f"/v1/leads/{paused_job.job_id}/screening-answer",
            json={"question_key": "years_rust", "answer": "2", "persist_to_facts": False},
        )
        assert res_screen_local.status_code == 200
        assert paused_job.screening_answers_override == {"years_rust": "2"}
        facts_data = json.loads(app.state.candidate_facts_path.read_text(encoding="utf-8"))
        assert "years_rust" not in facts_data.get("custom_screening_answers", {})
        assert store.get("candidate_facts", {}) == {}

        # Screening answer with persist_to_facts=True updates tenant-scoped CandidateFactsRow
        paused_job.state = JobState.PAUSED_QUESTION.value
        res_screen_persist = await client.post(
            f"/v1/leads/{paused_job.job_id}/screening-answer",
            json={"question_key": "years_go", "answer": "4", "persist_to_facts": True},
        )
        assert res_screen_persist.status_code == 200
        facts_row = store["candidate_facts"][LEGACY_TENANT_UUID]
        assert facts_row.low_stakes_facts["custom_screening_answers"]["years_go"] == "4"
        facts_data_after = json.loads(app.state.candidate_facts_path.read_text(encoding="utf-8"))
        assert "years_go" not in facts_data_after.get("custom_screening_answers", {})

        # Reconcile SUBMIT_UNKNOWN -> CONFIRMED writes applied_ledger
        res_rec = await client.post(
            f"/v1/leads/{unknown_job.job_id}/reconcile",
            json={
                "target_state": "CONFIRMED",
                "confirmation_id": "GH-CONF-99",
                "notes": "Verified in IMAP",
            },
        )
        assert res_rec.status_code == 200
        assert res_rec.json()["state"] == "CONFIRMED"
        assert len(store["applied_ledger"]) == 1
        assert store["applied_ledger"][0].job_id == unknown_job.job_id

        # Observability summary requires auth in clerk mode
        saved_override = app.dependency_overrides.pop(get_current_tenant, None)
        try:
            unauth_obs = await client.get("/v1/observability/summary")
        finally:
            if saved_override is not None:
                app.dependency_overrides[get_current_tenant] = saved_override
        assert unauth_obs.status_code == 401

        # Observability summary with explicit tenant context and /metrics
        async def _fake_tenant() -> AuthenticatedTenant:
            return AuthenticatedTenant(
                user_id=LEGACY_TENANT_UUID,
                clerk_user_id="test_user",
                email="test@example.com",
                country="NG",
                timezone="Africa/Lagos",
                working_hours="09:00-18:00",
                onboarding_completed=True,
                plan="managed",
            )

        app.dependency_overrides[get_current_tenant] = _fake_tenant
        try:
            obs_res = await client.get("/v1/observability/summary")
        finally:
            app.dependency_overrides.pop(get_current_tenant, None)
        assert obs_res.status_code == 200
        obs = obs_res.json()
        assert obs["monthly_spend_usd"] == 17.25
        assert obs["funnel_counts"]["CONFIRMED"] == 1
        assert "greenhouse" in obs["connector_health"]

        metrics_res = await client.get("/metrics")
        assert metrics_res.status_code == 200
        assert "juab_jobs_state_total" in metrics_res.text
        assert "juab_human_review_dwell_seconds" in metrics_res.text


@pytest.mark.asyncio
async def test_state_machine_writes_applied_ledger_on_direct_confirmed() -> None:
    job = _make_job(state=JobState.CAPTCHA_PAUSED, channel="playwright_ats")
    store: dict[str, Any] = {"jobs": [job], "audits": [], "applied_ledger": []}
    session: AsyncSession = _FakeSession(store)  # type: ignore[assignment]

    await transition_job_state(session, job.job_id, JobState.CONFIRMED, stage="test_reconcile")
    assert job.state == JobState.CONFIRMED.value
    assert len(store["applied_ledger"]) == 1
    assert store["applied_ledger"][0].job_id == job.job_id


@pytest.mark.asyncio
async def test_two_tenant_lead_isolation(tmp_path: Path) -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    job_a = _make_job(state=JobState.AWAITING_APPROVAL, channel="playwright_ats", user_id=tenant_a)
    pdf_file = tmp_path / "artifacts" / "a.pdf"
    pdf_file.parent.mkdir(parents=True, exist_ok=True)
    pdf_file.write_bytes(b"%PDF-1.4\n%tenant-a\n")
    job_a.pdf_path = "a.pdf"
    store: dict[str, Any] = {
        "jobs": [job_a],
        "audits": [],
        "applied_ledger": [],
        "daily_spend": 0.0,
        "monthly_spend": 0.0,
    }
    app, _ = _build_test_app(store, tmp_path)

    async def _as_tenant_b() -> AuthenticatedTenant:
        return AuthenticatedTenant(
            user_id=tenant_b,
            clerk_user_id="user_b",
            email="b@example.com",
            country="NG",
            timezone="Africa/Lagos",
            working_hours="09:00-18:00",
            onboarding_completed=True,
            plan="managed",
        )

    app.dependency_overrides[get_current_tenant] = _as_tenant_b
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/v1/leads")).json()["total"] == 0
        assert (await client.get(f"/v1/leads/{job_a.job_id}/diff")).status_code == 404
        assert (await client.get(f"/v1/leads/{job_a.job_id}/pdf")).status_code == 404
        assert (
            await client.post(
                f"/v1/leads/{job_a.job_id}/approve",
                json={"approve_sensitive_fields": False},
            )
        ).status_code == 404
        assert (
            await client.post(
                f"/v1/leads/{job_a.job_id}/reject",
                json={"reason": "cross-tenant attempt"},
            )
        ).status_code == 404
        assert job_a.state == JobState.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_approve_rejects_when_pdf_rerender_fails_and_reconcile_restore_safe(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    job = _make_job(state=JobState.AWAITING_APPROVAL, channel="playwright_ats")
    audit = TailoringAuditRow(
        audit_id=uuid4(),
        job_id=job.job_id,
        bullet_id="finbridge_b1",
        original_text="Designed a PostgreSQL 16 outbox processing 120000 daily settlement events.",
        tailored_text="Engineered a PostgreSQL 16 outbox processing 120000 daily settlement events.",
        entailment_verdict="ENTAILED",
        numeric_check_passed=True,
        relevance_score=0.9,
        retry_count=0,
        fallback_to_master=False,
    )
    submitting_job = _make_job(state=JobState.SUBMITTING, channel="playwright_ats")
    submitting_job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)

    store: dict[str, Any] = {
        "jobs": [job, submitting_job],
        "audits": [audit],
        "applied_ledger": [],
    }
    app, _ = _build_test_app(store, tmp_path)
    app.state.master_resume_path = tmp_path / "missing_master_resume.json"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        fail_approve = await client.post(
            f"/v1/leads/{job.job_id}/approve",
            json={
                "edited_bullets": {
                    "finbridge_b1": "Designed a PostgreSQL 16 outbox processing 100000 daily settlement events."
                },
                "approve_sensitive_fields": False,
            },
        )
        assert fail_approve.status_code == 500
        assert job.state == JobState.AWAITING_APPROVAL.value

        # Active worker + unexpired lease -> 409 on SUBMITTING reconcile
        app.state.workers = [type("W", (), {"is_running": True})()]
        active_res = await client.post(
            f"/v1/leads/{submitting_job.job_id}/reconcile",
            json={"target_state": "CONFIRMED", "confirmation_id": "C-1"},
        )
        assert active_res.status_code == 409

        # Workers stopped (maintenance/restore mode) -> reconcile succeeds via SUBMIT_UNKNOWN
        app.state.workers = []
        restore_res = await client.post(
            f"/v1/leads/{submitting_job.job_id}/reconcile",
            json={"target_state": "CONFIRMED", "confirmation_id": "C-1"},
        )
        assert restore_res.status_code == 200
        assert restore_res.json()["state"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_screening_answer_defaults_job_only_and_enforces_missing_question(
    tmp_path: Path,
) -> None:
    paused_job = _make_job(state=JobState.PAUSED_QUESTION, channel="playwright_ats")
    paused_job.missing_question = "custom_work_auth"
    store: dict[str, Any] = {
        "jobs": [paused_job],
        "audits": [],
        "applied_ledger": [],
    }
    app, _ = _build_test_app(store, tmp_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Mismatched question_key is rejected with 422.
        mismatch = await client.post(
            f"/v1/leads/{paused_job.job_id}/screening-answer",
            json={"question_key": "wrong_key", "answer": "yes"},
        )
        assert mismatch.status_code == 422
        assert paused_job.state == JobState.PAUSED_QUESTION.value

        # Default persist_to_facts=False stores in PostgreSQL only without mutating candidate_facts.json.
        ok = await client.post(
            f"/v1/leads/{paused_job.job_id}/screening-answer",
            json={"question_key": "custom_work_auth", "answer": "Authorized"},
        )
        assert ok.status_code == 200
        assert ok.json()["state"] == "AWAITING_APPROVAL"
        assert ok.json()["missing_question"] is None
        assert paused_job.screening_answers_override == {"custom_work_auth": "Authorized"}
        facts_data = json.loads(app.state.candidate_facts_path.read_text(encoding="utf-8"))
        assert "custom_work_auth" not in facts_data.get("custom_screening_answers", {})

        # Explicit persist_to_facts=True also records tenant-scoped CandidateFactsRow atomically.
        paused_job.state = JobState.PAUSED_QUESTION.value
        paused_job.missing_question = "years_python"
        ok_persist = await client.post(
            f"/v1/leads/{paused_job.job_id}/screening-answer",
            json={
                "question_key": "years_python",
                "answer": "7",
                "persist_to_facts": True,
            },
        )
        assert ok_persist.status_code == 200
        assert paused_job.screening_answers_override["years_python"] == "7"
        facts_row = store["candidate_facts"][LEGACY_TENANT_UUID]
        assert facts_row.low_stakes_facts["custom_screening_answers"]["years_python"] == "7"
        facts_after = json.loads(app.state.candidate_facts_path.read_text(encoding="utf-8"))
        assert "years_python" not in facts_after.get("custom_screening_answers", {})

        # Exact whitespace in missing_question is preserved.
        paused_job.state = JobState.PAUSED_QUESTION.value
        paused_job.missing_question = " spaced_key "
        spaced_ok = await client.post(
            f"/v1/leads/{paused_job.job_id}/screening-answer",
            json={"question_key": " spaced_key ", "answer": "yes", "persist_to_facts": True},
        )
        assert spaced_ok.status_code == 200
        assert paused_job.state == JobState.AWAITING_APPROVAL.value
        assert paused_job.screening_answers_override[" spaced_key "] == "yes"
        assert (
            store["candidate_facts"][LEGACY_TENANT_UUID].low_stakes_facts[
                "custom_screening_answers"
            ][" spaced_key "]
            == "yes"
        )


@pytest.mark.asyncio
async def test_no_edit_ats_approval_renders_pdf_when_pdf_path_missing(tmp_path: Path) -> None:
    job = _make_job(state=JobState.AWAITING_APPROVAL, channel="playwright_ats")
    job.pdf_path = None
    store: dict[str, Any] = {"jobs": [job], "audits": [], "applied_ledger": []}
    app, renderer = _build_test_app(store, tmp_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.post(
            f"/v1/leads/{job.job_id}/approve",
            json={"approve_sensitive_fields": False},
        )
        assert res.status_code == 200
        assert res.json()["state"] == "VERIFIED"
        assert job.pdf_path is not None and Path(job.pdf_path).is_file()
        assert len(renderer.rendered_htmls) == 1


@pytest.mark.asyncio
async def test_request_validation_422_normalizes_to_error_response(tmp_path: Path) -> None:
    job = _make_job(state=JobState.PAUSED_QUESTION, channel="playwright_ats")
    store: dict[str, Any] = {"jobs": [job], "audits": [], "applied_ledger": []}
    app, _ = _build_test_app(store, tmp_path)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.post(
            f"/v1/leads/{job.job_id}/screening-answer",
            json={"question_key": "", "answer": "yes"},
        )
        assert res.status_code == 422
        body = res.json()
        assert body["error_code"] == "http_422"
        assert "message" in body
