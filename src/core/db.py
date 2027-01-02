"""Async SQLAlchemy 2.0 database layer, ORM models, and PostgreSQL/WAL health probes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from src.core.config import Settings, get_settings
from src.core.logging import get_logger
from src.core.schemas.domain import JobState

logger = get_logger(__name__)

_ALL_JOB_STATES_SQL = ", ".join(f"'{s.value}'" for s in JobState)
LEGACY_TENANT_UUID = UUID("00000000-0000-0000-0000-000000000001")


class Base(DeclarativeBase):
    """Declarative base for all Get JUAB PostgreSQL tables."""


class UserRow(Base):
    """Multi-tenant user root synced from Clerk auth (`users`)."""

    __tablename__ = "users"

    user_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    clerk_user_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    country: Mapped[str | None] = mapped_column(CHAR(2), nullable=True)
    preferred_currency: Mapped[str] = mapped_column(
        CHAR(3), nullable=False, default="USD", server_default=text("'USD'")
    )
    plan: Mapped[str] = mapped_column(
        String(24), nullable=False, default="free", server_default=text("'free'")
    )
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="UTC", server_default=text("'UTC'")
    )
    working_hours: Mapped[str] = mapped_column(
        String(16), nullable=False, default="09:00-18:00", server_default=text("'09:00-18:00'")
    )
    min_timezone_overlap_hours: Mapped[float] = mapped_column(
        Double, nullable=False, default=3.0, server_default=text("3.0")
    )
    enabled_niche_boards: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    visa_sponsorship_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    llm_route_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="cloud", server_default=text("'cloud'")
    )
    cloud_mini_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tailor_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    nli_judge_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    telegram_chat_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auto_submit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    hitl_max_daily_interrupts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=12, server_default=text("12")
    )
    budget_monthly_cap_usd: Mapped[float] = mapped_column(
        Double, nullable=False, default=0.0, server_default=text("0.0")
    )
    budget_daily_soft_usd: Mapped[float] = mapped_column(
        Double, nullable=False, default=0.0, server_default=text("0.0")
    )
    budget_daily_hard_usd: Mapped[float] = mapped_column(
        Double, nullable=False, default=0.0, server_default=text("0.0")
    )
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="active", server_default=text("'active'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("plan IN ('free', 'flexible', 'managed')", name="ck_users_plan"),
        CheckConstraint("llm_route_mode IN ('local', 'cloud')", name="ck_users_llm_route_mode"),
        CheckConstraint("status IN ('active', 'suspended', 'deleted')", name="ck_users_status"),
        CheckConstraint(
            "hitl_max_daily_interrupts >= 1 AND hitl_max_daily_interrupts <= 50",
            name="ck_users_hitl_cap",
        ),
        Index("ix_users_status", "status"),
    )


class UserAtsSessionRow(Base):
    """Write-only AES-256-GCM encrypted Playwright `storage_state` per `(user_id, platform)`."""

    __tablename__ = "user_ats_sessions"

    session_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        UniqueConstraint("user_id", "platform", name="uq_user_ats_sessions_user_platform"),
        CheckConstraint(
            "platform IN ('wellfound', 'indeed', 'myjobmag', 'jobberman')",
            name="ck_user_ats_sessions_platform",
        ),
        CheckConstraint(
            "status IN ('active', 'expired')",
            name="ck_user_ats_sessions_status",
        ),
        Index("ix_user_ats_sessions_user_status", "user_id", "status"),
    )


class UserApiKeyRow(Base):
    """Write-only AES-256-GCM encrypted BYOK LLM API key vault (`user_api_keys`)."""

    __tablename__ = "user_api_keys"

    key_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    label: Mapped[str] = mapped_column(
        String(80), nullable=False, default="", server_default=text("''")
    )
    key_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    key_fingerprint_last4: Mapped[str] = mapped_column(String(8), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    validation_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="unverified",
        server_default=text("'unverified'"),
    )
    last_validation_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_validated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        UniqueConstraint("user_id", "provider", name="uq_user_api_keys_user_provider"),
        CheckConstraint(
            "provider IN ('openai', 'anthropic', 'gemini')",
            name="ck_user_api_keys_provider",
        ),
        CheckConstraint(
            "validation_status IN ('unverified', 'valid', 'invalid')",
            name="ck_user_api_keys_validation_status",
        ),
    )


class PricingMatrixRow(Base):
    """Single source of truth for global and PPP pricing (`pricing_matrix`)."""

    __tablename__ = "pricing_matrix"

    price_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    plan: Mapped[str] = mapped_column(String(24), nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    ppp_tier: Mapped[str] = mapped_column(String(16), nullable=False)
    gateway: Mapped[str] = mapped_column(String(24), nullable=False)
    gateway_plan_id: Mapped[str] = mapped_column(String(128), nullable=False)
    base_usd: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    ppp_multiplier: Mapped[float] = mapped_column(Numeric(4, 2), nullable=False)
    active_local_amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    last_fx_rate: Mapped[float | None] = mapped_column(Numeric(18, 6), nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        CheckConstraint("plan IN ('flexible', 'managed')", name="ck_pricing_matrix_plan"),
        CheckConstraint(
            "ppp_tier IN ('tier_1', 'tier_2', 'tier_3')",
            name="ck_pricing_matrix_ppp_tier",
        ),
        CheckConstraint(
            "gateway IN ('paddle', 'paystack', 'flutterwave')",
            name="ck_pricing_matrix_gateway",
        ),
        Index("ix_pricing_matrix_lookup", "plan", "currency", "ppp_tier", "is_active"),
    )


class SubscriptionRow(Base):
    """Normalized subscription record across Paddle, Paystack, and Flutterwave."""

    __tablename__ = "subscriptions"

    subscription_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True
    )
    plan: Mapped[str] = mapped_column(String(24), nullable=False)
    gateway: Mapped[str] = mapped_column(String(24), nullable=False)
    gateway_subscription_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    gateway_customer_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    amount_paid_local: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    amount_paid_usd_equiv: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    billing_country: Mapped[str | None] = mapped_column(CHAR(2), nullable=True)
    ip_country: Mapped[str | None] = mapped_column(CHAR(2), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    daily_playwright_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    monthly_app_quota: Mapped[int | None] = mapped_column(Integer, nullable=True)
    current_period_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        CheckConstraint(
            "plan IN ('free', 'flexible', 'managed')",
            name="ck_subscriptions_plan",
        ),
        CheckConstraint(
            "gateway IN ('paddle', 'paystack', 'flutterwave')",
            name="ck_subscriptions_gateway",
        ),
        CheckConstraint(
            "status IN ('active', 'past_due', 'canceled', 'expired')",
            name="ck_subscriptions_status",
        ),
        Index("ix_subscriptions_user_status", "user_id", "status"),
    )


class BillingWebhookEventRow(Base):
    """Transactional inbox for idempotent webhook processing (`billing_webhook_events`)."""

    __tablename__ = "billing_webhook_events"

    event_pk: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    gateway: Mapped[str] = mapped_column(String(24), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        UniqueConstraint("gateway", "event_id", name="uq_billing_webhook_events_gateway_event"),
        CheckConstraint(
            "gateway IN ('paddle', 'paystack', 'flutterwave', 'clerk')",
            name="ck_billing_webhook_events_gateway",
        ),
    )


class CandidateFactsRow(Base):
    """Per-tenant screening facts with AES-256-GCM encrypted sensitive payload."""

    __tablename__ = "candidate_facts"

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    low_stakes_facts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    sensitive_facts_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    sensitive_facts_nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    key_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    fx_dated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ArchetypeRow(Base):
    """Per-tenant target role archetype embedded with pinned `text-embedding-3-small`."""

    __tablename__ = "archetypes"

    archetype_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(1536), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        Index("ix_archetypes_user_active", "user_id", "is_active"),
        Index(
            "ix_archetypes_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


class CanonicalJobRow(Base):
    """Shared global canonical job description embedded once across all tenants."""

    __tablename__ = "canonical_jobs"

    canonical_job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    ats_req_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role_title: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_description_sanitized: Mapped[str] = mapped_column(Text, nullable=False)
    description_embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    last_verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        Index("ix_canonical_jobs_url", "canonical_url"),
        Index("ix_canonical_jobs_ats_req_id", "ats_req_id"),
        Index(
            "ix_canonical_jobs_embedding_hnsw",
            "description_embedding",
            postgresql_using="hnsw",
            postgresql_ops={"description_embedding": "vector_cosine_ops"},
        ),
    )


class GlobalHardBounceRow(Base):
    """Shared hard-bounce suppression list protecting global sending domain reputation."""

    __tablename__ = "global_hard_bounces"

    recipient_email: Mapped[str] = mapped_column(String(320), primary_key=True)
    bounce_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    first_bounced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class JobRow(Base):
    """Single-transaction PostgreSQL queue & 21-state machine row (`jobs`)."""

    __tablename__ = "jobs"

    job_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    canonical_job_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("canonical_jobs.canonical_job_id", ondelete="SET NULL"),
        nullable=True,
    )
    source_tier: Mapped[str] = mapped_column(String(16), nullable=False)
    connector: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    ats_req_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    employer_entity: Mapped[str] = mapped_column(String(255), nullable=False)
    role_title: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_role_title: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_description_sanitized: Mapped[str] = mapped_column(Text, nullable=False)
    description_embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    description_embedding_768: Mapped[list[float] | None] = mapped_column(
        Vector(768), nullable=True
    )
    dedup_flag: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default=JobState.DISCOVERED.value
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state_entered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    human_reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ats_platform: Mapped[str | None] = mapped_column(String(32), nullable=True)
    channel_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recipient_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    archetype: Mapped[str | None] = mapped_column(String(128), nullable=True)
    matched_profile_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("resume_profiles.profile_id", ondelete="RESTRICT"),
        nullable=True,
    )
    matched_keywords: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    matched_profile_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    geo_evaluation: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    pdf_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    pdf_page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ats_parse_accuracy: Mapped[float | None] = mapped_column(Double, nullable=True)
    approve_sensitive_fields: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dwell_seconds: Mapped[float | None] = mapped_column(Double, nullable=True)
    screening_answers_override: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)
    missing_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    handoff_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reconcile_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace_id: Mapped[str] = mapped_column(String(128), nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        CheckConstraint(
            "source_tier IN ('tier_a', 'tier_b', 'tier_c')", name="ck_jobs_source_tier"
        ),
        CheckConstraint("dedup_flag IN ('none', 'borderline_match')", name="ck_jobs_dedup_flag"),
        CheckConstraint(f"state IN ({_ALL_JOB_STATES_SQL})", name="ck_jobs_state"),
        CheckConstraint(
            "channel IS NULL OR channel IN ('playwright_ats', 'resend_email', 'manual_external')",
            name="ck_jobs_channel",
        ),
        Index("ix_jobs_queue_claim", "state", "lease_expires_at", "next_retry_at"),
        Index(
            "ix_jobs_tenant_queue_claim",
            "user_id",
            "state",
            "lease_expires_at",
            "next_retry_at",
        ),
        Index("ix_jobs_canonical_url", "canonical_url"),
        Index("ix_jobs_ats_req_id", "ats_req_id"),
        Index("ix_jobs_content_hash", "content_hash"),
        Index("ix_jobs_archetype", "archetype"),
        Index("ix_jobs_matched_profile_id", "matched_profile_id"),
        Index(
            "ix_jobs_dedup_composite",
            "employer_entity",
            "normalized_role_title",
            "discovered_at",
        ),
        Index(
            "ix_jobs_description_embedding_hnsw",
            "description_embedding",
            postgresql_using="hnsw",
            postgresql_ops={"description_embedding": "vector_cosine_ops"},
        ),
        Index(
            "ix_jobs_description_embedding_768_hnsw",
            "description_embedding_768",
            postgresql_using="hnsw",
            postgresql_ops={"description_embedding_768": "vector_cosine_ops"},
        ),
    )


class ResumeProfileRow(Base):
    """Multi-resume profile with keywords, validated MasterResume JSON, and dual embeddings."""

    __tablename__ = "resume_profiles"

    profile_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    keywords: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    resume_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    embedding_1536: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    embedding_768: Mapped[list[float] | None] = mapped_column(Vector(768), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        Index(
            "ix_resume_profiles_active_confirmed",
            "is_active",
            "is_confirmed",
            "archived_at",
        ),
        Index(
            "ix_resume_profiles_embedding_1536_hnsw",
            "embedding_1536",
            postgresql_using="hnsw",
            postgresql_ops={"embedding_1536": "vector_cosine_ops"},
        ),
        Index(
            "ix_resume_profiles_embedding_768_hnsw",
            "embedding_768",
            postgresql_using="hnsw",
            postgresql_ops={"embedding_768": "vector_cosine_ops"},
        ),
    )


class AppliedLedgerRow(Base):
    """90-day / indefinite deduplication ledger for submitted applications."""

    __tablename__ = "applied_ledger"

    ledger_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False
    )
    ats_req_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    employer_entity: Mapped[str] = mapped_column(String(255), nullable=False)
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    role_title: Mapped[str] = mapped_column(String(255), nullable=False)
    email_company_title_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    description_embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    description_embedding_768: Mapped[list[float] | None] = mapped_column(
        Vector(768), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "channel IN ('playwright_ats', 'resend_email', 'manual_external')",
            name="ck_applied_ledger_channel",
        ),
        Index("ix_applied_ledger_job_id", "job_id"),
        Index("ix_applied_ledger_ats_req_id", "ats_req_id"),
        Index("ix_applied_ledger_employer_applied", "employer_entity", "applied_at"),
        Index("ix_applied_ledger_email_key", "email_company_title_key"),
        Index(
            "ix_applied_ledger_description_embedding_hnsw",
            "description_embedding",
            postgresql_using="hnsw",
            postgresql_ops={"description_embedding": "vector_cosine_ops"},
        ),
        Index(
            "ix_applied_ledger_description_embedding_768_hnsw",
            "description_embedding_768",
            postgresql_using="hnsw",
            postgresql_ops={"description_embedding_768": "vector_cosine_ops"},
        ),
    )


class EmailOutboxRow(Base):
    """Transactional Resend email outbox (`SENDING` written before external HTTP call)."""

    __tablename__ = "email_outbox"

    outbox_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    message_id: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    recipient_email: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="SENDING")
    resend_email_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('SENDING', 'SENT', 'CONFIRMED', 'BOUNCED', 'FAILED')",
            name="ck_email_outbox_status",
        ),
        Index("ix_email_outbox_job_id", "job_id"),
        Index("ix_email_outbox_status", "status"),
    )


class BounceSuppressionRow(Base):
    """Hard/soft bounce suppression list to protect sender domain reputation."""

    __tablename__ = "bounce_suppression"

    suppression_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    recipient_email: Mapped[str] = mapped_column(String(320), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    bounce_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_job_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("jobs.job_id", ondelete="SET NULL"), nullable=True
    )
    suppressed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        UniqueConstraint("user_id", "recipient_email", name="uq_bounce_suppression_user_email"),
    )


class TelegramIngestCursorRow(Base):
    """Crash-safe per-chat cursor & update offset for Telegram group ingestion."""

    __tablename__ = "telegram_ingest_cursors"

    chat_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    last_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    update_offset: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class TelegramSeenMessageRow(Base):
    """Processed `(chat_id, message_id)` identities for out-of-order replay suppression."""

    __tablename__ = "telegram_seen_messages"

    chat_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class TelegramPendingLeadRow(Base):
    """Durable queue of parsed Telegram leads awaiting capped/retried ingestion."""

    __tablename__ = "telegram_pending_leads"

    lead_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    job_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, unique=True)
    spec_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    __table_args__ = (Index("ix_telegram_pending_leads_due", "next_retry_at", "created_at"),)


class SpendLedgerRow(Base):
    """Unit-economics ledger enforced by the Budget Governor."""

    __tablename__ = "spend_ledger"

    spend_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    job_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("jobs.job_id", ondelete="SET NULL"), nullable=True
    )
    service: Mapped[str] = mapped_column(String(32), nullable=False)
    stage: Mapped[str] = mapped_column(String(64), nullable=False)
    model_or_provider: Mapped[str] = mapped_column(String(128), nullable=False)
    cost_usd: Mapped[float] = mapped_column(Double, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="settled")
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        CheckConstraint(
            "service IN ('llm_cloud', 'llm_local', 'serper', 'resend', 'vps_fixed', 'playwright_serverless')",
            name="ck_spend_ledger_service",
        ),
        CheckConstraint(
            "status IN ('reserved', 'settled', 'needs_reconciliation', 'released')",
            name="ck_spend_ledger_status",
        ),
        Index("ix_spend_ledger_recorded_at", "recorded_at"),
    )


class TailoringAuditRow(Base):
    """Persisted per-bullet tailoring diff, Dual Gatekeeper audit, and fallback state."""

    __tablename__ = "tailoring_audits"

    audit_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    job_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False
    )
    bullet_id: Mapped[str] = mapped_column(String(128), nullable=False)
    original_text: Mapped[str] = mapped_column(Text, nullable=False)
    tailored_text: Mapped[str] = mapped_column(Text, nullable=False)
    rejected_claim_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    entailment_verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    numeric_check_passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    relevance_score: Mapped[float] = mapped_column(Double, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fallback_to_master: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        CheckConstraint(
            "entailment_verdict IN ('ENTAILED', 'EXAGGERATED', 'UNSUPPORTED')",
            name="ck_tailoring_audits_verdict",
        ),
        CheckConstraint("retry_count >= 0 AND retry_count <= 2", name="ck_tailoring_audits_retry"),
        UniqueConstraint("job_id", "bullet_id", name="uq_tailoring_audits_job_bullet"),
        Index("ix_tailoring_audits_job_id", "job_id"),
    )


class SerperCacheRow(Base):
    """24-hour TTL cache for Tier B Serper search dork responses."""

    __tablename__ = "serper_cache"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    normalized_query: Mapped[str] = mapped_column(Text, nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    results_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_serper_cache_expires_at", "expires_at"),)


class TelegramInterruptLogRow(Base):
    """Durable daily interrupt log keyed by candidate local date for <= 12/day cap."""

    __tablename__ = "telegram_interrupt_log"

    interrupt_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        default=LEGACY_TENANT_UUID,
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    job_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("jobs.job_id", ondelete="SET NULL"), nullable=True
    )
    priority: Mapped[str] = mapped_column(String(32), nullable=False)
    message_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        CheckConstraint(
            "priority IN ('high', 'digest')",
            name="ck_telegram_interrupt_priority",
        ),
        Index("ix_telegram_interrupt_log_local_date", "local_date"),
    )


@dataclass(frozen=True, slots=True)
class WalHealthStatus:
    """Result of PostgreSQL WAL archiving health check."""

    ok: bool
    mode: str
    failed_count: int = 0


def create_db_engine(settings: Settings | None = None) -> AsyncEngine:
    """Create bounded asyncpg SQLAlchemy engine sized for a 4 GB RAM VPS."""
    cfg = settings or get_settings()
    return create_async_engine(
        cfg.DATABASE_URL,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        connect_args={
            "command_timeout": 30,
            "server_settings": {"lock_timeout": "5000"},
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create async session maker bound to the provided engine."""
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def set_tenant_rls_context(session: AsyncSession, user_id: UUID) -> None:
    """Bind `app.current_user_id` transaction-locally for PostgreSQL RLS enforcement.

    Must be called inside an active transaction on a connection using a non-BYPASSRLS role
    for request-scoped queries. Background workers keep their separate BYPASSRLS role.
    """
    await session.execute(
        text("SELECT set_config('app.current_user_id', :uid, true)"),
        {"uid": str(user_id)},
    )


