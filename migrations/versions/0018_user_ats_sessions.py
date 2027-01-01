"""Add `user_ats_sessions` table for encrypted Playwright `storage_state` blobs.

Revision ID: 0018_user_ats_sessions
Revises: 0017_playwright_serverless_spend
Create Date: 2027-01-01 08:35:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018_user_ats_sessions"
down_revision: str | Sequence[str] | None = "0017_playwright_serverless_spend"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_ats_sessions",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default=sa.text("'active'")
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("user_id", "platform", name="uq_user_ats_sessions_user_platform"),
        sa.CheckConstraint(
            "platform IN ('wellfound', 'indeed', 'myjobmag', 'jobberman')",
            name="ck_user_ats_sessions_platform",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'expired')",
            name="ck_user_ats_sessions_status",
        ),
    )
    op.create_index("ix_user_ats_sessions_user_status", "user_ats_sessions", ["user_id", "status"])
    op.execute("ALTER TABLE user_ats_sessions ENABLE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY rls_user_ats_sessions_tenant_isolation ON user_ats_sessions
        USING (
            current_setting('app.current_user_id', true) IS NULL
            OR user_id = current_setting('app.current_user_id', true)::uuid
        )
        WITH CHECK (
            current_setting('app.current_user_id', true) IS NULL
            OR user_id = current_setting('app.current_user_id', true)::uuid
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS rls_user_ats_sessions_tenant_isolation ON user_ats_sessions")
    op.execute("ALTER TABLE user_ats_sessions DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_user_ats_sessions_user_status", table_name="user_ats_sessions")
    op.drop_table("user_ats_sessions")
