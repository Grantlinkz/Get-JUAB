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
    op.drop_constraint("ck_spend_ledger_service", "spend_ledger", type_="check")
    op.create_check_constraint("ck_spend_ledger_service", "spend_ledger", _OLD_CHECK)

