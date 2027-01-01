"""Allow `playwright_serverless` service in `spend_ledger.ck_spend_ledger_service`.

Revision ID: 0017_playwright_serverless_spend
Revises: 0016_postgres_rls_policies
Create Date: 2027-01-01 07:45:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0017_playwright_serverless_spend"
down_revision: str | Sequence[str] | None = "0016_postgres_rls_policies"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_CHECK = (
    "service IN ('llm_cloud', 'llm_local', 'serper', 'resend', 'vps_fixed', "
    "'playwright_serverless')"
)
_OLD_CHECK = "service IN ('llm_cloud', 'llm_local', 'serper', 'resend', 'vps_fixed')"


def upgrade() -> None:
    op.drop_constraint("ck_spend_ledger_service", "spend_ledger", type_="check")
    op.create_check_constraint("ck_spend_ledger_service", "spend_ledger", _NEW_CHECK)


def downgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS spend_ledger_playwright_serverless_archive (
            spend_id UUID PRIMARY KEY,
            user_id UUID NOT NULL,
            job_id UUID,
            service VARCHAR(32) NOT NULL,
            stage VARCHAR(64) NOT NULL,
            model_or_provider VARCHAR(128) NOT NULL,
            cost_usd DOUBLE PRECISION NOT NULL,
            status VARCHAR(32) NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL,
            archived_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        WITH moved AS (
            INSERT INTO spend_ledger_playwright_serverless_archive (
                spend_id, user_id, job_id, service, stage,
                model_or_provider, cost_usd, status, recorded_at
            )
            SELECT
                spend_id, user_id, job_id, service, stage,
                model_or_provider, cost_usd, status, recorded_at
            FROM spend_ledger
            WHERE service = 'playwright_serverless'
            ON CONFLICT (spend_id) DO NOTHING
            RETURNING spend_id
        )
        DELETE FROM spend_ledger
        WHERE spend_id IN (SELECT spend_id FROM moved)
        """
    )
    op.drop_constraint("ck_spend_ledger_service", "spend_ledger", type_="check")
    op.create_check_constraint("ck_spend_ledger_service", "spend_ledger", _OLD_CHECK)

