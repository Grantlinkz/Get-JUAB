"""Add `jobs.approved_at` for committed HITL execution authorization.

Revision ID: 0007_job_approved_at
Revises: 0006_milestone_4b_hitl_fields
Create Date: 2026-12-20 10:15:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_job_approved_at"
down_revision: str | Sequence[str] | None = "0006_milestone_4b_hitl_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "approved_at")
