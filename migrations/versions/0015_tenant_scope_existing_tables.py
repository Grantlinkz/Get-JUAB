"""Backfill v1.1 rows to legacy tenant UUID and tenant-scope existing tables.

Revision ID: 0015_tenant_scope_existing_tables
Revises: 0014_clerk_multitenancy_and_byok
Create Date: 2027-01-01 06:51:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015_tenant_scope_tables"
down_revision: str | Sequence[str] | None = "0014_clerk_multitenancy_and_byok"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEGACY_TENANT_ID = "00000000-0000-0000-0000-000000000001"
_TENANT_TABLES: tuple[str, ...] = (
    "jobs",
    "applied_ledger",
    "email_outbox",
    "bounce_suppression",
    "spend_ledger",
    "tailoring_audits",
    "telegram_interrupt_log",
    "resume_profiles",
    "telegram_ingest_cursors",
    "telegram_seen_messages",
    "telegram_pending_leads",
)


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            INSERT INTO users (
                user_id, clerk_user_id, email, country, timezone,
                working_hours, plan, status, onboarding_completed_at
            )
            VALUES (
                CAST(:uid AS uuid), 'legacy_single_tenant', 'legacy@local.invalid', 'NG', 'Africa/Lagos',
                '09:00-18:00', 'managed', 'active', NOW()
            )
            ON CONFLICT (user_id) DO NOTHING
            """
        ).bindparams(uid=_LEGACY_TENANT_ID)
    )

    for table in _TENANT_TABLES:
        op.add_column(
            table,
            sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        )
        op.execute(
            sa.text(
                f"UPDATE {table} SET user_id = CAST(:uid AS uuid) WHERE user_id IS NULL"
            ).bindparams(uid=_LEGACY_TENANT_ID)
        )
        op.alter_column(table, "user_id", nullable=False)
        op.create_foreign_key(
            f"fk_{table}_user_id",
            table,
            "users",
            ["user_id"],
            ["user_id"],
            ondelete="CASCADE",
        )

    op.add_column(
        "jobs",
        sa.Column(
            "canonical_job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("canonical_jobs.canonical_job_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_jobs_tenant_queue_claim",
        "jobs",
        ["user_id", "state", "lease_expires_at", "next_retry_at"],
    )
    op.create_index(
        "ix_applied_ledger_user_employer_applied",
        "applied_ledger",
        ["user_id", "employer_entity", "applied_at"],
    )
    op.create_index("ix_spend_ledger_user_recorded", "spend_ledger", ["user_id", "recorded_at"])
    op.create_index(
        "ix_telegram_interrupt_log_user_local_date",
        "telegram_interrupt_log",
        ["user_id", "local_date"],
    )
    op.create_index(
        "ix_resume_profiles_user_active",
        "resume_profiles",
        ["user_id", "is_active", "archived_at"],
    )

    # Replace global UNIQUE(recipient_email) on bounce_suppression with UNIQUE(user_id, recipient_email)
    op.drop_constraint(
        "bounce_suppression_recipient_email_key", "bounce_suppression", type_="unique"
    )
    op.create_unique_constraint(
        "uq_bounce_suppression_user_email",
        "bounce_suppression",
        ["user_id", "recipient_email"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_bounce_suppression_user_email", "bounce_suppression", type_="unique")
    # Preserve tenant-specific bounce rows before deduplicating back to global UNIQUE(recipient_email).
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS bounce_suppression_downgrade_archive (
            suppression_id UUID PRIMARY KEY,
            user_id UUID NOT NULL,
            recipient_email VARCHAR(320) NOT NULL,
            reason TEXT NOT NULL,
            bounce_type VARCHAR(64) NOT NULL,
            source_job_id UUID,
            suppressed_at TIMESTAMPTZ NOT NULL,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        WITH ranked AS (
            SELECT
                suppression_id, user_id, recipient_email, reason, bounce_type,
                source_job_id, suppressed_at,
                ROW_NUMBER() OVER (
                    PARTITION BY recipient_email
                    ORDER BY suppressed_at ASC, suppression_id ASC
                ) AS rn
            FROM bounce_suppression
        ),
        moved AS (
            INSERT INTO bounce_suppression_downgrade_archive (
                suppression_id, user_id, recipient_email, reason, bounce_type,
                source_job_id, suppressed_at
            )
            SELECT
                suppression_id, user_id, recipient_email, reason, bounce_type,
                source_job_id, suppressed_at
            FROM ranked
            WHERE rn > 1
            ON CONFLICT (suppression_id) DO NOTHING
            RETURNING suppression_id
        )
        DELETE FROM bounce_suppression
        WHERE suppression_id IN (SELECT suppression_id FROM moved)
        """
    )
    op.create_unique_constraint(
        "bounce_suppression_recipient_email_key",
        "bounce_suppression",
        ["recipient_email"],
    )

    op.drop_index("ix_resume_profiles_user_active", table_name="resume_profiles")
    op.drop_index(
        "ix_telegram_interrupt_log_user_local_date",
        table_name="telegram_interrupt_log",
    )
    op.drop_index("ix_spend_ledger_user_recorded", table_name="spend_ledger")
    op.drop_index("ix_applied_ledger_user_employer_applied", table_name="applied_ledger")
    op.drop_index("ix_jobs_tenant_queue_claim", table_name="jobs")
    op.drop_column("jobs", "canonical_job_id")

    for table in reversed(_TENANT_TABLES):
        op.drop_constraint(f"fk_{table}_user_id", table, type_="foreignkey")
        op.drop_column(table, "user_id")

    op.execute(
        sa.text(
            "DELETE FROM users WHERE user_id = CAST(:uid AS uuid) AND clerk_user_id = 'legacy_single_tenant'"
        ).bindparams(uid=_LEGACY_TENANT_ID)
    )
