"""Unit tests for Pydantic v2 domain and operational schemas."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.core.schemas import (
    EntailmentAudit,
    ErrorResponse,
    GeoEvaluation,
    HealthResponse,
    JobSpec,
    JobState,
    ReadyResponse,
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
