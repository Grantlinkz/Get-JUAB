"""Lazy backfill for active-space pgvector embeddings across `jobs` and `applied_ledger`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import AppliedLedgerRow, JobRow, ResumeProfileRow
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


def active_profile_embedding_attr(
    settings: Settings,
) -> Literal["embedding_768", "embedding_1536"]:
    """Return the ORM attribute name for the active `resume_profiles` embedding column."""
    return "embedding_768" if settings.LLM_ROUTE_MODE == "local" else "embedding_1536"


def _format_job_text(role_title: str, raw_description_sanitized: str) -> str:
    return f"{role_title}\n{raw_description_sanitized}".strip()


def _format_profile_text(row: ResumeProfileRow) -> str:
    resume_data = row.resume_json if isinstance(row.resume_json, dict) else {}
    raw_profile = resume_data.get("profile")
    profile = raw_profile if isinstance(raw_profile, dict) else {}
    headline = str(profile.get("headline", ""))
    raw_skills = resume_data.get("skills")
    skills = [str(s) for s in raw_skills] if isinstance(raw_skills, list) else []
    kw_str = ", ".join(str(k) for k in (row.keywords or []))
    skills_str = ", ".join(skills)
    return f"{row.name}. {headline}. Keywords: {kw_str}. Skills: {skills_str}".strip()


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

    profile_attr = active_profile_embedding_attr(cfg)
    profile_col = getattr(ResumeProfileRow, profile_attr)
    profiles_backfilled = 0
    while True:
        missing_profiles = list(
            (
                await session.execute(
                    select(ResumeProfileRow)
                    .where(
                        ResumeProfileRow.archived_at.is_(None),
                        profile_col.is_(None),
                    )
                    .order_by(ResumeProfileRow.updated_at.desc())
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )
        if not missing_profiles:
            break
        captured_versions = [(p, int(p.version)) for p in missing_profiles]
        texts = [_format_profile_text(p) for p in missing_profiles]
        vectors = await embedder.embed(texts, session=session, trace_id="backfill-profiles")
        batch_count = 0
        for (p_row, expected_version), vec in zip(captured_versions, vectors, strict=True):
            if vec is not None:
                res = await session.execute(
                    update(ResumeProfileRow)
                    .where(
                        ResumeProfileRow.profile_id == p_row.profile_id,
                        ResumeProfileRow.version == expected_version,
                        profile_col.is_(None),
                    )
                    .values(**{profile_attr: vec})
                )
                updated = int(getattr(res, "rowcount", 0) or 0)
                if updated > 0:
                    profiles_backfilled += updated
                    batch_count += updated
        if batch_count == 0 or len(missing_profiles) < batch_size:
            break

    if profiles_backfilled:
        logger.info(
            "profile_embeddings_backfilled",
            route_mode=cfg.LLM_ROUTE_MODE,
            column=profile_attr,
            profiles_backfilled=profiles_backfilled,
            stage="embedding_backfill",
        )

    return {
        "jobs_backfilled": jobs_backfilled,
        "ledger_backfilled": ledger_backfilled,
        "profiles_backfilled": profiles_backfilled,
    }
