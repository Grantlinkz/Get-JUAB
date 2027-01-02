"""Core domain Pydantic v2 contracts and 21-state machine enum."""

from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AnyHttpUrl, AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class JobState(StrEnum):
    """Authoritative 21-state machine for Get JUAB."""

    DISCOVERED = "DISCOVERED"
    DEDUPED = "DEDUPED"
    LIVE_VERIFIED = "LIVE_VERIFIED"
    GEO_REVIEW = "GEO_REVIEW"
    GEO_APPROVED = "GEO_APPROVED"
    GEO_REJECTED = "GEO_REJECTED"
    TAILORED = "TAILORED"
    VERIFIED = "VERIFIED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    NO_CHANNEL = "NO_CHANNEL"
    PAUSED_QUESTION = "PAUSED_QUESTION"
    CAPTCHA_PAUSED = "CAPTCHA_PAUSED"
    SUBMITTING = "SUBMITTING"
    SUBMIT_UNKNOWN = "SUBMIT_UNKNOWN"
    SENDING = "SENDING"
    SUBMITTED = "SUBMITTED"
    CONFIRMED = "CONFIRMED"
    RETRY = "RETRY"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    DUPLICATE_APPLIED = "DUPLICATE_APPLIED"


class StrictModel(BaseModel):
    """Base schema enforcing extra='forbid'."""

    model_config = ConfigDict(extra="forbid")


class JobSpec(StrictModel):
    """Normalized job lead record tracked through the 21-state machine."""

    job_id: UUID
    source_tier: Literal["tier_a", "tier_b", "tier_c"]
    connector: str = Field(min_length=1)
    canonical_url: AnyHttpUrl
    ats_req_id: str | None = None
    company_name: str = Field(min_length=1)
    employer_entity: str = Field(min_length=1)
    role_title: str = Field(min_length=1)
    raw_description_sanitized: str = Field(min_length=1)
    recipient_email: str | None = None
    ats_platform: str | None = None
    channel_checked_at: AwareDatetime | None = None
    matched_profile_id: UUID | None = None
    matched_keywords: list[str] = Field(default_factory=list)
    state: JobState = JobState.DISCOVERED
    missing_question: str | None = None
    discovered_at: AwareDatetime
    trace_id: str = Field(min_length=1)


class GeoEvaluation(StrictModel):
    """Calibrated geographical and candidate-timezone eligibility verdict."""

    eligible: bool
    authorization_verdict: Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]
    timezone_overlap_hours: float = Field(ge=0.0, le=24.0)
    evidence_span: str = Field(min_length=1)
    confidence_method: str = Field(min_length=1)
    calibrated_score: float = Field(ge=0.0, le=1.0)

    def requires_human_review(
        self,
        *,
        min_confidence: float = 0.85,
        min_overlap_hours: float = 3.0,
    ) -> bool:
        """Return True when the lead must route to GEO_REVIEW."""
        if self.authorization_verdict == "AMBIGUOUS":
            return True
        return (
            self.calibrated_score < min_confidence
            or self.timezone_overlap_hours < min_overlap_hours
        )


class EntailmentAudit(StrictModel):
    """Dual Gatekeeper audit record for a tailored resume claim."""

    verdict: Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]
    claim_text: str = Field(min_length=1)
    source_bullet_id: str = Field(min_length=1)
    numeric_check_passed: bool
    retry_count: int = Field(ge=0, le=2)


class TailoredBulletDiff(StrictModel):
    """Per-bullet diff displayed in the HITL review UI."""

    bullet_id: str = Field(min_length=1)
    original_text: str = Field(min_length=1)
    tailored_text: str = Field(min_length=1)
    entailment_verdict: Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]
    relevance_score: float = Field(ge=0.0, le=1.0)


class AppliedLedgerEntry(StrictModel):
    """90-day / indefinite dedup ledger entry for submitted applications."""

    ledger_id: UUID
    job_id: UUID
    ats_req_id: str | None = None
    employer_entity: str = Field(min_length=1)
    canonical_url: AnyHttpUrl
    role_title: str = Field(min_length=1)
    email_company_title_key: str | None = None
    channel: Literal["playwright_ats", "resend_email", "manual_external"]
    applied_at: AwareDatetime
    expires_at: AwareDatetime | None = None
    description_embedding: list[float] | None = None

    @model_validator(mode="after")
    def _validate_expiry_policy(self) -> "AppliedLedgerEntry":
        if self.ats_req_id is not None:
            if self.expires_at is not None:
                raise ValueError("expires_at must be None when ats_req_id is present")
        else:
            expected = self.applied_at + timedelta(days=90)
            if self.expires_at != expected:
                raise ValueError(
                    "expires_at must equal applied_at + 90 days when ats_req_id is absent"
                )
        return self


class EmailOutboxRecord(StrictModel):
    """Transactional email outbox record for Channel B (Resend + IMAP)."""

    outbox_id: UUID
    job_id: UUID
    idempotency_key: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    recipient_email: str = Field(min_length=3)
    status: Literal["SENDING", "SENT", "CONFIRMED", "BOUNCED", "FAILED"]
    sent_at: AwareDatetime | None = None


class SpendLedgerEntry(StrictModel):
    """Unit-economics ledger entry enforced by the Budget Governor."""

    spend_id: UUID
    job_id: UUID | None = None
    service: Literal[
        "llm_cloud", "llm_local", "serper", "resend", "vps_fixed", "playwright_serverless"
    ]
    stage: str = Field(min_length=1)
    model_or_provider: str = Field(min_length=1)
    cost_usd: float = Field(ge=0.0, allow_inf_nan=False)
    recorded_at: AwareDatetime


class ObservabilitySummary(StrictModel):
    """Pipeline funnel, unit economics, quality, and connector health summary."""

    funnel_counts: dict[str, int]
    monthly_spend_usd: float = Field(ge=0.0, allow_inf_nan=False)
    daily_spend_usd: float = Field(ge=0.0, allow_inf_nan=False)
    daily_tier_b_throttled: bool
    cost_per_confirmed_app_usd: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    nli_false_rejection_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    fallback_to_master_rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    median_dwell_seconds: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    connector_health: dict[str, dict[str, Annotated[float, Field(allow_inf_nan=False)] | int]]
    candidate_country: str = "NG"
    candidate_timezone: str = "Africa/Lagos"
