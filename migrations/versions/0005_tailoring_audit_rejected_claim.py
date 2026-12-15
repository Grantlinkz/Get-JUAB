"""Add rejected_claim_text column to tailoring_audits.

Revision ID: 0005_tailoring_audit_rejected_claim
Revises: 0004_serper_cache
Create Date: 2026-12-14 09:42:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_tailoring_audit_rejected_claim"
down_revision: str | Sequence[str] | None = "0004_serper_cache"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tailoring_audits",
        sa.Column("rejected_claim_text", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tailoring_audits", "rejected_claim_text")
