"""Add serper_cache table for Tier B 24-hour TTL cached search dorks.

Revision ID: 0004_serper_cache
Revises: 0003_outbox_attempt_and_spend_status
Create Date: 2026-12-14 08:05:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_serper_cache"
down_revision: str | Sequence[str] | None = "0003_outbox_attempt_and_spend_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "serper_cache",
        sa.Column("cache_key", sa.String(length=64), primary_key=True),
        sa.Column("normalized_query", sa.Text(), nullable=False),
        sa.Column("locale", sa.String(length=16), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column("results_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_serper_cache_expires_at", "serper_cache", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_serper_cache_expires_at", table_name="serper_cache")
    op.drop_table("serper_cache")
