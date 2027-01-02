"""Unit tests for hybrid ResumeProfileRouter, backfill, and worker snapshot wiring."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from src.core.config import Settings
from src.core.db import ResumeProfileRow
from src.core.schemas.domain import JobState
from src.core.schemas.fixtures import CandidateFacts, MasterResume
from src.intelligence.embedding_backfill import backfill_active_embeddings
from src.intelligence.prefilter import DeterministicHashEmbedder, ResumeProfileRouter
from src.interfaces.telegram_bot import TelegramLeadSummary, format_digest_summary
from src.worker import build_screening_answers


def _make_resume(*, email: str, headline: str, skills: list[str]) -> MasterResume:
    return MasterResume.model_validate(
        {
            "schema_version": "1.0.0",
            "profile": {
                "full_name": "Ada Lovelace",
                "headline": headline,
                "location": "Lagos, Nigeria",
                "timezone": "Africa/Lagos",
                "utc_offset_hours": 1,
                "email": email,
                "phone": "+2348000000999",
                "github_url": "https://github.com/ada",
                "linkedin_url": "https://linkedin.com/in/ada",
                "summary": headline,
            },
            "roles": [
                {
                    "role_id": "r1",
                    "company": "Acme",
                    "title": headline,
                    "location": "Remote",
                    "start_date": "2023-01",
                    "end_date": None,
                    "is_recent": True,
                    "bullets": [
                        {
                            "bullet_id": "b1",
                            "text": f"Built {skills[0]} systems.",
                            "metrics": [],
                            "skills": skills,
                        },
                        {
                            "bullet_id": "b2",
                            "text": "Maintained 99.9% uptime.",
                            "metrics": [],
                            "skills": skills,
                        },
                    ],
                }
            ],
            "skills": skills,
            "education": [
                {
                    "institution": "UNILAG",
                    "degree": "B.Sc.",
                    "graduation_year": 2020,
                    "location": "Lagos",
                }
            ],
        }
    )


class _ScalarResult:
    def __init__(self, rows: list[Any], *, rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def scalars(self) -> _ScalarResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeRoutingSession:
    def __init__(self, profiles: list[ResumeProfileRow]) -> None:
        self._profiles = profiles

    async def execute(self, stmt: Any) -> _ScalarResult:
        sql = str(stmt)
        if sql.lstrip().startswith("UPDATE resume_profiles"):
            params = stmt.compile().params
            target_id = params.get("profile_id_1")
            target_version = params.get("version_1")
            updated = 0
            for p in self._profiles:
                if (target_id is None or p.profile_id == target_id) and (
                    target_version is None or p.version == target_version
                ):
                    if "embedding_1536" in params and p.embedding_1536 is None:
                        p.embedding_1536 = params["embedding_1536"]
                        updated += 1
                    elif "embedding_768" in params and p.embedding_768 is None:
                        p.embedding_768 = params["embedding_768"]
                        updated += 1
            return _ScalarResult([], rowcount=updated)
        if "FROM resume_profiles" in sql:
            if "embedding_1536 IS NULL" in sql or "embedding_768 IS NULL" in sql:
                return _ScalarResult(
                    [
                        p
                        for p in self._profiles
                        if p.archived_at is None and p.embedding_1536 is None
                    ]
                )
            return _ScalarResult(
                [
                    p
                    for p in self._profiles
                    if p.is_active and p.is_confirmed and p.archived_at is None
                ]
            )
        return _ScalarResult([])


@pytest.mark.asyncio
async def test_hybrid_profile_router_selects_best_matching_profile() -> None:
    embedder = DeterministicHashEmbedder(dim=128)
    swe_resume = _make_resume(
        email="swe@example.com",
        headline="Backend Web Engineer",
        skills=["TypeScript", "Next.js", "PostgreSQL", "FastAPI"],
    )
    ai_resume = _make_resume(
        email="ai@example.com",
        headline="AI/ML Engineer",
        skills=["PyTorch", "RAG", "LLM", "Vector Search"],
    )
    [swe_vec, ai_vec, ai_jd_vec, swe_jd_vec] = await embedder.embed(
        [
            "SWE. Backend Web Engineer. Keywords: typescript, next.js, fastapi",
            "AI/ML. AI/ML Engineer. Keywords: pytorch, rag, llm",
            "Senior AI/ML Engineer\nLooking for PyTorch, RAG, and LLM production experience.",
            "Senior Backend Web Engineer\nLooking for TypeScript, Next.js, and FastAPI experience.",
        ]
    )

    now = datetime.now(UTC)
    swe_row = ResumeProfileRow(
        profile_id=uuid4(),
        name="Software Engineer",
        version=1,
        keywords=["typescript", "next.js", "fastapi", "postgresql"],
        resume_json=swe_resume.model_dump(mode="json"),
        is_active=True,
        is_confirmed=True,
        archived_at=None,
        embedding_1536=swe_vec,
        created_at=now,
        updated_at=now,
    )
    ai_row = ResumeProfileRow(
        profile_id=uuid4(),
        name="AI/ML Engineer",
        version=1,
        keywords=["pytorch", "rag", "llm", "vector search"],
        resume_json=ai_resume.model_dump(mode="json"),
        is_active=True,
        is_confirmed=True,
        archived_at=None,
        embedding_1536=ai_vec,
        created_at=now,
        updated_at=now,
    )

    session = _FakeRoutingSession([swe_row, ai_row])
    router = ResumeProfileRouter(settings=Settings(ENVIRONMENT="test", LLM_ROUTE_MODE="cloud"))

    ai_match = await router.select_best_profile(
        session,  # type: ignore[arg-type]
        role_title="Senior AI/ML Engineer",
        description="Looking for PyTorch, RAG, and LLM production experience.",
        job_embedding=ai_jd_vec,
    )
    assert ai_match is not None
    assert ai_match.profile_id == ai_row.profile_id
    assert "pytorch" in ai_match.matched_keywords

    swe_match = await router.select_best_profile(
        session,  # type: ignore[arg-type]
        role_title="Senior Backend Web Engineer",
        description="Looking for TypeScript, Next.js, and FastAPI experience.",
        job_embedding=swe_jd_vec,
    )
    assert swe_match is not None
    assert swe_match.profile_id == swe_row.profile_id
    assert "typescript" in swe_match.matched_keywords


@pytest.mark.asyncio
async def test_profile_router_returns_none_when_no_confirmed_profiles_exist() -> None:
    now = datetime.now(UTC)
    unconfirmed = ResumeProfileRow(
        profile_id=uuid4(),
        name="Draft",
        version=1,
        keywords=["python"],
        resume_json=_make_resume(email="a@b.com", headline="Dev", skills=["Python"]).model_dump(
            mode="json"
        ),
        is_active=True,
        is_confirmed=False,
        archived_at=None,
        created_at=now,
        updated_at=now,
    )
    router = ResumeProfileRouter(settings=Settings(ENVIRONMENT="test"))
    res = await router.select_best_profile(
        _FakeRoutingSession([unconfirmed]),  # type: ignore[arg-type]
        role_title="Python Dev",
        description="Python",
        job_embedding=[0.1, 0.2],
    )
    assert res is None


@pytest.mark.asyncio
async def test_backfill_active_embeddings_includes_resume_profiles() -> None:
    now = datetime.now(UTC)
    row = ResumeProfileRow(
        profile_id=uuid4(),
        name="AI/ML",
        version=1,
        keywords=["pytorch"],
        resume_json=_make_resume(email="ai@b.com", headline="AI", skills=["PyTorch"]).model_dump(
            mode="json"
        ),
        is_active=True,
        is_confirmed=True,
        archived_at=None,
        embedding_1536=None,
        created_at=now,
        updated_at=now,
    )
    session = _FakeRoutingSession([row])
    stats = await backfill_active_embeddings(
        session,  # type: ignore[arg-type]
        embedder=DeterministicHashEmbedder(dim=16),
        settings=Settings(ENVIRONMENT="test", LLM_ROUTE_MODE="cloud"),
    )
    assert stats["profiles_backfilled"] == 1
    assert row.embedding_1536 is not None
    assert len(row.embedding_1536) == 16


def test_build_screening_answers_and_telegram_summary_profile_metadata() -> None:
    facts = CandidateFacts.model_validate_json(
        Path("seed/candidate_facts.json").read_text(encoding="utf-8")
    )
    answers, _ = build_screening_answers(
        facts, email="ai-profile@example.com", phone="+2348000000002"
    )
    assert answers["email"] == "ai-profile@example.com"
    assert answers["phone"] == "+2348000000002"

    profile_id = uuid4()
    msg = format_digest_summary(
        [
            TelegramLeadSummary(
                job_id=uuid4(),
                role_title="ML Engineer",
                company_name="Acme",
                state=JobState.AWAITING_APPROVAL,
                matched_profile_id=profile_id,
                matched_profile_name="AI/ML Engineer",
                matched_keywords=("pytorch", "rag"),
            )
        ],
        "http://100.64.0.1:3000",
    )
    assert f"Profile ID: {profile_id}" in msg
    assert "AI/ML Engineer" not in msg
    assert "KW: pytorch, rag" in msg
    assert "ai-profile@example.com" not in msg
