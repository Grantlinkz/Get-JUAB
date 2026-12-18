"""Initial schema for Get JUAB (jobs, applied_ledger, email_outbox, bounce_suppression, spend_ledger).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-13 10:25:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ALL_JOB_STATES = (
    "'DISCOVERED', 'DEDUPED', 'LIVE_VERIFIED', 'GEO_REVIEW', 'GEO_APPROVED', "
    "'GEO_REJECTED', 'TAILORED', 'VERIFIED', 'AWAITING_APPROVAL', 'NO_CHANNEL', "
    "'PAUSED_QUESTION', 'CAPTCHA_PAUSED', 'SUBMITTING', 'SUBMIT_UNKNOWN', "
    "'SENDING', 'SUBMITTED', 'CONFIRMED', 'RETRY', 'FAILED', 'EXPIRED', 'DUPLICATE_APPLIED'"
)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "jobs",
        sa.Column("job_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_tier", sa.String(length=16), nullable=False),
        sa.Column("connector", sa.String(length=64), nullable=False),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("ats_req_id", sa.String(length=255), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("company_name", sa.String(length=255), nullable=False),
        sa.Column("employer_entity", sa.String(length=255), nullable=False),
        sa.Column("role_title", sa.String(length=255), nullable=False),
        sa.Column("normalized_role_title", sa.String(length=255), nullable=False),
        sa.Column("raw_description_sanitized", sa.Text(), nullable=False),
        sa.Column("description_embedding", Vector(1536), nullable=True),
        sa.Column(
            "dedup_flag",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'none'"),
        ),
        sa.Column(
            "state",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'DISCOVERED'"),
        ),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("state_entered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("human_reject_reason", sa.Text(), nullable=True),
        sa.Column("channel", sa.String(length=32), nullable=True),
        sa.Column("recipient_email", sa.String(length=320), nullable=True),
        sa.Column("trace_id", sa.String(length=128), nullable=False),
        sa.Column("discovered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("source_tier IN ('tier_a', 'tier_b')", name="ck_jobs_source_tier"),
        sa.CheckConstraint("dedup_flag IN ('none', 'borderline_match')", name="ck_jobs_dedup_flag"),
        sa.CheckConstraint(f"state IN ({_ALL_JOB_STATES})", name="ck_jobs_state"),
        sa.CheckConstraint(
            "channel IS NULL OR channel IN ('playwright_ats', 'resend_email')",
            name="ck_jobs_channel",
        ),
    )
    op.create_index("ix_jobs_queue_claim", "jobs", ["state", "lease_expires_at", "next_retry_at"])
    op.create_index("ix_jobs_canonical_url", "jobs", ["canonical_url"])
    op.create_index("ix_jobs_ats_req_id", "jobs", ["ats_req_id"])
    op.create_index("ix_jobs_content_hash", "jobs", ["content_hash"])
    op.create_index(
        "ix_jobs_dedup_composite",
        "jobs",
        ["employer_entity", "normalized_role_title", "discovered_at"],
    )

    op.create_table(
        "applied_ledger",
        sa.Column("ledger_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.job_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ats_req_id", sa.String(length=255), nullable=True),
        sa.Column("employer_entity", sa.String(length=255), nullable=False),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("role_title", sa.String(length=255), nullable=False),
        sa.Column("email_company_title_key", sa.String(length=512), nullable=True),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("description_embedding", Vector(1536), nullable=True),
        sa.CheckConstraint(
            "channel IN ('playwright_ats', 'resend_email')", name="ck_applied_ledger_channel"
        ),
    )
    op.create_index("ix_applied_ledger_job_id", "applied_ledger", ["job_id"])
    op.create_index("ix_applied_ledger_ats_req_id", "applied_ledger", ["ats_req_id"])
    op.create_index(
        "ix_applied_ledger_employer_applied", "applied_ledger", ["employer_entity", "applied_at"]
    )
    op.create_index("ix_applied_ledger_email_key", "applied_ledger", ["email_company_title_key"])

    op.create_table(
        "email_outbox",
        sa.Column("outbox_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.job_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False, unique=True),
        sa.Column("message_id", sa.String(length=512), nullable=False, unique=True),
        sa.Column("recipient_email", sa.String(length=320), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'SENDING'"),
        ),
        sa.Column("resend_email_id", sa.String(length=255), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('SENDING', 'SENT', 'CONFIRMED', 'BOUNCED', 'FAILED')",
            name="ck_email_outbox_status",
        ),
    )
    op.create_index("ix_email_outbox_job_id", "email_outbox", ["job_id"])
    op.create_index("ix_email_outbox_status", "email_outbox", ["status"])

    op.create_table(
        "bounce_suppression",
        sa.Column("suppression_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("recipient_email", sa.String(length=320), nullable=False, unique=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("bounce_type", sa.String(length=64), nullable=False),
        sa.Column(
            "source_job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.job_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("suppressed_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "spend_ledger",
        sa.Column("spend_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.job_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("service", sa.String(length=32), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=False),
        sa.Column("model_or_provider", sa.String(length=128), nullable=False),
        sa.Column("cost_usd", sa.Double(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "service IN ('llm_cloud', 'llm_local', 'serper', 'resend', 'vps_fixed')",
            name="ck_spend_ledger_service",
        ),
    )
    op.create_index("ix_spend_ledger_recorded_at", "spend_ledger", ["recorded_at"])


def downgrade() -> None:
    op.drop_index("ix_spend_ledger_recorded_at", table_name="spend_ledger")
    op.drop_table("spend_ledger")
    op.drop_table("bounce_suppression")
    op.drop_index("ix_email_outbox_status", table_name="email_outbox")
    op.drop_index("ix_email_outbox_job_id", table_name="email_outbox")
    op.drop_table("email_outbox")
    op.drop_index("ix_applied_ledger_email_key", table_name="applied_ledger")
    op.drop_index("ix_applied_ledger_employer_applied", table_name="applied_ledger")
    op.drop_index("ix_applied_ledger_ats_req_id", table_name="applied_ledger")
    op.drop_index("ix_applied_ledger_job_id", table_name="applied_ledger")
    op.drop_table("applied_ledger")
    op.drop_index("ix_jobs_dedup_composite", table_name="jobs")
    op.drop_index("ix_jobs_content_hash", table_name="jobs")
    op.drop_index("ix_jobs_ats_req_id", table_name="jobs")
    op.drop_index("ix_jobs_canonical_url", table_name="jobs")
    op.drop_index("ix_jobs_queue_claim", table_name="jobs")
    op.drop_table("jobs")
