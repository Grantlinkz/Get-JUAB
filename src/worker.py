"""Background discovery and PostgreSQL lease-worker pipeline for `juab-core`."""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings, get_settings
from src.core.db import (
    LEGACY_TENANT_UUID,
    JobRow,
    ResumeProfileRow,
    TelegramPendingLeadRow,
    create_db_engine,
    create_session_factory,
)
from src.core.llm_router import LiteLLMRouter, is_local_transport_error
from src.core.logging import configure_logging, get_logger
from src.core.schemas.domain import JobSpec, JobState, StrictModel
from src.core.schemas.fixtures import CandidateFacts, MasterResume
from src.execution.ats_rpc_client import AtsPlatform, AtsPlatformCircuitBreaker, AtsRpcClient
from src.execution.generic_form_mapper import GenericFormMapper
from src.execution.screening_guard import format_desired_salary
from src.ingestion.ats_feeds import AtsFeedPoller
from src.ingestion.freshness import check_url_freshness
from src.ingestion.polite_crawlers import PlaywrightRenderClient, PoliteBoardCrawler
from src.ingestion.telegram_ingestion import (
    TelegramBotIngestor,
    is_synthetic_telegram_permalink,
)
from src.ingestion.tier_b_search import TierBSearchClient
from src.intelligence.channel_resolver import ChannelResolver
from src.intelligence.dedup import DedupCandidate, ThreeLayerDeduplicator, compute_content_hash
from src.intelligence.embedding_backfill import active_embedding_attr, backfill_active_embeddings
from src.intelligence.geo_gate import GeoGate
from src.intelligence.prefilter import (
    DeterministicHashEmbedder,
    Embedder,
    LiteLLMEmbedder,
    MultiArchetypePrefilter,
    ResumeProfileRouter,
)
from src.intelligence.sanitizer import sanitize_text
from src.intelligence.tailor import ResumeTailor
from src.interfaces.telegram_bot import TelegramLeadSummary, TelegramSummaryBot
from src.queue.employer import (
    canonicalize_url,
    extract_employer_entity,
    infer_ats_platform,
    normalize_role_title,
)
from src.queue.reaper import reap_expired_leases
from src.queue.state_machine import retry_or_fail_job, transition_job_state
from src.queue.worker import LeaseWorker, notify_job_event
from src.synthesis.renderer import ResumeSynthesizer

logger = get_logger(__name__)

_DEFAULT_FEEDS_PATH = Path("seed/feeds.json")
_DEFAULT_MASTER_RESUME_PATH = Path("seed/master_resume.json")
_DEFAULT_CANDIDATE_FACTS_PATH = Path("seed/candidate_facts.json")
_DEFAULT_ARTIFACTS_DIR = Path("artifacts")


class AtsBoardTarget(StrictModel):
    """Configured Tier A ATS board target."""

    board_token: str = Field(min_length=1)
    company_name: str | None = None


class TierAFeedsConfig(StrictModel):
    """Tier A ATS feed targets."""

    greenhouse: list[AtsBoardTarget] = Field(default_factory=list)
    lever: list[AtsBoardTarget] = Field(default_factory=list)
    ashby: list[AtsBoardTarget] = Field(default_factory=list)
    boards: list[str] = Field(default_factory=list)


class TierBFeedsConfig(StrictModel):
    """Tier B search dork queries."""

    serper_dorks: list[str] = Field(default_factory=list)


class FeedsConfig(StrictModel):
    """Top-level configuration for `seed/feeds.json`."""

    schema_version: str = Field(min_length=1)
    discovery_interval_seconds: int = Field(default=1800, ge=60, le=86400)
    max_jobs_per_run: int = Field(default=15, ge=1, le=200)
    tier_a: TierAFeedsConfig = Field(default_factory=TierAFeedsConfig)
    tier_b: TierBFeedsConfig = Field(default_factory=TierBFeedsConfig)


def load_feeds_config(path: Path | None = None) -> FeedsConfig:
    """Load and validate `seed/feeds.json`."""
    target = path or _DEFAULT_FEEDS_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    return FeedsConfig.model_validate(raw)


def load_master_resume(path: Path | None = None) -> MasterResume:
    """Load and validate `seed/master_resume.json`."""
    target = path or _DEFAULT_MASTER_RESUME_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    return MasterResume.model_validate(raw)


def load_candidate_facts(path: Path | None = None) -> CandidateFacts | None:
    """Load and validate `seed/candidate_facts.json` if present."""
    target = path or _DEFAULT_CANDIDATE_FACTS_PATH
    if not target.is_file():
        return None
    raw = json.loads(target.read_text(encoding="utf-8"))
    return CandidateFacts.model_validate(raw)


