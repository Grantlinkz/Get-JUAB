"""Add tailoring_audits table for per-bullet diffs and Dual Gatekeeper audits.

Revision ID: 0002_tailoring_artifacts
Revises: 0001_initial_schema
Create Date: 2026-12-13 11:15:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_tailoring_artifacts"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tailoring_audits",
        sa.Column("audit_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.job_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("bullet_id", sa.String(length=128), nullable=False),
        sa.Column("original_text", sa.Text(), nullable=False),
        sa.Column("tailored_text", sa.Text(), nullable=False),
        sa.Column("entailment_verdict", sa.String(length=32), nullable=False),
        sa.Column("numeric_check_passed", sa.Boolean(), nullable=False),
        sa.Column("relevance_score", sa.Double(), nullable=False),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "fallback_to_master",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "entailment_verdict IN ('ENTAILED', 'EXAGGERATED', 'UNSUPPORTED')",
            name="ck_tailoring_audits_verdict",
        ),
        sa.CheckConstraint(
            "retry_count >= 0 AND retry_count <= 2", name="ck_tailoring_audits_retry"
        ),
        sa.UniqueConstraint("job_id", "bullet_id", name="uq_tailoring_audits_job_bullet"),
    )
    op.create_index("ix_tailoring_audits_job_id", "tailoring_audits", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_tailoring_audits_job_id", table_name="tailoring_audits")
    op.drop_table("tailoring_audits")
