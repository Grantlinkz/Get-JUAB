"""Add telegram_seen_messages and telegram_pending_leads for durable Telegram ingestion.

Revision ID: 0012_telegram_durable_ingestion
Revises: 0011_global_candidate_profile
Create Date: 2026-12-31 02:30:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0012_telegram_durable_ingestion"
down_revision: str | Sequence[str] | None = "0011_global_candidate_profile"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "telegram_seen_messages",
        sa.Column("chat_id", sa.String(length=128), primary_key=True, nullable=False),
        sa.Column("message_id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column(
            "seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_table(
        "telegram_pending_leads",
        sa.Column("lead_id", PG_UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("job_id", PG_UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column("spec_json", JSONB, nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_telegram_pending_leads_due",
        "telegram_pending_leads",
        ["next_retry_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_telegram_pending_leads_due", table_name="telegram_pending_leads")
    op.drop_table("telegram_pending_leads")
    op.drop_table("telegram_seen_messages")
