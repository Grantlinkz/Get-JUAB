"""Enable defense-in-depth PostgreSQL Row-Level Security (RLS) on tenant-owned tables.

Revision ID: 0016_postgres_rls_policies
Revises: 0015_tenant_scope_existing_tables
Create Date: 2027-01-01 07:00:00+01:00

Policies isolate rows by `app.current_user_id` session setting when set via
`SET LOCAL app.current_user_id = '<uuid>'`. Background workers connecting as the
table owner (or with `BYPASSRLS`) continue to process multi-tenant queues safely.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0016_postgres_rls_policies"
down_revision: str | Sequence[str] | None = "0015_tenant_scope_existing_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TENANT_TABLES: tuple[str, ...] = (
    "user_api_keys",
    "candidate_facts",
    "archetypes",
    "jobs",
    "applied_ledger",
    "email_outbox",
    "bounce_suppression",
    "spend_ledger",
    "tailoring_audits",
    "telegram_interrupt_log",
    "resume_profiles",
    "telegram_ingest_cursors",
    "telegram_seen_messages",
    "telegram_pending_leads",
)


def upgrade() -> None:
    for table in _TENANT_TABLES:
        policy_name = f"rls_{table}_tenant_isolation"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {policy_name} ON {table}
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
    for table in reversed(_TENANT_TABLES):
        policy_name = f"rls_{table}_tenant_isolation"
        op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