def build_screening_answers(
    facts: CandidateFacts | None,
    *,
    email: str | None = None,
    phone: str | None = None,
    include_sensitive: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """Build deterministic Playwright screening answers and approved sensitive field names."""
    answers: dict[str, str] = {}
    approved_sensitive: list[str] = []
    if email and email.strip():
        answers["email"] = email.strip()
    if phone and phone.strip():
        answers["phone"] = phone.strip()
    if facts is None:
        return answers, approved_sensitive

    low = facts.low_stakes_autofill
    answers["full_name"] = low.full_name
    parts = low.full_name.strip().split(None, 1)
    if parts:
        answers["first_name"] = parts[0]
        if len(parts) > 1:
            answers["last_name"] = parts[1]
    answers["location"] = low.location
    answers["timezone"] = low.timezone
    answers["github"] = low.github_url
    answers["github_url"] = low.github_url
    answers["linkedin"] = low.linkedin_url
    answers["linkedin_url"] = low.linkedin_url
    for k, v in facts.custom_screening_answers.items():
        answers[str(k)] = str(v)

    if include_sensitive:
        sens = facts.human_gated_sensitive_fields
        answers["desired_salary"] = format_desired_salary(sens.desired_salary_range)
        answers["visa_sponsorship_required"] = "yes" if sens.visa_sponsorship_required else "no"
        answers["notice_period_days"] = str(sens.notice_period.days)
        answers["willingness_to_relocate"] = (
            "yes" if sens.willingness_to_relocate.open_to_relocation_with_sponsorship else "no"
        )
        approved_sensitive = [
            "desired_salary",
            "visa_sponsorship_required",
            "notice_period_days",
            "willingness_to_relocate",
        ]
    return answers, approved_sensitive


def infer_submission_channel(
    canonical_url: str,
    recipient_email: str | None = None,
) -> Literal["playwright_ats", "resend_email"] | None:
    """Infer execution channel from canonical ATS URL or direct recipient email."""
    if infer_ats_platform(canonical_url) is not None:
        return "playwright_ats"
    if recipient_email and recipient_email.strip():
        return "resend_email"
    return None


async def ingest_single_job_spec(
    session: AsyncSession,
    spec: JobSpec,
    *,
    user_id: UUID | None = None,
    deduplicator: ThreeLayerDeduplicator | None = None,
    embedder: Embedder | None = None,
    settings: Settings | None = None,
    check_freshness: bool = True,
    render_client: PlaywrightRenderClient | None = None,
) -> Literal["inserted", "rejected", "transient_failure"]:
    """Deduplicate, verify freshness, and persist a single `DISCOVERED` job into PostgreSQL."""
    cfg = settings or get_settings()
    dedup = deduplicator or ThreeLayerDeduplicator(settings=cfg)
    emb_attr = active_embedding_attr(cfg)

    clean_desc = sanitize_text(spec.raw_description_sanitized)
    if not clean_desc:
        return "rejected"

    canonical = canonicalize_url(str(spec.canonical_url))
    employer = extract_employer_entity(spec.company_name, canonical)
    if is_synthetic_telegram_permalink(canonical) and employer.startswith("unknown"):
        employer = spec.employer_entity
    norm_role = normalize_role_title(spec.role_title)
    content_hash = compute_content_hash(clean_desc)
    job_id = spec.job_id or uuid4()

    desc_vec: list[float] | None = None
    if embedder is not None:
        [desc_vec] = await embedder.embed(
            [f"{spec.role_title}\n{clean_desc}".strip()],
            session=session,
            trace_id=spec.trace_id,
        )

    dedup_res = await dedup.evaluate(
        session,
        DedupCandidate(
            job_id=job_id,
            canonical_url=canonical,
            ats_req_id=spec.ats_req_id,
            content_hash=content_hash,
            employer_entity=employer,
            normalized_role_title=norm_role,
            description_embedding=desc_vec,
            recipient_email=spec.recipient_email,
        ),
    )
    if dedup_res.outcome != "unique":
        return "rejected"

    if check_freshness and not is_synthetic_telegram_permalink(canonical):
        freshness = await check_url_freshness(canonical, render_client=render_client)
        if freshness.status != "LIVE_VERIFIED":
            logger.info(
                "ingest_skipped_not_live",
                connector=spec.connector,
                status=freshness.status,
                trace_id=spec.trace_id,
                stage="ingestion_freshness",
            )
            if freshness.status in {"BOT_BLOCKED", "FAILED"}:
                return "transient_failure"
            return "rejected"
        resolved_canonical = canonicalize_url(freshness.final_url)
        if resolved_canonical and resolved_canonical != canonical:
            canonical = resolved_canonical
            employer = extract_employer_entity(spec.company_name, canonical)
            redirect_dedup = await dedup.evaluate(
                session,
                DedupCandidate(
                    job_id=job_id,
                    canonical_url=canonical,
                    ats_req_id=spec.ats_req_id,
                    content_hash=content_hash,
                    employer_entity=employer,
                    normalized_role_title=norm_role,
                    description_embedding=desc_vec,
                    recipient_email=spec.recipient_email,
                ),
            )
            if redirect_dedup.outcome != "unique":
                return "rejected"
            dedup_res = redirect_dedup

    channel = infer_submission_channel(canonical, spec.recipient_email)
    row = JobRow(
        job_id=job_id,
        user_id=user_id if user_id is not None else LEGACY_TENANT_UUID,
        source_tier=spec.source_tier,
        connector=spec.connector,
        canonical_url=canonical,
        ats_req_id=spec.ats_req_id,
        content_hash=content_hash,
        company_name=spec.company_name,
        employer_entity=employer,
        role_title=spec.role_title,
        normalized_role_title=norm_role,
        raw_description_sanitized=clean_desc,
        dedup_flag=dedup_res.dedup_flag,
        state=JobState.DISCOVERED.value,
        channel=channel,
        recipient_email=spec.recipient_email,
        trace_id=spec.trace_id or f"ingest-{uuid4().hex[:12]}",
        discovered_at=spec.discovered_at,
    )
    if desc_vec is not None:
        setattr(row, emb_attr, desc_vec)
    session.add(row)
    return "inserted"


async def enqueue_telegram_pending_leads(
    session: AsyncSession,
    specs: Sequence[JobSpec],
) -> int:
    """Persist parsed Telegram `JobSpec` leads in `telegram_pending_leads` for durable drain."""
    if not specs:
        return 0
    now = datetime.now(UTC)
    for spec in specs:
        session.add(
            TelegramPendingLeadRow(
                lead_id=uuid4(),
                job_id=spec.job_id or uuid4(),
                spec_json=spec.model_dump(mode="json"),
                attempts=0,
                next_retry_at=None,
                created_at=now,
            )
        )
    return len(specs)


async def drain_telegram_pending_leads(
    session: AsyncSession,
    *,
    deduplicator: ThreeLayerDeduplicator | None = None,
    embedder: Embedder | None = None,
    settings: Settings | None = None,
    check_freshness: bool = True,
    render_client: PlaywrightRenderClient | None = None,
    max_insert: int | None = None,
    max_attempts: int = 5,
) -> int:
    """Drain due `telegram_pending_leads` subject to `max_insert`, retaining retryable failures."""
    if max_insert is not None and max_insert <= 0:
        return 0
    now = datetime.now(UTC)
    due_rows = list(
        (
            await session.execute(
                select(TelegramPendingLeadRow)
                .where(
                    or_(
                        TelegramPendingLeadRow.next_retry_at.is_(None),
                        TelegramPendingLeadRow.next_retry_at <= now,
                    )
                )
                .order_by(TelegramPendingLeadRow.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    inserted = 0
    for pending in due_rows:
        if max_insert is not None and inserted >= max_insert:
            break
        spec = JobSpec.model_validate(pending.spec_json)
        outcome = await ingest_single_job_spec(
            session,
            spec,
            deduplicator=deduplicator,
            embedder=embedder,
            settings=settings,
            check_freshness=check_freshness,
            render_client=render_client,
        )
        if outcome == "inserted":
            inserted += 1
            await session.delete(pending)
        elif outcome == "rejected":
            await session.delete(pending)
        else:
            pending.attempts += 1
            if pending.attempts >= max_attempts:
                await session.delete(pending)
            else:
                backoff_s = 60 * (2 ** max(pending.attempts - 1, 0))
                pending.next_retry_at = now + timedelta(seconds=backoff_s)

    if inserted > 0:
        await notify_job_event(session, payload=f"discovered:{inserted}")
    return inserted


async def ingest_job_specs(
    session: AsyncSession,
    specs: Sequence[JobSpec],
    *,
    user_id: UUID | None = None,
    deduplicator: ThreeLayerDeduplicator | None = None,
    embedder: Embedder | None = None,
    settings: Settings | None = None,
    check_freshness: bool = True,
    render_client: PlaywrightRenderClient | None = None,
    max_insert: int | None = None,
) -> int:
    """Deduplicate, verify freshness, and persist new `DISCOVERED` jobs into PostgreSQL."""
    cfg = settings or get_settings()
    dedup = deduplicator or ThreeLayerDeduplicator(settings=cfg)
    inserted = 0

    for spec in specs:
        if max_insert is not None and inserted >= max_insert:
            break
        outcome = await ingest_single_job_spec(
            session,
            spec,
            user_id=user_id,
            deduplicator=dedup,
            embedder=embedder,
            settings=cfg,
            check_freshness=check_freshness,
            render_client=render_client,
        )
        if outcome == "inserted":
            inserted += 1

    if inserted > 0:
        await notify_job_event(session, payload=f"discovered:{inserted}")

    return inserted


async def run_discovery_once(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: UUID | None = None,
    settings: Settings | None = None,
    feeds_path: Path | None = None,
) -> int:
    """Poll configured Tier A ATS boards and Tier B Serper dorks and persist new leads."""
    cfg = settings or get_settings()
    feeds = load_feeds_config(feeds_path)
    poller = AtsFeedPoller()
    specs: list[JobSpec] = []
    trace_id = f"discover-{uuid4().hex[:12]}"

    for target in feeds.tier_a.greenhouse:
        fetched = await poller.fetch_greenhouse(
            target.board_token,
            company_name=target.company_name,
            trace_id=trace_id,
        )
        specs.extend(fetched)
        if len(specs) >= feeds.max_jobs_per_run * 3:
            break

    for target in feeds.tier_a.lever:
        fetched = await poller.fetch_lever(
            target.board_token,
            company_name=target.company_name,
            trace_id=trace_id,
        )
        specs.extend(fetched)

    for target in feeds.tier_a.ashby:
        fetched = await poller.fetch_ashby(
            target.board_token,
            company_name=target.company_name,
            trace_id=trace_id,
        )
        specs.extend(fetched)

    render_client = AtsRpcClient(settings=cfg) if cfg.PLAYWRIGHT_RPC_URL.strip() else None
    enabled_boards = {b.strip().lower() for b in cfg.ENABLED_NICHE_BOARDS}
    if feeds.tier_a.boards:
        board_crawler = PoliteBoardCrawler(render_client=render_client)
        for board_name in feeds.tier_a.boards:
            if len(specs) >= feeds.max_jobs_per_run * 3:
                break
            if board_name.strip().lower() not in enabled_boards:
                logger.info(
                    "tier_a_board_disabled_by_config",
                    board=board_name,
                    trace_id=trace_id,
                    stage="ingestion_discovery",
                )
                continue
            if board_name not in board_crawler.BOARD_URLS:
                logger.warning(
                    "unknown_tier_a_board_skipped",
                    board=board_name,
                    trace_id=trace_id,
                    stage="ingestion_discovery",
                )
                continue
            fetched = await board_crawler.crawl_board(board_name, trace_id=trace_id)
            specs.extend(fetched)

    if cfg.SERPER_API_KEY.strip() and feeds.tier_b.serper_dorks:
        tier_b = TierBSearchClient(settings=cfg)
        async with session_factory() as session, session.begin():
            for dork in feeds.tier_b.serper_dorks:
                dork_specs = await tier_b.search_dork(session, dork, trace_id=trace_id)
                specs.extend(dork_specs)

    if cfg.TELEGRAM_INGEST_ENABLED:
        tg_ingestor = TelegramBotIngestor(settings=cfg)
        async with session_factory() as session, session.begin():
            tg_specs = await tg_ingestor.fetch_updates(session, trace_id=trace_id)
            await enqueue_telegram_pending_leads(session, tg_specs)

    dedup = ThreeLayerDeduplicator(settings=cfg)
    use_litellm_embedder = cfg.LLM_ROUTE_MODE == "local" or bool(cfg.OPENAI_API_KEY.strip())
    discovery_embedder: Embedder | None = (
        LiteLLMEmbedder(
            llm_router=LiteLLMRouter(settings=cfg, budget_governor=BudgetGovernor(cfg)),
            settings=cfg,
        )
        if use_litellm_embedder
        else None
    )
    async with session_factory() as session, session.begin():
        inserted = await ingest_job_specs(
            session,
            specs,
            user_id=user_id,
            deduplicator=dedup,
            embedder=discovery_embedder,
            check_freshness=True,
            render_client=render_client,
            max_insert=feeds.max_jobs_per_run,
        )
        remaining_cap = (
            max(0, feeds.max_jobs_per_run - inserted)
            if feeds.max_jobs_per_run is not None
            else None
        )
        inserted += await drain_telegram_pending_leads(
            session,
            deduplicator=dedup,
            embedder=discovery_embedder,
            settings=cfg,
            check_freshness=True,
            render_client=render_client,
            max_insert=remaining_cap,
        )

    logger.info(
        "discovery_cycle_completed",
        fetched_count=len(specs),
        inserted_count=inserted,
        trace_id=trace_id,
        stage="ingestion_discovery",
    )
    return inserted


class PipelineRunner:
    """Executes claimed PostgreSQL queue jobs through prefilter, geo-gate, tailor, and synthesis."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings | None = None,
        master_resume: MasterResume | None = None,
        candidate_facts: CandidateFacts | None = None,
        artifacts_dir: Path | None = None,
        prefilter: MultiArchetypePrefilter | None = None,
        profile_router: ResumeProfileRouter | None = None,
        geo_gate: GeoGate | None = None,
        tailor: ResumeTailor | None = None,
        synthesizer: ResumeSynthesizer | None = None,
        telegram_bot: TelegramSummaryBot | None = None,
        ats_client: AtsRpcClient | None = None,
        channel_resolver: ChannelResolver | None = None,
        form_mapper: GenericFormMapper | None = None,
    ) -> None:
        self._sf = session_factory
        self._settings = settings or get_settings()
        self._master_resume = master_resume or load_master_resume()
        self._candidate_facts = (
            candidate_facts if candidate_facts is not None else load_candidate_facts()
        )
        self._artifacts_dir = artifacts_dir or _DEFAULT_ARTIFACTS_DIR
        self._budget = BudgetGovernor(self._settings)
        self._router = LiteLLMRouter(settings=self._settings, budget_governor=self._budget)
        self._embedder: Embedder | None = None
        if prefilter is not None:
            self._prefilter = prefilter
        else:
            use_litellm_embedder = self._settings.LLM_ROUTE_MODE == "local" or bool(
                self._settings.OPENAI_API_KEY.strip()
            )
            embedder: Embedder = (
                LiteLLMEmbedder(llm_router=self._router, settings=self._settings)
                if use_litellm_embedder
                else DeterministicHashEmbedder()
            )
            self._embedder = embedder
            self._prefilter = MultiArchetypePrefilter(embedder=embedder, settings=self._settings)
        self._profile_router = profile_router or ResumeProfileRouter(settings=self._settings)
        self._geo_gate = geo_gate or GeoGate(
            llm_router=self._router,
            settings=self._settings,
            candidate_facts=self._candidate_facts,
        )
        self._tailor = tailor or ResumeTailor(
            llm_router=self._router, budget_governor=self._budget, settings=self._settings
        )
        self._synthesizer = synthesizer or ResumeSynthesizer()
        self._telegram = telegram_bot or TelegramSummaryBot(settings=self._settings)
        self._circuit_breaker = AtsPlatformCircuitBreaker()
        self._ats_client = ats_client or AtsRpcClient(
            settings=self._settings,
            circuit_breaker=self._circuit_breaker,
        )
        self._channel_resolver = channel_resolver or ChannelResolver(
            settings=self._settings,
            render_client=self._ats_client,
            search_client=TierBSearchClient(
                settings=self._settings,
                budget_governor=self._budget,
            ),
        )
        self._form_mapper = form_mapper or GenericFormMapper(
            settings=self._settings,
            llm_router=self._router,
        )
        # Single shared semaphore bounding concurrent Playwright submit RPCs to match
        # Fly max_machines_running (serverless) or 1 (local). For Stage 2+ multi-worker
        # scaling, replace with a Postgres count of state='SUBMITTING' AND channel='playwright_ats'
        # (or a distributed Redis semaphore).
        self._playwright_semaphore = asyncio.Semaphore(self._settings.PLAYWRIGHT_MAX_CONCURRENCY)

    @asynccontextmanager
    async def _acquire_playwright_slot(self, job_id: UUID) -> AsyncIterator[None]:
        """Acquire `_playwright_semaphore` while renewing the job lease so waits don't expire."""
        wait_task = asyncio.create_task(self._playwright_semaphore.acquire())
        acquired = False
        try:
            while not wait_task.done():
                done, _ = await asyncio.wait({wait_task}, timeout=30.0)
                if wait_task in done:
                    break
                async with self._sf() as renew_session, renew_session.begin():
                    db_job = (
                        await renew_session.execute(
                            select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                        )
                    ).scalar_one_or_none()
                    if db_job is not None and db_job.lease_owner is not None:
                        db_job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=180)
                        db_job.updated_at = datetime.now(UTC)
            await wait_task
            acquired = True
            yield
        finally:
            if not wait_task.done():
                wait_task.cancel()
                with suppress(asyncio.CancelledError):
                    await wait_task
            if (
                not acquired
                and wait_task.done()
                and not wait_task.cancelled()
                and wait_task.exception() is None
            ):
                acquired = True
            if acquired:
                self._playwright_semaphore.release()

    async def process_job(self, job: JobRow) -> None:
        """Advance a single claimed `JobRow` through the pipeline until a HITL/terminal state."""
        job_id = job.job_id
        if (
            job.state in (JobState.VERIFIED.value, JobState.RETRY.value)
            and job.approved_at is not None
            and job.channel == "playwright_ats"
            and job.pdf_path
        ):
            raw_platform = getattr(job, "ats_platform", None)
            ats_platform: AtsPlatform | None = (
                cast(AtsPlatform, raw_platform)
                if raw_platform
                else infer_ats_platform(job.canonical_url)
            )
            if ats_platform == "generic_form":
                active_resume = self._master_resume
                if isinstance(getattr(job, "matched_profile_snapshot", None), dict):
                    with suppress(Exception):
                        active_resume = MasterResume.model_validate(job.matched_profile_snapshot)
                screening_answers, approved_sensitive = build_screening_answers(
                    self._candidate_facts,
                    email=active_resume.profile.email,
                    phone=active_resume.profile.phone,
                    include_sensitive=bool(getattr(job, "approve_sensitive_fields", False)),
                )
                override_answers = getattr(job, "screening_answers_override", None)
                if isinstance(override_answers, dict):
                    for k, v in override_answers.items():
                        screening_answers[str(k)] = str(v)

                extract_res = await self._ats_client.extract_form(job.canonical_url)
                if extract_res.status == "CAPTCHA_PAUSED":
                    async with self._sf() as session, session.begin():
                        db_job = (
                            await session.execute(
                                select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                            )
                        ).scalar_one_or_none()
                        if db_job is not None:
                            base = self._settings.JUAB_WEB_BASE_URL.rstrip("/")
                            db_job.handoff_url = f"{base}/leads/{job_id}/handoff"
                            await transition_job_state(
                                session,
                                job_id,
                                JobState.CAPTCHA_PAUSED,
                                stage="generic_form_extract_captcha",
                                clear_lease=True,
                                channel="playwright_ats",
                            )
                    return
                if extract_res.status in {"BOT_BLOCKED", "FAILED", "SSRF_BLOCKED"}:
                    async with self._sf() as session, session.begin():
                        await retry_or_fail_job(
                            session,
                            job_id,
                            stage=f"generic_form_extract_{extract_res.status.lower()}",
                        )
                    return

                target_url = str(extract_res.final_url or job.canonical_url)
                async with self._sf() as session, session.begin():
                    mapping = await self._form_mapper.map_fields(
                        session,
                        job_id=job_id,
                        trace_id=job.trace_id,
                        fields=extract_res.fields,
                        facts=self._candidate_facts,
                        resume=active_resume,
                        existing_answers=screening_answers,
                        include_sensitive=bool(getattr(job, "approve_sensitive_fields", False)),
                    )
                    db_job = (
                        await session.execute(
                            select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                        )
                    ).scalar_one_or_none()
                    if db_job is None:
                        return
                    if mapping.missing_required_question is not None:
                        db_job.missing_question = mapping.missing_required_question
                        db_job.approved_at = None
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.PAUSED_QUESTION,
                            stage="generic_form_missing_question",
                            clear_lease=True,
                            channel="playwright_ats",
                        )
                        return
                    if target_url != db_job.canonical_url:
                        db_job.canonical_url = target_url

                async with self._acquire_playwright_slot(job_id):
                    await self._ats_client.submit_application(
                        self._sf,
                        job_id=job_id,
                        ats_platform="generic_form",
                        target_url=target_url,
                        pdf_path=job.pdf_path,
                        screening_answers=mapping.answers,
                        auto_submit=False,  # ADR-010: hard-enforced handoff-only
                        approved_sensitive_fields=approved_sensitive,
                    )
                return

            if ats_platform is not None:
                contact_email = self._master_resume.profile.email
                contact_phone = self._master_resume.profile.phone
                if isinstance(getattr(job, "matched_profile_snapshot", None), dict):
                    try:
                        snap = MasterResume.model_validate(job.matched_profile_snapshot)
                        contact_email = snap.profile.email
                        contact_phone = snap.profile.phone
                    except Exception:
                        pass
                screening_answers, approved_sensitive = build_screening_answers(
                    self._candidate_facts,
                    email=contact_email,
                    phone=contact_phone,
                    include_sensitive=bool(getattr(job, "approve_sensitive_fields", False)),
                )
                async with self._acquire_playwright_slot(job_id):
                    await self._ats_client.submit_application(
                        self._sf,
                        job_id=job_id,
                        ats_platform=ats_platform,
                        target_url=job.canonical_url,
                        pdf_path=job.pdf_path,
                        screening_answers=screening_answers,
                        auto_submit=self._settings.AUTO_SUBMIT,
                        approved_sensitive_fields=approved_sensitive,
                    )
            return

        try:
            async with self._sf() as session, session.begin():
                row = (
                    await session.execute(select(JobRow).where(JobRow.job_id == job_id))
                ).scalar_one_or_none()
                if row is None:
                    return

                state = JobState(row.state)
                if state == JobState.RETRY:
                    if row.geo_evaluation is not None:
                        await transition_job_state(
                            session,
                            row.job_id,
                            JobState.GEO_APPROVED,
                            stage="retry_resume_geo_approved",
                        )
                        state = JobState.GEO_APPROVED
                    elif row.archetype is not None:
                        await transition_job_state(
                            session,
                            row.job_id,
                            JobState.LIVE_VERIFIED,
                            stage="retry_resume_live_verified",
                        )
                        state = JobState.LIVE_VERIFIED
                    else:
                        await transition_job_state(
                            session,
                            row.job_id,
                            JobState.DISCOVERED,
                            stage="retry_resume_discovered",
                        )
                        state = JobState.DISCOVERED

                if state == JobState.DISCOVERED:
                    try:
                        pre = await self._prefilter.score_job(
                            description=row.raw_description_sanitized,
                            role_title=row.role_title,
                            job_id=row.job_id,
                            trace_id=row.trace_id,
                            session=session,
                        )
                    except Exception as exc:
                        if self._settings.LLM_ROUTE_MODE == "local" and is_local_transport_error(
                            exc
                        ):
                            defer_until = datetime.now(UTC) + timedelta(minutes=5)
                            if row.state == JobState.RETRY.value:
                                row.next_retry_at = defer_until
                                row.lease_owner = None
                                row.lease_expires_at = None
                                row.updated_at = datetime.now(UTC)
                            else:
                                await transition_job_state(
                                    session,
                                    row.job_id,
                                    JobState.RETRY,
                                    stage="prefilter_ollama_defer",
                                    next_retry_at=defer_until,
                                    clear_lease=True,
                                )
                            return
                        raise
                    row.archetype = pre.matched_archetype
                    emb_attr = active_embedding_attr(self._settings)
                    expected_dim = 768 if emb_attr == "description_embedding_768" else 1536
                    if (
                        pre.job_embedding
                        and getattr(row, emb_attr) is None
                        and not isinstance(self._embedder, DeterministicHashEmbedder)
                        and len(pre.job_embedding) == expected_dim
                    ):
                        setattr(row, emb_attr, list(pre.job_embedding))
                    if not pre.passed_floor:
                        await transition_job_state(
                            session,
                            row.job_id,
                            JobState.EXPIRED,
                            stage="prefilter_below_floor",
                            clear_lease=True,
                        )
                        return
                    profile_match = await self._profile_router.select_best_profile(
                        session,
                        role_title=row.role_title,
                        description=row.raw_description_sanitized,
                        job_embedding=pre.job_embedding,
                        job_id=row.job_id,
                        trace_id=row.trace_id,
                    )
                    if profile_match is not None:
                        row.matched_profile_id = profile_match.profile_id
                        row.matched_keywords = list(profile_match.matched_keywords)
                    await transition_job_state(
                        session,
                        row.job_id,
                        JobState.DEDUPED,
                        stage="prefilter_passed",
                    )
                    await transition_job_state(
                        session,
                        row.job_id,
                        JobState.LIVE_VERIFIED,
                        stage="freshness_verified",
                    )
                    state = JobState.LIVE_VERIFIED

                if state in (JobState.DEDUPED, JobState.LIVE_VERIFIED):
                    if state == JobState.DEDUPED:
                        await transition_job_state(
                            session,
                            row.job_id,
                            JobState.LIVE_VERIFIED,
                            stage="freshness_verified",
                        )
                    geo_res = await self._geo_gate.evaluate_job(
                        session,
                        job_id=row.job_id,
                        raw_description=row.raw_description_sanitized,
                        role_title=row.role_title,
                        company_name=row.company_name,
                        trace_id=row.trace_id,
                        persist=True,
                    )
                    state = geo_res.target_state
                    if state in (JobState.GEO_REVIEW, JobState.GEO_REJECTED):
                        row.lease_expires_at = None
                        row.lease_owner = None
                        if state == JobState.GEO_REVIEW:
                            await self._notify_hitl_digest(session, row, state)
                        return

                if state == JobState.GEO_APPROVED:
                    active_resume = self._master_resume
                    if row.matched_profile_id is not None:
                        profile_row = (
                            await session.execute(
                                select(ResumeProfileRow).where(
                                    ResumeProfileRow.profile_id == row.matched_profile_id
                                )
                            )
                        ).scalar_one_or_none()
                        if profile_row is not None:
                            active_resume = MasterResume.model_validate(profile_row.resume_json)
                    row.matched_profile_snapshot = active_resume.model_dump(mode="json")

                    source_tier_val: Literal["tier_a", "tier_b", "tier_c"] = (
                        "tier_b"
                        if row.source_tier == "tier_b"
                        else ("tier_c" if row.source_tier == "tier_c" else "tier_a")
                    )
                    spec = JobSpec(
                        job_id=row.job_id,
                        source_tier=source_tier_val,
                        connector=row.connector,
                        canonical_url=row.canonical_url,  # type: ignore[arg-type]
                        ats_req_id=row.ats_req_id,
                        company_name=row.company_name,
                        employer_entity=row.employer_entity,
                        role_title=row.role_title,
                        raw_description_sanitized=row.raw_description_sanitized,
                        recipient_email=row.recipient_email,
                        matched_profile_id=row.matched_profile_id,
                        matched_keywords=list(row.matched_keywords or []),
                        state=state,
                        discovered_at=row.discovered_at,
                        trace_id=row.trace_id,
                    )
                    tailor_res = await self._tailor.process_job(
                        session,
                        job_row=row,
                        job_spec=spec,
                        master_resume=active_resume,
                    )
                    if tailor_res.final_state not in (
                        JobState.TAILORED,
                        JobState.VERIFIED,
                        JobState.AWAITING_APPROVAL,
                        JobState.NO_CHANNEL,
                    ):
                        row.lease_expires_at = None
                        row.lease_owner = None
                        return

                    out_pdf = self._artifacts_dir / str(row.job_id) / "resume.pdf"
                    synth = await self._synthesizer.synthesize(
                        resume=active_resume,
                        diffs=tailor_res.diffs,
                        output_path=out_pdf,
                        job_id=row.job_id,
                    )
                    try:
                        row.pdf_path = out_pdf.relative_to(self._artifacts_dir).as_posix()
                    except ValueError:
                        row.pdf_path = str(out_pdf)
                    row.pdf_page_count = synth.page_count

                    if tailor_res.final_state == JobState.TAILORED:
                        await transition_job_state(
                            session,
                            row.job_id,
                            JobState.VERIFIED,
                            stage="synthesis_verified",
                        )

                    channel = row.channel or infer_submission_channel(
                        row.canonical_url, row.recipient_email
                    )
                    if channel is None:
                        resolved = await self._channel_resolver.resolve(session, job=row)
                        row.channel_checked_at = datetime.now(UTC)
                        if resolved.outcome == "duplicate_applied":
                            await transition_job_state(
                                session,
                                row.job_id,
                                JobState.DUPLICATE_APPLIED,
                                stage=resolved.stage,
                                clear_lease=True,
                            )
                            return
                        if resolved.channel == "playwright_ats":
                            channel = "playwright_ats"
                            row.ats_platform = resolved.ats_platform
                            if resolved.resolved_url:
                                row.canonical_url = resolved.resolved_url
                                row.employer_entity = extract_employer_entity(
                                    row.company_name, resolved.resolved_url
                                )
                        elif resolved.channel == "resend_email" and resolved.recipient_email:
                            channel = "resend_email"
                            row.recipient_email = resolved.recipient_email
                    elif channel == "playwright_ats" and not row.ats_platform:
                        row.ats_platform = infer_ats_platform(row.canonical_url)

                    row.channel = channel
                    next_hitl = (
                        JobState.AWAITING_APPROVAL if channel is not None else JobState.NO_CHANNEL
                    )
                    if JobState(row.state) != next_hitl:
                        await transition_job_state(
                            session,
                            row.job_id,
                            next_hitl,
                            stage="hitl_ready",
                            clear_lease=True,
                        )
                    else:
                        row.lease_expires_at = None
                        row.lease_owner = None
                    if next_hitl in (JobState.AWAITING_APPROVAL, JobState.NO_CHANNEL):
                        await self._notify_hitl_digest(session, row, next_hitl)
        except Exception as exc:
            logger.error(
                "pipeline_job_failed",
                job_id=str(job_id),
                error_type=type(exc).__name__,
                stage="pipeline_worker",
            )
            async with self._sf() as err_session, err_session.begin():
                await retry_or_fail_job(
                    err_session,
                    job_id,
                    stage="pipeline_worker_error",
                )

    async def _notify_hitl_digest(
        self,
        session: AsyncSession,
        row: JobRow,
        state: JobState,
    ) -> None:
        summary = TelegramLeadSummary(
            job_id=row.job_id,
            role_title=row.role_title,
            company_name=row.company_name,
            state=state,
            matched_profile_id=row.matched_profile_id,
            matched_keywords=tuple(row.matched_keywords or ()),
        )
        await self._telegram.send_digest(session, [summary])


async def sweep_no_channel_backlog(
    session: AsyncSession,
    *,
    channel_resolver: ChannelResolver,
    batch_size: int = 10,
    now: datetime | None = None,
    job_id: UUID | None = None,
    user_id: UUID | None = None,
) -> dict[str, int]:
    """Re-check `NO_CHANNEL` leads with 24h backoff (or a single forced `job_id`)."""
    reference = now or datetime.now(UTC)
    backoff_cutoff = reference - timedelta(hours=24)

    stmt = select(JobRow).where(JobRow.state == JobState.NO_CHANNEL.value)
    if user_id is not None:
        stmt = stmt.where(JobRow.user_id == user_id)
    if job_id is not None:
        stmt = stmt.where(JobRow.job_id == job_id)
    else:
        stmt = (
            stmt.where(
                or_(
                    JobRow.channel_checked_at.is_(None),
                    JobRow.channel_checked_at <= backoff_cutoff,
                )
            )
            .order_by(JobRow.discovered_at.asc())
            .limit(max(1, batch_size))
        )

    rows = list((await session.execute(stmt.with_for_update(skip_locked=True))).scalars().all())
    counts = {"checked": 0, "resolved_ats": 0, "resolved_email": 0, "still_no_channel": 0}

    for row in rows:
        counts["checked"] += 1
        res = await channel_resolver.resolve(session, job=row)
        row.channel_checked_at = reference
        if res.outcome == "duplicate_applied":
            await transition_job_state(
                session,
                row.job_id,
                JobState.DUPLICATE_APPLIED,
                stage=res.stage,
                clear_lease=True,
            )
        elif res.channel == "playwright_ats":
            row.ats_platform = res.ats_platform
            if res.resolved_url:
                row.canonical_url = res.resolved_url
            row.approved_at = None
            await transition_job_state(
                session,
                row.job_id,
                JobState.AWAITING_APPROVAL,
                stage=res.stage,
                clear_lease=True,
                channel="playwright_ats",
            )
            counts["resolved_ats"] += 1
        elif res.channel == "resend_email" and res.recipient_email:
            row.recipient_email = res.recipient_email
            row.approved_at = None
            await transition_job_state(
                session,
                row.job_id,
                JobState.AWAITING_APPROVAL,
                stage=res.stage,
                clear_lease=True,
                channel="resend_email",
            )
            counts["resolved_email"] += 1
        else:
            counts["still_no_channel"] += 1

    return counts


async def run_worker(
    *,
    once: bool = False,
    skip_discovery: bool = False,
    feeds_path: Path | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run discovery and `LeaseWorker` + lease reaper once or as a daemon."""
    cfg = settings or get_settings()
    configure_logging(cfg.LOG_LEVEL)
    engine = create_db_engine(cfg)
    sf = create_session_factory(engine)
    feeds = load_feeds_config(feeds_path)

    runner = PipelineRunner(session_factory=sf, settings=cfg)
    worker = LeaseWorker(
        session_factory=sf,
        database_url=cfg.DATABASE_URL,
        worker_id=f"juab-worker-{uuid4().hex[:8]}",
        claim_states=[
            JobState.DISCOVERED,
            JobState.RETRY,
            JobState.DEDUPED,
            JobState.LIVE_VERIFIED,
            JobState.GEO_APPROVED,
            JobState.VERIFIED,
        ],
        handler=runner.process_job,
        lease_seconds=180,
        batch_size=max(5, cfg.PLAYWRIGHT_MAX_CONCURRENCY),
        fallback_poll_seconds=10.0,
    )

    try:
        if isinstance(runner._embedder, LiteLLMEmbedder):
            try:
                async with sf() as bf_session, bf_session.begin():
                    await backfill_active_embeddings(
                        bf_session, embedder=runner._embedder, settings=cfg
                    )
            except Exception as bf_exc:
                if not isinstance(bf_exc, BudgetExceededError) and not is_local_transport_error(
                    bf_exc
                ):
                    raise
                logger.warning(
                    "startup_embedding_backfill_deferred",
                    route_mode=cfg.LLM_ROUTE_MODE,
                    error_type=type(bf_exc).__name__,
                    stage="embedding_backfill",
                )

        discovered = 0
        if not skip_discovery:
            try:
                discovered = await run_discovery_once(sf, settings=cfg, feeds_path=feeds_path)
            except Exception as disc_exc:
                if not isinstance(disc_exc, BudgetExceededError) and not is_local_transport_error(
                    disc_exc
                ):
                    raise
                logger.warning(
                    "startup_discovery_deferred",
                    route_mode=cfg.LLM_ROUTE_MODE,
                    error_type=type(disc_exc).__name__,
                    stage="ingestion_discovery",
                )

        if once:
            async with sf() as session, session.begin():
                await reap_expired_leases(session)
            processed = 0
            while True:
                batch = await worker.run_once()
                processed += batch
                if batch == 0:
                    break
            return {"discovered": discovered, "processed": processed}

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, ValueError, RuntimeError):
                loop.add_signal_handler(sig, stop_event.set)

        async def _periodic_loops() -> None:
            last_discovery = asyncio.get_running_loop().time()
            last_no_channel_sweep = 0.0
            while not stop_event.is_set():
                async with sf() as session, session.begin():
                    await reap_expired_leases(session)
                    queued_submits = (
                        await session.execute(
                            select(func.count())
                            .select_from(JobRow)
                            .where(
                                JobRow.state.in_(
                                    [JobState.VERIFIED.value, JobState.SUBMITTING.value]
                                ),
                                JobRow.channel == "playwright_ats",
                            )
                        )
                    ).scalar_one()
                now_mono = asyncio.get_running_loop().time()
                if queued_submits == 0 and (now_mono - last_no_channel_sweep) >= 300.0:
                    async with sf() as sweep_session, sweep_session.begin():
                        await sweep_no_channel_backlog(
                            sweep_session,
                            channel_resolver=runner._channel_resolver,
                            batch_size=10,
                        )
                    last_no_channel_sweep = now_mono
                if (
                    not skip_discovery
                    and (now_mono - last_discovery) >= feeds.discovery_interval_seconds
                ):
                    try:
                        await run_discovery_once(sf, settings=cfg, feeds_path=feeds_path)
                    except Exception as disc_exc:
                        if not isinstance(
                            disc_exc, BudgetExceededError
                        ) and not is_local_transport_error(disc_exc):
                            raise
                        logger.warning(
                            "periodic_discovery_deferred",
                            route_mode=cfg.LLM_ROUTE_MODE,
                            error_type=type(disc_exc).__name__,
                            stage="ingestion_discovery",
                        )
                    finally:
                        last_discovery = now_mono
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=30.0)

        worker_task = asyncio.create_task(worker.run())
        periodic_task = asyncio.create_task(_periodic_loops())
        stop_task = asyncio.create_task(stop_event.wait())
        unexpected_error: BaseException | None = None
        unexpected_task_name: str | None = None
        try:
            done, _pending = await asyncio.wait(
                {stop_task, worker_task, periodic_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task not in done:
                for task, name in ((worker_task, "worker"), (periodic_task, "periodic")):
                    if task in done:
                        unexpected_task_name = name
                        if not task.cancelled():
                            unexpected_error = task.exception()
                        break
                stop_event.set()
                logger.error(
                    "worker_supervision_unexpected_exit",
                    task_name=unexpected_task_name,
                    error_type=type(unexpected_error).__name__ if unexpected_error else "None",
                    stage="worker_supervision",
                )
        finally:
            stop_event.set()
            if not stop_task.done():
                stop_task.cancel()
            with suppress(asyncio.CancelledError):
                await stop_task
            await worker.drain(timeout_seconds=float(cfg.DRAIN_TIMEOUT_SECONDS))
            if not periodic_task.done():
                periodic_task.cancel()
            with suppress(asyncio.CancelledError):
                await periodic_task
            if not worker_task.done():
                worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await worker_task
        if unexpected_error is not None:
            raise unexpected_error
        if unexpected_task_name is not None:
            raise RuntimeError(f"{unexpected_task_name}_task exited unexpectedly")
        return {"discovered": discovered, "processed": 0}
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python -m src.worker`."""
    parser = argparse.ArgumentParser(description="Run Get JUAB discovery and queue worker.")
    parser.add_argument("--once", action="store_true", help="Run one discovery + drain pass.")
    parser.add_argument("--skip-discovery", action="store_true", help="Skip discovery polling.")
    parser.add_argument("--feeds", type=Path, default=None, help="Optional feeds.json path.")
    args = parser.parse_args(argv)

    asyncio.run(
        run_worker(
            once=bool(args.once),
            skip_discovery=bool(args.skip_discovery),
            feeds_path=args.feeds,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
