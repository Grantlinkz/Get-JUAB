"""Add Milestone 4B HITL, observability, and Telegram interrupt log schema.

Revision ID: 0006_milestone_4b_hitl_fields
Revises: 0005_tailoring_audit_rejected_claim
Create Date: 2026-12-15 02:10:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_milestone_4b_hitl_fields"
down_revision: str | Sequence[str] | None = "0005_tailoring_audit_rejected_claim"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("archetype", sa.String(length=128), nullable=True))
    op.add_column("jobs", sa.Column("geo_evaluation", postgresql.JSONB(), nullable=True))
    op.add_column("jobs", sa.Column("pdf_path", sa.Text(), nullable=True))
    op.add_column("jobs", sa.Column("pdf_page_count", sa.Integer(), nullable=True))
    op.add_column("jobs", sa.Column("ats_parse_accuracy", sa.Double(), nullable=True))
    op.add_column(
        "jobs",
        sa.Column(
            "approve_sensitive_fields",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column("jobs", sa.Column("dwell_seconds", sa.Double(), nullable=True))
    op.add_column(
        "jobs",
        sa.Column("screening_answers_override", postgresql.JSONB(), nullable=True),
    )
    op.add_column("jobs", sa.Column("missing_question", sa.Text(), nullable=True))
    op.add_column("jobs", sa.Column("handoff_url", sa.Text(), nullable=True))
    op.add_column("jobs", sa.Column("confirmation_id", sa.String(length=255), nullable=True))
    op.add_column("jobs", sa.Column("reconcile_notes", sa.Text(), nullable=True))
    op.create_index("ix_jobs_archetype", "jobs", ["archetype"])

    op.create_table(
        "telegram_interrupt_log",
        sa.Column("interrupt_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("lagos_date", sa.Date(), nullable=False),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.job_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("priority", sa.String(length=32), nullable=False),
        sa.Column("message_kind", sa.String(length=64), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "priority IN ('high', 'digest')",
            name="ck_telegram_interrupt_priority",
        ),
    )
    op.create_index(
        "ix_telegram_interrupt_log_lagos_date",
        "telegram_interrupt_log",
        ["lagos_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_telegram_interrupt_log_lagos_date", table_name="telegram_interrupt_log")
    op.drop_table("telegram_interrupt_log")

    op.drop_index("ix_jobs_archetype", table_name="jobs")
    op.drop_column("jobs", "reconcile_notes")
    op.drop_column("jobs", "confirmation_id")
    op.drop_column("jobs", "handoff_url")
    op.drop_column("jobs", "missing_question")
    op.drop_column("jobs", "screening_answers_override")
    op.drop_column("jobs", "dwell_seconds")
    op.drop_column("jobs", "approve_sensitive_fields")
    op.drop_column("jobs", "ats_parse_accuracy")
    op.drop_column("jobs", "pdf_page_count")
    op.drop_column("jobs", "pdf_path")
    op.drop_column("jobs", "geo_evaluation")
    op.drop_column("jobs", "archetype")
