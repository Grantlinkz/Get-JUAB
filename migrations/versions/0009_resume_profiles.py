"""Add resume_profiles table and matched profile columns on jobs.

Revision ID: 0009_resume_profiles
Revises: 0008_dual_column_embeddings
Create Date: 2026-12-27 11:15:00+01:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0009_resume_profiles"
down_revision: str | Sequence[str] | None = "0008_dual_column_embeddings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "resume_profiles",
        sa.Column("profile_id", PG_UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "keywords",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("resume_json", JSONB, nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("is_confirmed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("embedding_1536", Vector(1536), nullable=True),
        sa.Column("embedding_768", Vector(768), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_resume_profiles_active_confirmed",
        "resume_profiles",
        ["is_active", "is_confirmed", "archived_at"],
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_resume_profiles_embedding_1536_hnsw "
        "ON resume_profiles USING hnsw (embedding_1536 vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_resume_profiles_embedding_768_hnsw "
        "ON resume_profiles USING hnsw (embedding_768 vector_cosine_ops)"
    )

    op.add_column(
        "jobs",
        sa.Column(
            "matched_profile_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("resume_profiles.profile_id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.add_column(
        "jobs",
        sa.Column(
            "matched_keywords",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "jobs",
        sa.Column("matched_profile_snapshot", JSONB, nullable=True),
    )
    op.create_index("ix_jobs_matched_profile_id", "jobs", ["matched_profile_id"])


def downgrade() -> None:
    op.drop_index("ix_jobs_matched_profile_id", table_name="jobs")
    op.drop_column("jobs", "matched_profile_snapshot")
    op.drop_column("jobs", "matched_keywords")
    op.drop_column("jobs", "matched_profile_id")

    op.execute("DROP INDEX IF EXISTS ix_resume_profiles_embedding_768_hnsw")
    op.execute("DROP INDEX IF EXISTS ix_resume_profiles_embedding_1536_hnsw")
    op.drop_index("ix_resume_profiles_active_confirmed", table_name="resume_profiles")
    op.drop_table("resume_profiles")
