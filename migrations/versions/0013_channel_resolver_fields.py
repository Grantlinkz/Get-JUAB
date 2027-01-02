"""Add ats_platform and channel_checked_at columns to jobs for ChannelResolver.

Revision ID: 0013_channel_resolver_fields
Revises: 0012_telegram_durable_ingestion
Create Date: 2026-12-31 02:00:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_channel_resolver_fields"
down_revision: str | Sequence[str] | None = "0012_telegram_durable_ingestion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("ats_platform", sa.String(length=32), nullable=True))
    op.add_column(
        "jobs",
        sa.Column("channel_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_jobs_channel_checked_at", "jobs", ["channel_checked_at"])


def downgrade() -> None:
    op.drop_index("ix_jobs_channel_checked_at", table_name="jobs")
    op.drop_column("jobs", "channel_checked_at")
    op.drop_column("jobs", "ats_platform")
