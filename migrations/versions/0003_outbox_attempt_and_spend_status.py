"""Add payload_hash and attempt_id to email_outbox, and status to spend_ledger.

Revision ID: 0003_outbox_attempt_and_spend_status
Revises: 0002_tailoring_artifacts
Create Date: 2026-12-13 12:05:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_outbox_attempt_and_spend_status"
down_revision: str | Sequence[str] | None = "0002_tailoring_artifacts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("email_outbox", sa.Column("payload_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "email_outbox",
        sa.Column("attempt_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "spend_ledger",
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'settled'"),
        ),
    )
    op.create_check_constraint(
        "ck_spend_ledger_status",
        "spend_ledger",
        "status IN ('reserved', 'settled', 'needs_reconciliation', 'released')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_spend_ledger_status", "spend_ledger", type_="check")
    op.drop_column("spend_ledger", "status")
    op.drop_column("email_outbox", "attempt_id")
    op.drop_column("email_outbox", "payload_hash")
