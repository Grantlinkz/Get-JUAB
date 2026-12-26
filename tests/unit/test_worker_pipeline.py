"""Unit tests for `src.worker` discovery ingestion and pipeline orchestration."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.core.db import JobRow
from src.core.schemas.domain import GeoEvaluation, JobSpec, JobState
from src.ingestion.freshness import FreshnessResult
from src.intelligence.dedup import DedupResult
from src.intelligence.geo_gate import GeoGateResult
from src.intelligence.prefilter import PrefilterResult
from src.intelligence.tailor import TailoringResult
from src.worker import (
    PipelineRunner,
    infer_submission_channel,
    ingest_job_specs,
    load_feeds_config,
)


def test_load_feeds_config() -> None:
    cfg = load_feeds_config(Path("seed/feeds.json"))
    assert cfg.schema_version == "1.1.0"
    assert cfg.max_jobs_per_run >= 1
    assert len(cfg.tier_a.greenhouse) >= 1


def test_infer_submission_channel() -> None:
    assert (
        infer_submission_channel("https://boards.greenhouse.io/acme/jobs/123") == "playwright_ats"
    )
    assert infer_submission_channel("https://jobs.lever.co/acme/123") == "playwright_ats"
    assert infer_submission_channel("https://jobs.ashbyhq.com/acme/123") == "playwright_ats"
    assert (
        infer_submission_channel("https://example.com/careers/1", "jobs@example.com")
        == "resend_email"
    )
    assert infer_submission_channel("https://example.com/careers/1", None) is None


@pytest.mark.asyncio
async def test_ingest_job_specs_dedups_and_notifies() -> None:
    session = AsyncMock()
    session.add = MagicMock()

    dedup = MagicMock()
    dedup.evaluate = AsyncMock(
        side_effect=[
            DedupResult(outcome="unique", dedup_flag="none"),
            DedupResult(outcome="discovery_duplicate", reason="same_url"),
        ]
    )

    specs = [
        JobSpec(
            job_id=uuid4(),
            source_tier="tier_a",
            connector="greenhouse",
            canonical_url="https://boards.greenhouse.io/acme/jobs/1",
            ats_req_id="1",
            company_name="Acme",
            employer_entity="acme",
            role_title="Backend Engineer",
            raw_description_sanitized="Python FastAPI PostgreSQL remote role",
            state=JobState.DISCOVERED,
            discovered_at=datetime.now(UTC),
            trace_id="t-1",
        ),
        JobSpec(
            job_id=uuid4(),
            source_tier="tier_a",
            connector="greenhouse",
            canonical_url="https://boards.greenhouse.io/acme/jobs/1",
            ats_req_id="1",
            company_name="Acme",
            employer_entity="acme",
            role_title="Backend Engineer",
            raw_description_sanitized="Python FastAPI PostgreSQL remote role",
            state=JobState.DISCOVERED,
            discovered_at=datetime.now(UTC),
            trace_id="t-2",
        ),
    ]

    with (
        patch(
            "src.worker.check_url_freshness",
            new=AsyncMock(
                return_value=FreshnessResult(
                    status="LIVE_VERIFIED",
                    final_url="https://boards.greenhouse.io/acme/jobs/1",
                    http_status=200,
                )
            ),
        ),
        patch("src.worker.notify_job_event", new=AsyncMock()) as mock_notify,
    ):
        inserted = await ingest_job_specs(
            session,
            specs,
            deduplicator=dedup,
            check_freshness=True,
        )

    assert inserted == 1
    assert session.add.call_count == 1
    mock_notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_pipeline_runner_advances_to_awaiting_approval(tmp_path: Path) -> None:
    job_id = uuid4()
    row = JobRow(
        job_id=job_id,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url="https://boards.greenhouse.io/acme/jobs/42",
        ats_req_id="42",
        content_hash="a" * 64,
        company_name="Acme",
        employer_entity="acme",
        role_title="Senior Backend Engineer",
        normalized_role_title="senior backend engineer",
        raw_description_sanitized="Python FastAPI PostgreSQL distributed systems EMEA remote",
        state=JobState.DISCOVERED.value,
        channel="playwright_ats",
        trace_id="trace-42",
        discovered_at=datetime.now(UTC),
    )

    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=row))
    )

    class _SessionCtx:
        async def __aenter__(self) -> AsyncMock:
            return session

        async def __aexit__(self, *args: object) -> None:
            return None

    session.begin = MagicMock(return_value=_SessionCtx())
    sf = MagicMock(return_value=_SessionCtx())

    prefilter = MagicMock()
    prefilter.score_job = AsyncMock(
        return_value=PrefilterResult(
            job_id=job_id,
            matched_archetype="backend_distributed_systems",
            similarity=0.82,
            passed_floor=True,
            hitl_preapproval_eligible=True,
            archetype_scores={"backend_distributed_systems": 0.82},
        )
    )

    geo_eval = GeoEvaluation(
        eligible=True,
        authorization_verdict="ELIGIBLE",
        timezone_overlap_hours=8.0,
        evidence_span="EMEA remote",
        confidence_method="isotonic",
        calibrated_score=0.95,
    )
    geo_gate = MagicMock()
    geo_gate.evaluate_job = AsyncMock(
        return_value=GeoGateResult(
            job_id=job_id,
            evaluation=geo_eval,
            target_state=JobState.GEO_APPROVED,
            raw_confidence=0.95,
            cost_usd=0.001,
        )
    )

    tailor = MagicMock()
    tailor.process_job = AsyncMock(
        return_value=TailoringResult(
            job_id=job_id,
            final_state=JobState.TAILORED,
            diffs=(),
            audits=(),
            fallback_count=0,
            total_cost_usd=0.002,
        )
    )

    synthesizer = MagicMock()
    synthesizer.synthesize = AsyncMock(
        return_value=SimpleNamespace(
            page_count=1,
        )
    )

    telegram = MagicMock()
    telegram.send_digest = AsyncMock(return_value=True)

    runner = PipelineRunner(
        session_factory=sf,
        artifacts_dir=tmp_path,
        prefilter=prefilter,
        geo_gate=geo_gate,
        tailor=tailor,
        synthesizer=synthesizer,
        telegram_bot=telegram,
    )

    with patch("src.worker.transition_job_state", new=AsyncMock()) as mock_transition:
        await runner.process_job(row)

    states = [call.args[2] for call in mock_transition.await_args_list]
    assert states == [
        JobState.DEDUPED,
        JobState.LIVE_VERIFIED,
        JobState.VERIFIED,
        JobState.AWAITING_APPROVAL,
    ]
    assert row.pdf_page_count == 1
    telegram.send_digest.assert_awaited_once()
