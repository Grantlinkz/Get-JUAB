"""Lazy backfill for active-space pgvector embeddings across `jobs` and `applied_ledger`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import AppliedLedgerRow, JobRow
from src.core.logging import get_logger
from src.intelligence.prefilter import Embedder

logger = get_logger(__name__)

_JOB_BACKFILL_DAYS = 14
_LEDGER_BACKFILL_DAYS = 90


def active_embedding_attr(
    settings: Settings,
) -> Literal["description_embedding_768", "description_embedding"]:
    """Return the ORM attribute name for the active `LLM_ROUTE_MODE` embedding column."""
    return (
        "description_embedding_768"
        if settings.LLM_ROUTE_MODE == "local"
        else "description_embedding"
    )


def _format_job_text(role_title: str, raw_description_sanitized: str) -> str:
    return f"{role_title}\n{raw_description_sanitized}".strip()


async def backfill_active_embeddings(
    session: AsyncSession,
    *,
    embedder: Embedder,
    settings: Settings | None = None,
    batch_size: int = 20,
    now: datetime | None = None,
) -> dict[str, int]:
    """Backfill NULL active-column embeddings for 14-day `jobs` and 90-day `applied_ledger`."""
    cfg = settings or get_settings()
    reference = now or datetime.now(UTC)
    attr = active_embedding_attr(cfg)
    job_col = getattr(JobRow, attr)
    ledger_col = getattr(AppliedLedgerRow, attr)

    job_cutoff = reference - timedelta(days=_JOB_BACKFILL_DAYS)
    jobs_backfilled = 0
    while True:
        missing_jobs = list(
            (
                await session.execute(
                    select(JobRow)
                    .where(JobRow.discovered_at >= job_cutoff, job_col.is_(None))
                    .order_by(JobRow.discovered_at.desc())
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not missing_jobs:
            break
        texts = [_format_job_text(r.role_title, r.raw_description_sanitized) for r in missing_jobs]
        vectors = await embedder.embed(texts, session=session, trace_id="backfill-jobs")
        batch_count = 0
        for row, vec in zip(missing_jobs, vectors, strict=True):
            if vec is not None:
                setattr(row, attr, vec)
                jobs_backfilled += 1
                batch_count += 1
        if batch_count == 0 or len(missing_jobs) < batch_size:
            break

    ledger_cutoff = reference - timedelta(days=_LEDGER_BACKFILL_DAYS)
    ledger_backfilled = 0
    while True:
        missing_ledger_pairs = list(
            (
                await session.execute(
                    select(AppliedLedgerRow, JobRow)
                    .join(JobRow, AppliedLedgerRow.job_id == JobRow.job_id)
                    .where(
                        ledger_col.is_(None),
                        AppliedLedgerRow.applied_at >= ledger_cutoff,
                        or_(
                            AppliedLedgerRow.expires_at.is_(None),
                            AppliedLedgerRow.expires_at > reference,
                        ),
                    )
                    .order_by(AppliedLedgerRow.applied_at.desc())
                    .limit(batch_size)
                )
            ).all()
        )
        if not missing_ledger_pairs:
            break

        batch_count = 0
        to_embed_ledger: list[tuple[AppliedLedgerRow, JobRow]] = []
        for ledger_row, job_row in missing_ledger_pairs:
            existing_vec = getattr(job_row, attr)
            if existing_vec is not None:
                setattr(ledger_row, attr, list(existing_vec))
                ledger_backfilled += 1
                batch_count += 1
            else:
                to_embed_ledger.append((ledger_row, job_row))

        if to_embed_ledger:
            texts = [
                _format_job_text(job_row.role_title, job_row.raw_description_sanitized)
                for _, job_row in to_embed_ledger
            ]
            vectors = await embedder.embed(texts, session=session, trace_id="backfill-ledger")
            for (ledger_row, job_row), vec in zip(to_embed_ledger, vectors, strict=True):
                if vec is not None:
                    setattr(ledger_row, attr, vec)
                    setattr(job_row, attr, vec)
                    ledger_backfilled += 1
                    batch_count += 1
        if batch_count == 0 or len(missing_ledger_pairs) < batch_size:
            break

    if jobs_backfilled or ledger_backfilled:
        logger.info(
            "active_embeddings_backfilled",
            route_mode=cfg.LLM_ROUTE_MODE,
            column=attr,
            jobs_backfilled=jobs_backfilled,
            ledger_backfilled=ledger_backfilled,
            stage="embedding_backfill",
        )
    return {"jobs_backfilled": jobs_backfilled, "ledger_backfilled": ledger_backfilled}
