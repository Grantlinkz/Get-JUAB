"""Three-layer deduplication and 14-day employer_entity cooldown."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import AppliedLedgerRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState

logger = get_logger(__name__)

_IN_FLIGHT_COOLDOWN_STATES: tuple[str, ...] = (
    JobState.SENDING.value,
    JobState.SUBMITTING.value,
    JobState.SUBMIT_UNKNOWN.value,
    JobState.SUBMITTED.value,
)


def compute_content_hash(raw_description_sanitized: str) -> str:
    """Compute SHA-256 hex digest for normalized description content."""
    normalized = " ".join(raw_description_sanitized.split()).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


@dataclass(frozen=True, slots=True)
class DedupCandidate:
    """Normalized candidate fields evaluated by `ThreeLayerDeduplicator`."""

    job_id: UUID
    canonical_url: str
    ats_req_id: str | None
    content_hash: str
    employer_entity: str
    normalized_role_title: str
    description_embedding: list[float] | None = None
    recipient_email: str | None = None


@dataclass(frozen=True, slots=True)
class DedupResult:
    """Outcome of 3-layer deduplication."""

    outcome: Literal["unique", "discovery_duplicate", "applied_duplicate"]
    reason: str | None = None
    dedup_flag: Literal["none", "borderline_match"] = "none"
    matched_job_id: UUID | None = None


class ThreeLayerDeduplicator:
    """Enforce 14-day discovery dedup, 90-day applied ledger, and 14-day cooldown."""

    def __init__(
        self,
        *,
        discovery_window_days: int = 14,
        employer_cooldown_days: int | None = None,
        similarity_duplicate_threshold: float = 0.88,
        similarity_borderline_threshold: float = 0.80,
        settings: Settings | None = None,
    ) -> None:
        cfg = settings or get_settings()
        self._settings = cfg
        self._discovery_window_days = discovery_window_days
        self._employer_cooldown_days = (
            cfg.EMPLOYER_COOLDOWN_DAYS if employer_cooldown_days is None else employer_cooldown_days
        )
        self._dup_threshold = similarity_duplicate_threshold
        self._borderline_threshold = similarity_borderline_threshold

    async def evaluate(
        self,
        session: AsyncSession,
        candidate: DedupCandidate,
        *,
        now: datetime | None = None,
    ) -> DedupResult:
        """Evaluate candidate against Layer 2/3 applied rules first, then Layer 1 discovery."""
        reference = now or datetime.now(UTC)

        # Layer 2: 90-day applied_ledger (indefinite per ats_req_id)
        layer2 = await self._check_applied_ledger(session, candidate, reference)
        if layer2 is not None:
            return layer2

        # Layer 3: Agency-repost embedding similarity + 14-day employer_entity cooldown
        layer3 = await self._check_agency_and_cooldown(session, candidate, reference)
        if layer3 is not None:
            return layer3

        # Layer 1: 14-day discovery dedup
        return await self._check_discovery_window(session, candidate, reference)

    async def _check_applied_ledger(
        self,
        session: AsyncSession,
        candidate: DedupCandidate,
        reference: datetime,
    ) -> DedupResult | None:
        if candidate.ats_req_id:
            stmt = (
                select(AppliedLedgerRow.job_id)
                .where(AppliedLedgerRow.ats_req_id == candidate.ats_req_id)
                .limit(1)
            )
            matched = (await session.execute(stmt)).scalar_one_or_none()
            if matched is not None:
                return DedupResult(
                    outcome="applied_duplicate",
                    reason="applied_ledger_ats_req_id",
                    matched_job_id=matched,
                )

        email_key: str | None = None
        if candidate.recipient_email:
            email_key = (
                f"{candidate.recipient_email.strip().lower()}|"
                f"{candidate.employer_entity}|"
                f"{candidate.normalized_role_title}"
            )

        active_clauses = [AppliedLedgerRow.canonical_url == candidate.canonical_url]
        if email_key is not None:
            active_clauses.append(AppliedLedgerRow.email_company_title_key == email_key)

        stmt = (
            select(AppliedLedgerRow.job_id)
            .where(
                or_(
                    AppliedLedgerRow.expires_at.is_(None),
                    AppliedLedgerRow.expires_at > reference,
                ),
                or_(*active_clauses),
            )
            .limit(1)
        )
        matched = (await session.execute(stmt)).scalar_one_or_none()
        if matched is not None:
            return DedupResult(
                outcome="applied_duplicate",
                reason="applied_ledger_url_or_email_key",
                matched_job_id=matched,
            )
        return None

    async def _check_agency_and_cooldown(
        self,
        session: AsyncSession,
        candidate: DedupCandidate,
        reference: datetime,
    ) -> DedupResult | None:
        cooldown_cutoff = reference - timedelta(days=self._employer_cooldown_days)

        applied_cooldown = await session.execute(
            select(AppliedLedgerRow.job_id)
            .where(
                AppliedLedgerRow.employer_entity == candidate.employer_entity,
                AppliedLedgerRow.applied_at >= cooldown_cutoff,
            )
            .limit(1)
        )
        matched = applied_cooldown.scalar_one_or_none()
        if matched is not None:
            return DedupResult(
                outcome="applied_duplicate",
                reason="employer_entity_cooldown_applied",
                matched_job_id=matched,
            )

        inflight_cooldown = await session.execute(
            select(JobRow.job_id)
            .where(
                JobRow.job_id != candidate.job_id,
                JobRow.employer_entity == candidate.employer_entity,
                JobRow.state.in_(_IN_FLIGHT_COOLDOWN_STATES),
                JobRow.state_entered_at >= cooldown_cutoff,
            )
            .limit(1)
        )
        matched = inflight_cooldown.scalar_one_or_none()
        if matched is not None:
            return DedupResult(
                outcome="applied_duplicate",
                reason="employer_entity_cooldown_inflight",
                matched_job_id=matched,
            )

        if candidate.description_embedding is not None:
            active_col = (
                AppliedLedgerRow.description_embedding_768
                if self._settings.LLM_ROUTE_MODE == "local"
                else AppliedLedgerRow.description_embedding
            )
            distance_expr = active_col.cosine_distance(candidate.description_embedding)
            max_distance = 1.0 - self._dup_threshold
            ann_stmt = (
                select(AppliedLedgerRow.job_id, distance_expr.label("cosine_distance"))
                .where(
                    active_col.is_not(None),
                    or_(
                        AppliedLedgerRow.expires_at.is_(None),
                        AppliedLedgerRow.expires_at > reference,
                    ),
                    distance_expr < max_distance,
                )
                .order_by(distance_expr.asc())
                .limit(1)
            )
            ann_match = (await session.execute(ann_stmt)).first()
            if ann_match is not None:
                return DedupResult(
                    outcome="applied_duplicate",
                    reason="agency_repost_embedding_match",
                    matched_job_id=ann_match[0],
                )
        return None

    async def _check_discovery_window(
        self,
        session: AsyncSession,
        candidate: DedupCandidate,
        reference: datetime,
    ) -> DedupResult:
        window_cutoff = reference - timedelta(days=self._discovery_window_days)

        exact_clauses = [
            JobRow.canonical_url == candidate.canonical_url,
            JobRow.content_hash == candidate.content_hash,
        ]
        if candidate.ats_req_id:
            exact_clauses.append(JobRow.ats_req_id == candidate.ats_req_id)

        exact_stmt = (
            select(JobRow.job_id)
            .where(
                JobRow.job_id != candidate.job_id,
                JobRow.discovered_at >= window_cutoff,
                or_(*exact_clauses),
            )
            .limit(1)
        )
        exact_match = (await session.execute(exact_stmt)).scalar_one_or_none()
        if exact_match is not None:
            return DedupResult(
                outcome="discovery_duplicate",
                reason="discovery_exact_match",
                matched_job_id=exact_match,
            )

        job_emb_col = (
            JobRow.description_embedding_768
            if self._settings.LLM_ROUTE_MODE == "local"
            else JobRow.description_embedding
        )
        composite_stmt = select(JobRow.job_id, job_emb_col).where(
            and_(
                JobRow.job_id != candidate.job_id,
                JobRow.discovered_at >= window_cutoff,
                JobRow.employer_entity == candidate.employer_entity,
                JobRow.normalized_role_title == candidate.normalized_role_title,
            )
        )
        composite_rows = (await session.execute(composite_stmt)).all()
        borderline_flag: Literal["none", "borderline_match"] = "none"

        for row_job_id, row_emb in composite_rows:
            if candidate.description_embedding is not None and row_emb is not None:
                sim = cosine_similarity(candidate.description_embedding, list(row_emb))
                if sim > self._dup_threshold:
                    return DedupResult(
                        outcome="discovery_duplicate",
                        reason="discovery_composite_embedding_match",
                        matched_job_id=row_job_id,
                    )
                if sim >= self._borderline_threshold:
                    borderline_flag = "borderline_match"
            else:
                return DedupResult(
                    outcome="discovery_duplicate",
                    reason="discovery_composite_title_match",
                    matched_job_id=row_job_id,
                )

        if borderline_flag == "borderline_match":
            logger.info(
                "dedup_borderline_match_flagged",
                job_id=str(candidate.job_id),
                employer_entity=candidate.employer_entity,
                stage="dedup",
            )
        return DedupResult(outcome="unique", dedup_flag=borderline_flag)
