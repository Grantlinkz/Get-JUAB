"""Unit tests for Milestone 3 multi-archetype embedding pre-filter."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.intelligence.prefilter import (
    DeterministicHashEmbedder,
    MultiArchetypePrefilter,
    cosine_similarity,
)


class _StubEmbedder:
    """Controlled embedder mapping texts to fixed vectors for threshold testing."""

    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self._mapping = mapping

    async def embed(
        self,
        texts: list[str],
        *,
        session: AsyncSession | None = None,
        job_id: object = None,
        trace_id: str | None = None,
    ) -> list[list[float]]:
        del session, job_id, trace_id
        out: list[list[float]] = []
        for text in texts:
            matched = [0.0, 0.0, 1.0]
            for key, vec in self._mapping.items():
                if key in text:
                    matched = vec
                    break
            out.append(matched)
        return out


def test_cosine_similarity_handles_zero_and_orthogonal_vectors() -> None:
    """Cosine similarity returns 0.0 for empty/zero vectors and exact dot for unit vectors."""
    assert cosine_similarity([], []) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == 0.0
    assert pytest.approx(1.0) == cosine_similarity([1.0, 0.0], [1.0, 0.0])


@pytest.mark.asyncio
async def test_prefilter_floor_and_hitl_preapproval_thresholds() -> None:
    """Verify > 0.55 archetype floor and > 0.72 HITL pre-approval gate."""
    settings = Settings(_env_file=None, PREFILTER_ARCHETYPE_FLOOR=0.55, HITL_PREAPPROVAL_GATE=0.72)
    embedder = _StubEmbedder(
        {
            "Senior Backend & Distributed Systems Engineer": [1.0, 0.0, 0.0, 0.0],
            "AI / ML Platform": [0.0, 1.0, 0.0, 0.0],
            "Full-Stack Python": [0.0, 0.0, 1.0, 0.0],
            "high_match_jd": [0.8, 0.0, 0.0, 0.6],  # cos = 0.80 (> 0.72)
            "mid_match_jd": [0.6, 0.0, 0.0, 0.8],  # cos = 0.60 (> 0.55, <= 0.72)
            "low_match_jd": [0.4, 0.0, 0.0, 0.9165],  # cos ~ 0.40 (<= 0.55)
        }
    )
    prefilter = MultiArchetypePrefilter(embedder=embedder, settings=settings)

    high = await prefilter.score_job(description="high_match_jd", job_id=uuid4(), trace_id="t-1")
    assert high.matched_archetype == "backend_distributed_systems"
    assert high.passed_floor is True
    assert high.hitl_preapproval_eligible is True

    mid = await prefilter.score_job(description="mid_match_jd", job_id=uuid4(), trace_id="t-2")
    assert mid.passed_floor is True
    assert mid.hitl_preapproval_eligible is False

    low = await prefilter.score_job(description="low_match_jd", job_id=uuid4(), trace_id="t-3")
    assert low.passed_floor is False
    assert low.hitl_preapproval_eligible is False


@pytest.mark.asyncio
async def test_prefilter_deterministic_hash_embedder_matches_backend_archetype() -> None:
    """Offline DeterministicHashEmbedder ranks backend JD highest on backend_distributed_systems."""
    prefilter = MultiArchetypePrefilter(
        embedder=DeterministicHashEmbedder(dim=256),
        settings=Settings(_env_file=None),
    )
    res = await prefilter.score_job(
        role_title="Senior Backend Engineer",
        description="Build Python FastAPI AsyncIO PostgreSQL distributed systems and queues.",
        job_id=uuid4(),
        trace_id="t-hash",
    )
    assert res.matched_archetype == "backend_distributed_systems"
    assert isinstance(res.similarity, float)
    assert set(res.archetype_scores.keys()) == {
        "backend_distributed_systems",
        "ai_ml_platform",
        "fullstack_python_ts",
    }
    vals: Sequence[float] = list(res.archetype_scores.values())
    assert all(-1.0 <= v <= 1.0 for v in vals)
