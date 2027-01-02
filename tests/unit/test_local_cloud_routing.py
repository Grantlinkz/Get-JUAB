"""Unit tests for env-controlled local/cloud LLM routing, dual-column embeddings, and drain."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from src.core.budget import BudgetGovernor
from src.core.config import Settings
from src.core.db import AppliedLedgerRow, JobRow
from src.core.llm_router import LiteLLMRouter
from src.core.schemas.domain import JobSpec, JobState
from src.core.schemas.fixtures import MasterResume
from src.intelligence.embedding_backfill import active_embedding_attr, backfill_active_embeddings
from src.intelligence.gatekeeper import BulletCandidate, DualGatekeeper
from src.intelligence.geo_gate import GeoGate
from src.intelligence.prefilter import LiteLLMEmbedder
from src.intelligence.tailor import ResumeTailor
from src.queue.worker import LeaseWorker
from src.worker import PipelineRunner


def _make_job_row(*, state: JobState = JobState.DISCOVERED) -> JobRow:
    jid = uuid4()
    now = datetime.now(UTC)
    return JobRow(
        job_id=jid,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url=f"https://boards.greenhouse.io/acme/jobs/{jid}",
        ats_req_id="REQ-1",
        content_hash="abc123",
        company_name="Acme Corp",
        employer_entity="acme",
        role_title="Senior Backend Engineer",
        normalized_role_title="senior backend engineer",
        raw_description_sanitized="Build Python distributed systems.",
        dedup_flag="none",
        state=state.value,
        retry_count=0,
        state_entered_at=now,
        channel="playwright_ats",
        trace_id=f"trace-{jid}",
        discovered_at=now,
        updated_at=now,
    )


def _make_master_resume() -> MasterResume:
    return MasterResume.model_validate_json(
        Path("seed/master_resume.json").read_text(encoding="utf-8")
    )


@pytest.mark.asyncio
async def test_embed_cloud_and_litellm_embedder_route_local_and_cloud() -> None:
    """`LiteLLMEmbedder` routes `local` to `OLLAMA_EMBEDDING_MODEL` ($0) and `cloud` to `EMBEDDING_MODEL`."""
    local_cfg = Settings(LLM_ROUTE_MODE="local", OPENAI_API_KEY="", _env_file=None)
    local_budget = MagicMock()
    local_budget.record_spend = AsyncMock()
    local_router = LiteLLMRouter(settings=local_cfg, budget_governor=local_budget)
    local_embedder = LiteLLMEmbedder(llm_router=local_router, settings=local_cfg)

    captured: list[dict[str, object]] = []

    async def fake_aembedding(**kwargs: object) -> object:
        captured.append(dict(kwargs))
        return SimpleNamespace(data=[{"embedding": [0.1, 0.2, 0.3]}])

    session = AsyncMock()
    with patch("src.core.llm_router.litellm.aembedding", side_effect=fake_aembedding):
        vecs = await local_embedder.embed(["backend python"], session=session)

    assert vecs == [[0.1, 0.2, 0.3]]
    assert captured[0]["model"] == local_cfg.OLLAMA_EMBEDDING_MODEL
    assert captured[0]["api_base"] == local_cfg.OLLAMA_TAILSCALE_URL
    local_budget.record_spend.assert_awaited_once()
    assert local_budget.record_spend.call_args.kwargs["cost_usd"] == 0.0
    assert local_budget.record_spend.call_args.kwargs["service"] == "llm_local"

    cloud_cfg = Settings(LLM_ROUTE_MODE="cloud", OPENAI_API_KEY="sk-test", _env_file=None)
    cloud_budget = MagicMock()
    cloud_budget.reserve_cloud_call = AsyncMock(return_value="sp-1")
    cloud_budget.settle_reservation = AsyncMock()
    cloud_router = LiteLLMRouter(settings=cloud_cfg, budget_governor=cloud_budget)
    cloud_embedder = LiteLLMEmbedder(llm_router=cloud_router, settings=cloud_cfg)

    captured.clear()
    with (
        patch("src.core.llm_router.litellm.aembedding", side_effect=fake_aembedding),
        patch("src.core.llm_router._lookup_model_token_rates", return_value=(1e-6, 0.0)),
        patch("src.core.llm_router._compute_settled_cost_usd", return_value=0.0001),
    ):
        await cloud_embedder.embed(["backend python"], session=session)

    assert captured[0]["model"] == cloud_cfg.EMBEDDING_MODEL
    assert "api_base" not in captured[0]


@pytest.mark.asyncio
async def test_tailor_and_gatekeeper_routing_modes_and_local_deferral() -> None:
    """`ResumeTailor` uses `OLLAMA_TAILOR_TIMEOUT_SECONDS` in local mode and defers without retry burn."""
    local_cfg = Settings(
        LLM_ROUTE_MODE="local",
        OLLAMA_TAILOR_TIMEOUT_SECONDS=20.0,
        OLLAMA_NLI_MODEL="ollama/llama3.1:8b",
        OPENAI_API_KEY="",
        _env_file=None,
    )
    router = MagicMock(spec=LiteLLMRouter)
    router.call_local_first = AsyncMock(side_effect=httpx.ConnectError("ollama offline"))
    budget = MagicMock(spec=BudgetGovernor)
    budget.check_tailoring_app_cap = AsyncMock()
    budget.get_job_tailoring_spend = AsyncMock(return_value=0.0)

    tailor = ResumeTailor(
        llm_router=router,
        budget_governor=budget,
        settings=local_cfg,
    )
    row = _make_job_row(state=JobState.GEO_APPROVED)
    spec = JobSpec(
        job_id=row.job_id,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url=row.canonical_url,  # type: ignore[arg-type]
        ats_req_id=row.ats_req_id,
        company_name=row.company_name,
        employer_entity=row.employer_entity,
        role_title=row.role_title,
        raw_description_sanitized=row.raw_description_sanitized,
        state=JobState.GEO_APPROVED,
        discovered_at=row.discovered_at,
        trace_id=row.trace_id,
    )
    session = MagicMock()
    with patch(
        "src.intelligence.tailor.transition_job_state", new_callable=AsyncMock
    ) as mock_trans:
        res = await tailor.process_job(
            session,
            job_row=row,
            job_spec=spec,
            master_resume=_make_master_resume(),
        )

    assert res.final_state == JobState.RETRY
    assert row.retry_count == 0
    assert router.call_local_first.call_args.kwargs["timeout_seconds"] == 20.0
    mock_trans.assert_awaited_once()
    assert mock_trans.call_args.args[2] == JobState.RETRY

    # DualGatekeeper routes to OLLAMA_NLI_MODEL in local mode
    nli_router = MagicMock(spec=LiteLLMRouter)
    nli_router.call_local_first = AsyncMock(
        return_value=SimpleNamespace(
            content='{"audits": [{"source_bullet_id": "b1", "verdict": "ENTAILED", "reason": "ok"}]}'
        )
    )
    gk = DualGatekeeper(llm_router=nli_router, settings=local_cfg)
    audits = await gk.evaluate(
        session,
        [BulletCandidate(bullet_id="b1", source_text="Built Python.", claim_text="Built Python.")],
    )
    assert audits[0].verdict == "ENTAILED"
    assert nli_router.call_local_first.call_args.kwargs["local_model"] == "ollama/llama3.1:8b"


@pytest.mark.asyncio
async def test_geo_gate_local_mode_defers_without_retry_burn() -> None:
    """`GeoGate` routes via `call_local_first` and defers Ollama outages without `retry_count` burn."""
    cfg = Settings(LLM_ROUTE_MODE="local", OLLAMA_TAILOR_TIMEOUT_SECONDS=20.0, _env_file=None)
    router = MagicMock(spec=LiteLLMRouter)
    router.call_local_first = AsyncMock(side_effect=TimeoutError("ollama timeout"))
    gate = GeoGate(llm_router=router, settings=cfg)

    jid = uuid4()
    row = _make_job_row(state=JobState.LIVE_VERIFIED)
    row.job_id = jid
    exec_res = MagicMock()
    exec_res.scalar_one_or_none.return_value = row
    session = AsyncMock()
    session.execute = AsyncMock(return_value=exec_res)

    with patch(
        "src.intelligence.geo_gate.transition_job_state", new_callable=AsyncMock
    ) as mock_trans:
        res = await gate.evaluate_job(
            session,
            job_id=jid,
            raw_description="Remote Python role",
            persist=True,
        )

    assert res.target_state == JobState.RETRY
    assert row.retry_count == 0
    mock_trans.assert_awaited_once()
    assert mock_trans.call_args.kwargs["target_state"] == JobState.RETRY


@pytest.mark.asyncio
async def test_pipeline_runner_local_embedder_and_retry_reentry() -> None:
    """`PipelineRunner` uses `LiteLLMEmbedder` in local mode without `OPENAI_API_KEY` and resumes `RETRY`."""
    cfg = Settings(LLM_ROUTE_MODE="local", OPENAI_API_KEY="", _env_file=None)

    class _DummySF:
        def __call__(self) -> object:
            raise RuntimeError("unused")

    runner = PipelineRunner(session_factory=_DummySF(), settings=cfg)  # type: ignore[arg-type]
    assert isinstance(runner._embedder, LiteLLMEmbedder)

    # RETRY job with geo_evaluation already recorded resumes at GEO_APPROVED (skips prefilter & geo_eval)
    row = _make_job_row(state=JobState.RETRY)
    row.archetype = "backend"
    row.geo_evaluation = {
        "eligible": True,
        "authorization_verdict": "ELIGIBLE",
        "timezone_overlap_hours": 5.0,
        "evidence_span": "EMEA",
        "confidence_method": "raw",
        "calibrated_score": 0.9,
    }

    session = AsyncMock()
    exec_res = MagicMock()
    exec_res.scalar_one_or_none.return_value = row
    session.execute = AsyncMock(return_value=exec_res)
    ctx = AsyncMock()
    ctx.__aenter__.return_value = session
    ctx.__aexit__.return_value = None
    begin_ctx = AsyncMock()
    begin_ctx.__aenter__.return_value = None
    begin_ctx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=begin_ctx)
    sf = MagicMock(return_value=ctx)

    mock_prefilter = MagicMock()
    mock_prefilter.score_job = AsyncMock()
    mock_geo = MagicMock()
    mock_geo.evaluate_job = AsyncMock()
    mock_tailor = MagicMock()
    mock_tailor.process_job = AsyncMock(
        return_value=SimpleNamespace(final_state=JobState.RETRY, diffs=())
    )

    runner2 = PipelineRunner(
        session_factory=sf,
        settings=cfg,
        prefilter=mock_prefilter,
        geo_gate=mock_geo,
        tailor=mock_tailor,
    )
    await runner2.process_job(row)
    mock_prefilter.score_job.assert_not_awaited()
    mock_geo.evaluate_job.assert_not_awaited()
    mock_tailor.process_job.assert_awaited_once()


@pytest.mark.asyncio
async def test_lease_worker_drain_releases_lease_on_cancel() -> None:
    """`LeaseWorker.drain` cancels stalled tasks and clears `lease_owner`/`lease_expires_at` cleanly."""
    row = _make_job_row(state=JobState.GEO_APPROVED)
    row.lease_owner = "w-1"
    row.lease_expires_at = datetime.now(UTC) + timedelta(seconds=180)

    release_exec = MagicMock()
    release_exec.scalar_one_or_none.return_value = row
    release_session = AsyncMock()
    release_session.execute = AsyncMock(return_value=release_exec)
    rel_begin = AsyncMock()
    rel_begin.__aenter__.return_value = None
    rel_begin.__aexit__.return_value = None
    release_session.begin = MagicMock(return_value=rel_begin)

    claim_session = AsyncMock()
    claim_begin = AsyncMock()
    claim_begin.__aenter__.return_value = None
    claim_begin.__aexit__.return_value = None
    claim_session.begin = MagicMock(return_value=claim_begin)

    sessions = [claim_session, release_session]

    def sf() -> AsyncMock:
        s = sessions.pop(0)
        ctx = AsyncMock()
        ctx.__aenter__.return_value = s
        ctx.__aexit__.return_value = None
        return ctx

    started = asyncio.Event()

    async def slow_handler(_job: JobRow) -> None:
        started.set()
        await asyncio.sleep(10.0)

    worker = LeaseWorker(
        session_factory=sf,  # type: ignore[arg-type]
        database_url="postgresql+asyncpg://u:p@localhost:5432/db",
        worker_id="w-1",
        claim_states=[JobState.GEO_APPROVED],
        handler=slow_handler,
        lease_seconds=180,
    )

    with patch("src.queue.worker.claim_jobs", new_callable=AsyncMock, return_value=[row]):
        run_task = asyncio.create_task(worker.run_once())
        await started.wait()
        await worker.drain(timeout_seconds=0.05)
        await run_task

    assert row.lease_owner is None
    assert row.lease_expires_at is None
    assert row.retry_count == 0


@pytest.mark.asyncio
async def test_active_embedding_attr_and_backfill() -> None:
    """`active_embedding_attr` and `backfill_active_embeddings` populate only the active column."""
    local_cfg = Settings(LLM_ROUTE_MODE="local", _env_file=None)
    cloud_cfg = Settings(LLM_ROUTE_MODE="cloud", _env_file=None)
    assert active_embedding_attr(local_cfg) == "description_embedding_768"
    assert active_embedding_attr(cloud_cfg) == "description_embedding"

    job = _make_job_row(state=JobState.SUBMITTED)
    ledger = AppliedLedgerRow(
        ledger_id=uuid4(),
        job_id=job.job_id,
        ats_req_id="REQ-1",
        employer_entity="acme",
        canonical_url=job.canonical_url,
        role_title=job.role_title,
        channel="playwright_ats",
        applied_at=datetime.now(UTC),
        expires_at=None,
    )

    jobs_res = MagicMock()
    jobs_res.scalars.return_value.all.return_value = [job]
    ledger_res = MagicMock()
    ledger_res.all.return_value = [(ledger, job)]
    profiles_res = MagicMock()
    profiles_res.scalars.return_value.all.return_value = []

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[jobs_res, ledger_res, profiles_res])

    embedder = MagicMock()
    embedder.embed = AsyncMock(return_value=[[0.25] * 768])

    counts = await backfill_active_embeddings(session, embedder=embedder, settings=local_cfg)
    assert counts == {"jobs_backfilled": 1, "ledger_backfilled": 1, "profiles_backfilled": 0}
    assert job.description_embedding_768 is not None and len(job.description_embedding_768) == 768
    assert job.description_embedding is None
    assert ledger.description_embedding_768 == job.description_embedding_768
    assert ledger.description_embedding is None
