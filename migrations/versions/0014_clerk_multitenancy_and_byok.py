"""Create multi-tenant Clerk, BYOK vault, billing, facts, archetypes, and shared tables.

Revision ID: 0014_clerk_multitenancy_and_byok
Revises: 0013_channel_resolver_fields
Create Date: 2027-01-01 06:50:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0014_clerk_multitenancy_and_byok"
down_revision: str | Sequence[str] | None = "0013_channel_resolver_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("clerk_user_id", sa.String(length=128), nullable=False, unique=True),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("full_name", sa.String(length=200), nullable=True),
        sa.Column("avatar_url", sa.Text(), nullable=True),
        sa.Column("country", sa.CHAR(length=2), nullable=True),
        sa.Column(
            "preferred_currency",
            sa.CHAR(length=3),
            nullable=False,
            server_default=sa.text("'USD'"),
        ),
        sa.Column(
            "plan",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'free'"),
        ),
        sa.Column(
            "timezone",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'UTC'"),
        ),
        sa.Column(
            "working_hours",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'09:00-18:00'"),
        ),
        sa.Column(
            "min_timezone_overlap_hours",
            sa.Double(),
            nullable=False,
            server_default=sa.text("3.0"),
        ),
        sa.Column(
            "enabled_niche_boards",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "visa_sponsorship_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "llm_route_mode",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'cloud'"),
        ),
        sa.Column("cloud_mini_model", sa.String(length=128), nullable=True),
        sa.Column("tailor_model", sa.String(length=128), nullable=True),
        sa.Column("nli_judge_model", sa.String(length=128), nullable=True),
        sa.Column("telegram_chat_id", sa.String(length=64), nullable=True),
        sa.Column(
            "auto_submit",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "hitl_max_daily_interrupts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("12"),
        ),
        sa.Column(
            "budget_monthly_cap_usd",
            sa.Double(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column(
            "budget_daily_soft_usd",
            sa.Double(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column(
            "budget_daily_hard_usd",
            sa.Double(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column("onboarding_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("plan IN ('free', 'flexible', 'managed')", name="ck_users_plan"),
        sa.CheckConstraint("llm_route_mode IN ('local', 'cloud')", name="ck_users_llm_route_mode"),
        sa.CheckConstraint("status IN ('active', 'suspended', 'deleted')", name="ck_users_status"),
        sa.CheckConstraint(
            "hitl_max_daily_interrupts >= 1 AND hitl_max_daily_interrupts <= 50",
            name="ck_users_hitl_cap",
        ),
    )
    op.create_index("ix_users_status", "users", ["status"])

    op.create_table(
        "user_api_keys",
        sa.Column("key_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column(
            "label",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("key_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("key_nonce", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("key_fingerprint_last4", sa.String(length=8), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "validation_status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'unverified'"),
        ),
        sa.Column("last_validation_error", sa.String(length=255), nullable=True),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.UniqueConstraint("user_id", "provider", name="uq_user_api_keys_user_provider"),
        sa.CheckConstraint(
            "provider IN ('openai', 'anthropic', 'gemini')",
            name="ck_user_api_keys_provider",
        ),
        sa.CheckConstraint(
            "validation_status IN ('unverified', 'valid', 'invalid')",
            name="ck_user_api_keys_validation_status",
        ),
    )

    op.create_table(
        "pricing_matrix",
        sa.Column("price_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("plan", sa.String(length=24), nullable=False),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("ppp_tier", sa.String(length=16), nullable=False),
        sa.Column("gateway", sa.String(length=24), nullable=False),
        sa.Column("gateway_plan_id", sa.String(length=128), nullable=False),
        sa.Column("base_usd", sa.Numeric(10, 2), nullable=False),
        sa.Column("ppp_multiplier", sa.Numeric(4, 2), nullable=False),
        sa.Column("active_local_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("last_fx_rate", sa.Numeric(18, 6), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint("plan IN ('flexible', 'managed')", name="ck_pricing_matrix_plan"),
        sa.CheckConstraint(
            "ppp_tier IN ('tier_1', 'tier_2', 'tier_3')",
            name="ck_pricing_matrix_ppp_tier",
        ),
        sa.CheckConstraint(
            "gateway IN ('paddle', 'paystack', 'flutterwave')",
            name="ck_pricing_matrix_gateway",
        ),
    )
    op.create_index(
        "ix_pricing_matrix_lookup",
        "pricing_matrix",
        ["plan", "currency", "ppp_tier", "is_active"],
    )

    op.create_table(
        "subscriptions",
        sa.Column("subscription_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("plan", sa.String(length=24), nullable=False),
        sa.Column("gateway", sa.String(length=24), nullable=False),
        sa.Column("gateway_subscription_id", sa.String(length=128), nullable=False, unique=True),
        sa.Column("gateway_customer_id", sa.String(length=128), nullable=True),
        sa.Column("currency", sa.CHAR(length=3), nullable=False),
        sa.Column("amount_paid_local", sa.Numeric(12, 2), nullable=False),
        sa.Column("amount_paid_usd_equiv", sa.Numeric(10, 2), nullable=False),
        sa.Column("billing_country", sa.CHAR(length=2), nullable=True),
        sa.Column("ip_country", sa.CHAR(length=2), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column(
            "daily_playwright_limit",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("monthly_app_quota", sa.Integer(), nullable=True),
        sa.Column("current_period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint(
            "plan IN ('free', 'flexible', 'managed')",
            name="ck_subscriptions_plan",
        ),
        sa.CheckConstraint(
            "gateway IN ('paddle', 'paystack', 'flutterwave')",
            name="ck_subscriptions_gateway",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'past_due', 'canceled', 'expired')",
            name="ck_subscriptions_status",
        ),
    )
    op.create_index("ix_subscriptions_user_status", "subscriptions", ["user_id", "status"])

    op.create_table(
        "billing_webhook_events",
        sa.Column("event_pk", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("gateway", sa.String(length=24), nullable=False),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.UniqueConstraint("gateway", "event_id", name="uq_billing_webhook_events_gateway_event"),
        sa.CheckConstraint(
            "gateway IN ('paddle', 'paystack', 'flutterwave', 'clerk')",
            name="ck_billing_webhook_events_gateway",
        ),
    )

    op.create_table(
        "candidate_facts",
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "low_stakes_facts",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("sensitive_facts_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("sensitive_facts_nonce", sa.LargeBinary(), nullable=True),
        sa.Column("key_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("fx_dated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
    )

    op.create_table(
        "archetypes",
        sa.Column("archetype_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(1536), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index("ix_archetypes_user_active", "archetypes", ["user_id", "is_active"])
    op.create_index(
        "ix_archetypes_embedding_hnsw",
        "archetypes",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )

    op.create_table(
        "canonical_jobs",
        sa.Column("canonical_job_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("ats_req_id", sa.String(length=255), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("company_name", sa.String(length=255), nullable=False),
        sa.Column("role_title", sa.String(length=255), nullable=False),
        sa.Column("raw_description_sanitized", sa.Text(), nullable=False),
        sa.Column("description_embedding", Vector(1536), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column(
            "last_verified_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index("ix_canonical_jobs_url", "canonical_jobs", ["canonical_url"])
    op.create_index("ix_canonical_jobs_ats_req_id", "canonical_jobs", ["ats_req_id"])
    op.create_index(
        "ix_canonical_jobs_embedding_hnsw",
        "canonical_jobs",
        ["description_embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"description_embedding": "vector_cosine_ops"},
    )

    op.create_table(
        "global_hard_bounces",
        sa.Column("recipient_email", sa.String(length=320), primary_key=True),
        sa.Column("bounce_code", sa.String(length=32), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "first_bounced_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("global_hard_bounces")
    op.drop_index("ix_canonical_jobs_embedding_hnsw", table_name="canonical_jobs")
    op.drop_index("ix_canonical_jobs_ats_req_id", table_name="canonical_jobs")
    op.drop_index("ix_canonical_jobs_url", table_name="canonical_jobs")
    op.drop_table("canonical_jobs")
    op.drop_index("ix_archetypes_embedding_hnsw", table_name="archetypes")
    op.drop_index("ix_archetypes_user_active", table_name="archetypes")
    op.drop_table("archetypes")
    op.drop_table("candidate_facts")
    op.drop_table("billing_webhook_events")
    op.drop_index("ix_subscriptions_user_status", table_name="subscriptions")
    op.drop_table("subscriptions")
    op.drop_index("ix_pricing_matrix_lookup", table_name="pricing_matrix")
    op.drop_table("pricing_matrix")
    op.drop_table("user_api_keys")
    op.drop_index("ix_users_status", table_name="users")
    op.drop_table("users")
