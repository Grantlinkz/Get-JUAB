"""Unit tests for Pydantic v2 domain and operational schemas."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.core.schemas import (
    AppliedLedgerEntry,
    DesiredSalaryRange,
    EntailmentAudit,
    ErrorResponse,
    GeoEvaluation,
    HealthResponse,
    JobSpec,
    JobState,
    ObservabilitySummary,
    ReadyResponse,
    SpendLedgerEntry,
)


def test_job_state_has_exact_21_states() -> None:
    """Verify the 21-state machine enum."""
    assert len(JobState) == 21
    assert JobState.DISCOVERED.value == "DISCOVERED"
    assert JobState.SUBMIT_UNKNOWN.value == "SUBMIT_UNKNOWN"
    assert JobState.DUPLICATE_APPLIED.value == "DUPLICATE_APPLIED"


def test_schemas_forbid_extra_fields() -> None:
    """All strict models must reject undeclared fields."""
    with pytest.raises(ValidationError):
        JobSpec(
            job_id=uuid4(),
            source_tier="tier_a",
            connector="greenhouse",
            canonical_url="https://boards.greenhouse.io/example/jobs/123",
            company_name="Example Corp",
            employer_entity="example.com",
            role_title="Senior Backend Engineer",
            raw_description_sanitized="Build Python services",
            discovered_at=datetime.now(UTC),
            trace_id="trace-1",
            unexpected_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        HealthResponse(
            status="ok",
            service="juab-core",
            version="1.1.0",
            timestamp=datetime.now(UTC),
            extra_key=123,  # type: ignore[call-arg]
        )


def test_geo_evaluation_human_review_routing() -> None:
    """Leads below 0.85 confidence, < 3h overlap, or AMBIGUOUS route to GEO_REVIEW."""
    approved = GeoEvaluation(
        eligible=True,
        authorization_verdict="ELIGIBLE",
        timezone_overlap_hours=4.0,
        evidence_span="Remote EMEA / UTC+1 overlap",
        confidence_method="isotonic_v1",
        calibrated_score=0.91,
    )
    assert approved.requires_human_review() is False

    low_conf = approved.model_copy(update={"calibrated_score": 0.84})
    assert low_conf.requires_human_review() is True

    low_overlap = approved.model_copy(update={"timezone_overlap_hours": 2.5})
    assert low_overlap.requires_human_review() is True

    ambiguous = approved.model_copy(update={"authorization_verdict": "AMBIGUOUS"})
    assert ambiguous.requires_human_review() is True


def test_entailment_audit_retry_bounds_and_operational_schemas() -> None:
    """EntailmentAudit enforces retry_count in 0..2 and operational models validate."""
    audit = EntailmentAudit(
        verdict="ENTAILED",
        claim_text="Reduced p99 latency by 42%",
        source_bullet_id="finbridge_b2",
        numeric_check_passed=True,
        retry_count=0,
    )
    assert audit.verdict == "ENTAILED"

    with pytest.raises(ValidationError):
        EntailmentAudit(
            verdict="ENTAILED",
            claim_text="Test",
            source_bullet_id="finbridge_b1",
            numeric_check_passed=True,
            retry_count=3,
        )

    ready = ReadyResponse(
        status="ready",
        postgres_ok=True,
        wal_archiving_ok=True,
        draining=False,
        timestamp=datetime.now(UTC),
    )
    assert ready.status == "ready"

    err = ErrorResponse(error_code="CONFLICT", message="Invalid transition", trace_id="t-1")
    assert err.error_code == "CONFLICT"


def test_aware_datetimes_applied_ledger_expiry_and_finite_numbers() -> None:
    """Schemas require timezone-aware datetimes, 90d expiry for non-req entries, and finite floats."""
    naive_now = datetime(2026, 12, 13, 9, 0, 0)
    with pytest.raises(ValidationError):
        HealthResponse(status="ok", service="juab-core", version="1.1.0", timestamp=naive_now)

    applied_at = datetime(2026, 12, 13, 9, 0, 0, tzinfo=UTC)
    entry_email = AppliedLedgerEntry(
        ledger_id=uuid4(),
        job_id=uuid4(),
        ats_req_id=None,
        employer_entity="example.com",
        canonical_url="https://example.com/jobs/1",
        role_title="Backend Engineer",
        channel="resend_email",
        applied_at=applied_at,
        expires_at=applied_at + timedelta(days=90),
        description_embedding=[0.1, 0.2],
    )
    assert entry_email.expires_at == applied_at + timedelta(days=90)

    with pytest.raises(ValidationError):
        AppliedLedgerEntry(
            ledger_id=uuid4(),
            job_id=uuid4(),
            ats_req_id=None,
            employer_entity="example.com",
            canonical_url="https://example.com/jobs/1",
            role_title="Backend Engineer",
            channel="resend_email",
            applied_at=applied_at,
            expires_at=None,
            description_embedding=[0.1, 0.2],
        )

    entry_ats = AppliedLedgerEntry(
        ledger_id=uuid4(),
        job_id=uuid4(),
        ats_req_id="REQ-42",
        employer_entity="example.com",
        canonical_url="https://example.com/jobs/1",
        role_title="Backend Engineer",
        channel="playwright_ats",
        applied_at=applied_at,
        expires_at=None,
        description_embedding=[0.1, 0.2],
    )
    assert entry_ats.expires_at is None

    with pytest.raises(ValidationError):
        SpendLedgerEntry(
            spend_id=uuid4(),
            service="llm_cloud",
            stage="tailor",
            model_or_provider="gpt-4o-mini",
            cost_usd=float("inf"),
            recorded_at=applied_at,
        )

    with pytest.raises(ValidationError):
        ObservabilitySummary(
            funnel_counts={"DISCOVERED": 1},
            monthly_spend_usd=1.0,
            daily_spend_usd=float("nan"),
            daily_tier_b_throttled=False,
            nli_false_rejection_rate=0.0,
            fallback_to_master_rate=0.0,
            connector_health={"greenhouse": {"ok": 1}},
        )

    with pytest.raises(ValidationError):
        DesiredSalaryRange(
            as_of_date=applied_at.date(),
            fx_rate_ngn_per_usd=1650.0,
            usd_annual_min=65000,
            usd_annual_max=95000,
            ngn_annual_min=100000000,
            ngn_annual_max=156750000,
            currency_preference="USD",
        )


def test_desired_salary_range_supports_non_ngn_global_profiles() -> None:
    """DesiredSalaryRange allows USD-only and generic local-currency bands without NGN fields."""
    usd_only = DesiredSalaryRange(
        as_of_date=date(2026, 12, 13),
        usd_annual_min=120000,
        usd_annual_max=150000,
        currency_preference="USD",
    )
    assert usd_only.ngn_annual_min is None
    assert usd_only.fx_rate_ngn_per_usd is None

    eu_band = DesiredSalaryRange(
        as_of_date=date(2026, 12, 13),
        usd_annual_min=95000,
        usd_annual_max=120000,
        local_currency="EUR",
        local_annual_min=85000,
        local_annual_max=110000,
        currency_preference="EUR",
    )
    assert eu_band.local_currency == "EUR"