async def check_postgres_health(session_factory: async_sessionmaker[AsyncSession]) -> bool:
    """Execute `SELECT 1` to verify PostgreSQL connectivity."""
    try:
        async with session_factory() as session:
            result = await session.execute(text("SELECT 1"))
            return bool(result.scalar_one() == 1)
    except Exception as exc:
        logger.warning("postgres_health_check_failed", error=str(exc))
        return False


async def check_wal_archiving_health(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    allow_disabled: bool = False,
) -> WalHealthStatus:
    """Check `archive_mode` and `pg_stat_archiver`; `archive_mode=off` is healthy only in tests."""
    try:
        async with session_factory() as session:
            mode_res = await session.execute(text("SHOW archive_mode"))
            archive_mode = str(mode_res.scalar_one()).strip().lower()
            if archive_mode == "off":
                return WalHealthStatus(ok=allow_disabled, mode="disabled", failed_count=0)

            stat_res = await session.execute(
                text(
                    "SELECT failed_count, last_archived_time, last_failed_time FROM pg_stat_archiver"
                )
            )
            row = stat_res.first()
            if row is None:
                return WalHealthStatus(ok=True, mode="enabled", failed_count=0)

            failed_count = int(row.failed_count or 0)
            last_archived = row.last_archived_time
            last_failed = row.last_failed_time
            actively_failing = last_failed is not None and (
                last_archived is None or last_failed > last_archived
            )
            return WalHealthStatus(
                ok=not actively_failing,
                mode="enabled" if not actively_failing else "degraded",
                failed_count=failed_count,
            )
    except Exception as exc:
        logger.warning("wal_archiving_health_check_failed", error=str(exc))
        return WalHealthStatus(ok=False, mode="error", failed_count=0)


def _expected_alembic_head() -> str | None:
    try:
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory

        ini_path = Path(__file__).resolve().parents[2] / "alembic.ini"
        if not ini_path.is_file():
            return None
        cfg = Config(str(ini_path))
        return ScriptDirectory.from_config(cfg).get_current_head()
    except Exception:
        return None


async def check_schema_revision_health(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    allow_untracked: bool = False,
) -> bool:
    """Verify `alembic_version` matches the expected head revision."""
    expected_head = _expected_alembic_head()
    if expected_head is None:
        return allow_untracked
    try:
        async with session_factory() as session:
            res = await session.execute(text("SELECT version_num FROM alembic_version"))
            revisions = {str(row[0]) for row in res.all()}
            if expected_head in revisions:
                return True
            logger.warning(
                "schema_revision_mismatch",
                expected=expected_head,
                actual=sorted(revisions),
            )
            return False
    except Exception as exc:
        if allow_untracked:
            return True
        logger.warning("schema_revision_check_failed", error=str(exc))
        return False
