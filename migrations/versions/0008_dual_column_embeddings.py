"""Add dual-column 768-dim pgvector embeddings and HNSW cosine indexes.

Revision ID: 0008_dual_column_embeddings
Revises: 0007_job_approved_at
Create Date: 2026-12-26 08:30:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision: str = "0008_dual_column_embeddings"
down_revision: str | Sequence[str] | None = "0007_job_approved_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("description_embedding_768", Vector(768), nullable=True))
    op.add_column(
        "applied_ledger", sa.Column("description_embedding_768", Vector(768), nullable=True)
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_jobs_description_embedding_hnsw "
        "ON jobs USING hnsw (description_embedding vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_jobs_description_embedding_768_hnsw "
        "ON jobs USING hnsw (description_embedding_768 vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_applied_ledger_description_embedding_hnsw "
        "ON applied_ledger USING hnsw (description_embedding vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_applied_ledger_description_embedding_768_hnsw "
        "ON applied_ledger USING hnsw (description_embedding_768 vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_applied_ledger_description_embedding_768_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_applied_ledger_description_embedding_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_jobs_description_embedding_768_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_jobs_description_embedding_hnsw")
    op.drop_column("applied_ledger", "description_embedding_768")
    op.drop_column("jobs", "description_embedding_768")
