"""Add tier_c source_tier, manual_external channel, and telegram_ingest_cursors.

Revision ID: 0010_telegram_group_ingestion
Revises: 0009_resume_profiles
Create Date: 2026-12-27 12:25:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_telegram_group_ingestion"
down_revision: str | Sequence[str] | None = "0009_resume_profiles"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_jobs_source_tier", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_source_tier",
        "jobs",
        "source_tier IN ('tier_a', 'tier_b', 'tier_c')",
    )

    op.drop_constraint("ck_jobs_channel", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_channel",
        "jobs",
        "channel IS NULL OR channel IN ('playwright_ats', 'resend_email', 'manual_external')",
    )

    op.drop_constraint("ck_applied_ledger_channel", "applied_ledger", type_="check")
    op.create_check_constraint(
        "ck_applied_ledger_channel",
        "applied_ledger",
        "channel IN ('playwright_ats', 'resend_email', 'manual_external')",
    )

    op.create_table(
        "telegram_ingest_cursors",
        sa.Column("chat_id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column("last_message_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("update_offset", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("telegram_ingest_cursors")

    op.drop_constraint("ck_applied_ledger_channel", "applied_ledger", type_="check")
    op.create_check_constraint(
        "ck_applied_ledger_channel",
        "applied_ledger",
        "channel IN ('playwright_ats', 'resend_email')",
    )

    op.drop_constraint("ck_jobs_channel", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_channel",
        "jobs",
        "channel IS NULL OR channel IN ('playwright_ats', 'resend_email')",
    )

    op.drop_constraint("ck_jobs_source_tier", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_source_tier",
        "jobs",
        "source_tier IN ('tier_a', 'tier_b')",
    )
