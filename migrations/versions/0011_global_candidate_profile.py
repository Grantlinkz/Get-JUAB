"""Rename telegram_interrupt_log.lagos_date to local_date for global candidate timezones.

Revision ID: 0011_global_candidate_profile
Revises: 0010_telegram_group_ingestion
Create Date: 2026-12-27 13:15:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

from src.core.config import get_settings

revision: str = "0011_global_candidate_profile"
down_revision: str | Sequence[str] | None = "0010_telegram_group_ingestion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    tz_name = ZoneInfo(get_settings().CANDIDATE_TIMEZONE).key
    op.drop_index("ix_telegram_interrupt_log_lagos_date", table_name="telegram_interrupt_log")
    op.alter_column("telegram_interrupt_log", "lagos_date", new_column_name="local_date")
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            sa.text(
                "UPDATE telegram_interrupt_log "
                "SET local_date = (sent_at AT TIME ZONE :tz)::date"
            ).bindparams(tz=tz_name)
        )
    op.create_index(
        "ix_telegram_interrupt_log_local_date", "telegram_interrupt_log", ["local_date"]
    )


def downgrade() -> None:
    op.drop_index("ix_telegram_interrupt_log_local_date", table_name="telegram_interrupt_log")
    op.alter_column("telegram_interrupt_log", "local_date", new_column_name="lagos_date")
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            sa.text(
                "UPDATE telegram_interrupt_log "
                "SET lagos_date = (sent_at AT TIME ZONE 'Africa/Lagos')::date"
            )
        )
    op.create_index(
        "ix_telegram_interrupt_log_lagos_date", "telegram_interrupt_log", ["lagos_date"]
    )
