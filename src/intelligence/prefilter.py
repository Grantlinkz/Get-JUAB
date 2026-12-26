"""Multi-archetype embedding pre-filter and recall telemetry."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.llm_router import LiteLLMRouter
from src.core.logging import get_logger
from src.core.schemas.fixtures import ArchetypesConfig, ArchetypeSpec
from src.intelligence.sanitizer import sanitize_text

logger = get_logger(__name__)

_DEFAULT_ARCHETYPES_PATH = Path(__file__).resolve().parents[2] / "seed" / "archetypes.json"
_TOKEN_RE = re.compile(r"[a-z0-9_+.\-#]{2,}")


class Embedder(Protocol):
    """Protocol for computing dense embedding vectors for one or more texts."""

    async def embed(
        self,
        texts: list[str],
        *,
        session: AsyncSession | None = None,
        job_id: UUID | None = None,
        trace_id: str | None = None,
    ) -> list[list[float]]:
        """Return one embedding vector per input text."""
        ...


class LiteLLMEmbedder:
    """Cloud embedder routed through `LiteLLMRouter` and `BudgetGovernor`."""

    def __init__(
        self,
        *,
        llm_router: LiteLLMRouter | None = None,
        settings: Settings | None = None,
        stage: str = "prefilter_embedding",
    ) -> None:
        self._settings = settings or get_settings()
        self._router = llm_router or LiteLLMRouter(settings=self._settings)
        self._stage = stage

    async def embed(
        self,
        texts: list[str],
        *,
        session: AsyncSession | None = None,
        job_id: UUID | None = None,
        trace_id: str | None = None,
    ) -> list[list[float]]:
        """Compute embeddings via `LiteLLMRouter.embed_cloud` (respecting `LLM_ROUTE_MODE`)."""
        if session is None:
            raise ValueError("LiteLLMEmbedder requires an AsyncSession for BudgetGovernor tracking")
        return await self._router.embed_cloud(
            session,
            texts=texts,
            model=None,
            stage=self._stage,
            job_id=job_id,
            trace_id=trace_id,
        )


class DeterministicHashEmbedder:
    """Offline deterministic bag-of-tokens hash embedder for unit tests and dry runs."""

    def __init__(self, *, dim: int = 256) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self._dim = dim

    async def embed(
        self,
        texts: list[str],
        *,
        session: AsyncSession | None = None,
        job_id: UUID | None = None,
        trace_id: str | None = None,
    ) -> list[list[float]]:
        """Return L2-normalized deterministic vectors."""
        del session, job_id, trace_id
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self._dim
            tokens = _TOKEN_RE.findall(text.lower())
            for tok in tokens:
                digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
                idx = int.from_bytes(digest[:4], "big") % self._dim
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                vec[idx] += sign
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0.0:
                vec = [v / norm for v in vec]
            vectors.append(vec)
        return vectors


@dataclass(frozen=True, slots=True)
class PrefilterResult:
    """Result of multi-archetype cosine-similarity pre-filtering."""

    job_id: UUID | None
    matched_archetype: str
    similarity: float
    passed_floor: bool
    hitl_preapproval_eligible: bool
    archetype_scores: dict[str, float]
    job_embedding: tuple[float, ...] = ()


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity safely, returning `0.0` for empty or zero-norm vectors."""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b, strict=True):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    sim = dot / (math.sqrt(norm_a) * math.sqrt(norm_b))
    return max(-1.0, min(1.0, sim))


def format_archetype_text(archetype: ArchetypeSpec) -> str:
    """Render an archetype definition into a canonical embedding string."""
    keywords = ", ".join(archetype.keywords)
    return f"{archetype.title}. {archetype.description} Keywords: {keywords}"


def load_archetypes_config(path: Path | None = None) -> ArchetypesConfig:
    """Load and validate `seed/archetypes.json`."""
    target = path or _DEFAULT_ARCHETYPES_PATH
    return ArchetypesConfig.model_validate_json(target.read_text(encoding="utf-8"))


class MultiArchetypePrefilter:
    """Scores sanitized job descriptions against target role archetypes."""

    def __init__(
        self,
        *,
        embedder: Embedder | None = None,
        settings: Settings | None = None,
        archetypes_config: ArchetypesConfig | None = None,
        archetypes_path: Path | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._embedder: Embedder = embedder or LiteLLMEmbedder(settings=self._settings)
        self._config = archetypes_config or load_archetypes_config(archetypes_path)
        self._floor = self._settings.PREFILTER_ARCHETYPE_FLOOR
        self._hitl_gate = self._settings.HITL_PREAPPROVAL_GATE
        self._archetype_vectors_by_mode: dict[str, dict[str, list[float]]] = {}

    async def _ensure_archetype_vectors(
        self,
        *,
        session: AsyncSession | None,
        trace_id: str | None,
    ) -> dict[str, list[float]]:
        mode = self._settings.LLM_ROUTE_MODE
        cached = self._archetype_vectors_by_mode.get(mode)
        if cached is not None:
            return cached
        texts = [format_archetype_text(a) for a in self._config.archetypes]
        vectors = await self._embedder.embed(texts, session=session, trace_id=trace_id)
        if len(vectors) != len(self._config.archetypes):
            raise ValueError("Archetype embedding count mismatch")
        mode_vectors = {
            archetype.archetype_id: vec
            for archetype, vec in zip(self._config.archetypes, vectors, strict=True)
        }
        self._archetype_vectors_by_mode[mode] = mode_vectors
        return mode_vectors

    async def score_job(
        self,
        *,
        description: str,
        role_title: str = "",
        job_id: UUID | None = None,
        trace_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> PrefilterResult:
        """Compute max cosine similarity across archetypes and emit recall telemetry."""
        sanitized_title = sanitize_text(role_title) if role_title else ""
        sanitized_desc = sanitize_text(description)
        query_text = (
            f"{sanitized_title}\n{sanitized_desc}".strip() if sanitized_title else sanitized_desc
        )

        archetype_vectors = await self._ensure_archetype_vectors(session=session, trace_id=trace_id)
        [job_vector] = await self._embedder.embed(
            [query_text], session=session, job_id=job_id, trace_id=trace_id
        )

        scores: dict[str, float] = {
            archetype_id: cosine_similarity(job_vector, arch_vec)
            for archetype_id, arch_vec in archetype_vectors.items()
        }
        matched_archetype = max(scores, key=lambda k: (scores[k], k))
        max_similarity = scores[matched_archetype]
        passed_floor = max_similarity > self._floor
        hitl_preapproval_eligible = max_similarity > self._hitl_gate

        logger.info(
            "prefilter_recall_telemetry",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            matched_archetype=matched_archetype,
            similarity=round(max_similarity, 6),
            passed_floor=passed_floor,
            hitl_preapproval_eligible=hitl_preapproval_eligible,
        )
        return PrefilterResult(
            job_id=job_id,
            matched_archetype=matched_archetype,
            similarity=max_similarity,
            passed_floor=passed_floor,
            hitl_preapproval_eligible=hitl_preapproval_eligible,
            archetype_scores=scores,
            job_embedding=tuple(job_vector),
        )
