"""Rewrite-constrained resume tailoring orchestrator anchored to immutable bullet IDs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import Field, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings, get_settings
from src.core.db import JobRow, TailoringAuditRow
from src.core.llm_router import LiteLLMRouter, estimate_cloud_cost_usd, is_local_transport_error
from src.core.logging import get_logger
from src.core.metrics import NLI_GATEKEEPER_OUTCOMES_TOTAL
from src.core.schemas.domain import (
    EntailmentAudit,
    JobSpec,
    JobState,
    StrictModel,
    TailoredBulletDiff,
)
from src.core.schemas.fixtures import MasterBullet, MasterResume
from src.intelligence.gatekeeper import BulletCandidate, DualGatekeeper
from src.intelligence.sanitizer import wrap_untrusted_context
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)

_DEFAULT_TAILOR_PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "tailor_v1.txt"
MAX_TAILOR_RETRIES = 2


class _TailorRewriteItem(StrictModel):
    bullet_id: str = Field(min_length=1)
    tailored_text: str = Field(min_length=1)
    relevance_score: float = Field(ge=0.0, le=1.0)


class _TailorResponse(StrictModel):
    rewrites: list[_TailorRewriteItem]


@dataclass(frozen=True, slots=True)
class TailoringResult:
    """Result of tailoring a `MasterResume` against a `JobSpec`."""

    job_id: UUID
    final_state: JobState
    diffs: tuple[TailoredBulletDiff, ...]
    audits: tuple[EntailmentAudit, ...]
    fallback_count: int
    total_cost_usd: float
    deferred_for_budget: bool = False


def _parse_tailor_response(raw_json: str) -> dict[str, _TailorRewriteItem]:
    cleaned = raw_json.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    parsed = _TailorResponse.model_validate(json.loads(cleaned))
    return {item.bullet_id: item for item in parsed.rewrites}


def _collect_master_bullets(resume: MasterResume) -> list[MasterBullet]:
    return [bullet for role in resume.roles for bullet in role.bullets]


class ResumeTailor:
    """Orchestrates rewrite-constrained tailoring, Dual Gatekeeper retries, and state updates."""

    def __init__(
        self,
        *,
        llm_router: LiteLLMRouter | None = None,
        gatekeeper: DualGatekeeper | None = None,
        budget_governor: BudgetGovernor | None = None,
        settings: Settings | None = None,
        prompt_path: Path | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._budget = budget_governor or BudgetGovernor(self._settings)
        self._llm_router = llm_router or LiteLLMRouter(
            settings=self._settings, budget_governor=self._budget
        )
        self._gatekeeper = gatekeeper or DualGatekeeper(
            llm_router=self._llm_router, settings=self._settings
        )
        path = prompt_path or _DEFAULT_TAILOR_PROMPT_PATH
        self._system_prompt = path.read_text(encoding="utf-8")

    async def _generate_rewrites(
        self,
        session: AsyncSession,
        *,
        job_id: UUID,
        trace_id: str,
        wrapped_context: str,
        bullets: list[MasterBullet],
        retry_feedback: dict[str, str] | None = None,
        stage: str = "tailor",
    ) -> dict[str, _TailorRewriteItem]:
        bullet_payload = [
            {
                "bullet_id": b.bullet_id,
                "source_text": b.text,
                "skills": b.skills,
                **(
                    {"gatekeeper_feedback": retry_feedback[b.bullet_id]}
                    if retry_feedback and b.bullet_id in retry_feedback
                    else {}
                ),
            }
            for b in bullets
        ]
        user_content = (
            f"{wrapped_context}\n\n"
            f"IMMUTABLE_MASTER_BULLETS:\n{json.dumps(bullet_payload, ensure_ascii=False)}"
        )
        result = await self._llm_router.call_local_first(
            session,
            messages=[
                {"role": "system", "content": self._system_prompt},
                {"role": "user", "content": user_content},
            ],
            stage=stage,
            job_id=job_id,
            trace_id=trace_id,
            temperature=0.0,
            max_tokens=2048,
            response_format={"type": "json_object"},
            fallback_model=self._settings.TAILOR_MODEL,
            timeout_seconds=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS,
        )
        try:
            return _parse_tailor_response(result.content)
        except (json.JSONDecodeError, ValidationError) as exc:
            logger.warning(
                "tailor_response_parse_failed",
                trace_id=trace_id,
                job_id=str(job_id),
                error_type=type(exc).__name__,
            )
            return {}

    async def tailor_bullets(
        self,
        session: AsyncSession,
        *,
        job_spec: JobSpec,
        master_resume: MasterResume,
        forwarded_email_body: str | None = None,
    ) -> tuple[list[TailoredBulletDiff], list[EntailmentAudit], set[str], float]:
        """Run rewrite-constrained tailoring + Dual Gatekeeper with `max_retries=2`."""
        bullets = _collect_master_bullets(master_resume)
        bullet_map = {b.bullet_id: b for b in bullets}
        wrapped_context = wrap_untrusted_context(
            description=job_spec.raw_description_sanitized,
            company_name=job_spec.company_name,
            role_title=job_spec.role_title,
            canonical_url=str(job_spec.canonical_url),
            forwarded_email_body=forwarded_email_body,
        )

        # Track per-bullet latest candidate, audit, and retry_count.
        accepted_diffs: dict[str, TailoredBulletDiff] = {}
        final_audits: dict[str, EntailmentAudit] = {}
        fallback_ids: set[str] = set()
        pending = list(bullets)
        feedback: dict[str, str] = {}

        for attempt in range(MAX_TAILOR_RETRIES + 1):
            if not pending:
                break

            try:
                is_local_tailor = (
                    self._settings.LLM_ROUTE_MODE == "local"
                    or self._settings.TAILOR_MODEL.strip().lower().startswith("ollama/")
                )
                gen_estimate = (
                    0.0
                    if is_local_tailor
                    else self._safe_estimate_cost(
                        model=self._settings.TAILOR_MODEL,
                        messages=[
                            {"role": "system", "content": self._system_prompt},
                            {"role": "user", "content": wrapped_context},
                        ],
                        max_tokens=1536,
                    )
                )
                await self._budget.check_tailoring_app_cap(
                    session, job_spec.job_id, estimated_cost_usd=gen_estimate
                )
                if not is_local_tailor:
                    await self._budget.check_cloud_call_allowed(
                        session, estimated_cost_usd=gen_estimate
                    )
            except BudgetExceededError as exc:
                if exc.scope == "per_app":
                    # Per-app cap reached (even before initial attempt) -> master fallback.
                    for b in pending:
                        self._apply_master_fallback(
                            b,
                            attempt=attempt,
                            accepted_diffs=accepted_diffs,
                            final_audits=final_audits,
                            fallback_ids=fallback_ids,
                        )
                    pending = []
                    break
                raise

            stage = "tailor" if attempt == 0 else "tailor_retry"
            rewrites = await self._generate_rewrites(
                session,
                job_id=job_spec.job_id,
                trace_id=job_spec.trace_id,
                wrapped_context=wrapped_context,
                bullets=pending,
                retry_feedback=feedback if attempt > 0 else None,
                stage=stage,
            )

            candidates: list[BulletCandidate] = []
            relevance_by_id: dict[str, float] = {}
            for b in pending:
                rw = rewrites.get(b.bullet_id)
                claim = rw.tailored_text if rw is not None else b.text
                relevance_by_id[b.bullet_id] = rw.relevance_score if rw is not None else 0.5
                candidates.append(
                    BulletCandidate(bullet_id=b.bullet_id, source_text=b.text, claim_text=claim)
                )

            try:
                effective_judge = (
                    self._settings.OLLAMA_NLI_MODEL.strip()
                    if self._settings.LLM_ROUTE_MODE == "local"
                    and self._settings.OLLAMA_NLI_MODEL.strip()
                    else self._settings.NLI_JUDGE_MODEL
                )
                judge_estimate = (
                    0.0
                    if effective_judge.strip().lower().startswith("ollama/")
                    else self._safe_estimate_cost(
                        model=effective_judge,
                        messages=[
                            {
                                "role": "user",
                                "content": json.dumps([c.claim_text for c in candidates]),
                            },
                        ],
                        max_tokens=1024,
                    )
                )
                await self._budget.check_tailoring_app_cap(
                    session, job_spec.job_id, estimated_cost_usd=judge_estimate
                )
                audits = await self._gatekeeper.evaluate(
                    session,
                    candidates,
                    job_id=job_spec.job_id,
                    trace_id=job_spec.trace_id,
                    retry_count=attempt,
                )
            except BudgetExceededError as exc:
                if exc.scope == "per_app":
                    for b in pending:
                        self._apply_master_fallback(
                            b,
                            attempt=attempt,
                            accepted_diffs=accepted_diffs,
                            final_audits=final_audits,
                            fallback_ids=fallback_ids,
                        )
                    pending = []
                    break
                raise

            next_pending: list[MasterBullet] = []
            for audit in audits:
                src = bullet_map[audit.source_bullet_id]
                if audit.verdict == "ENTAILED" and audit.numeric_check_passed:
                    accepted_diffs[src.bullet_id] = TailoredBulletDiff(
                        bullet_id=src.bullet_id,
                        original_text=src.text,
                        tailored_text=audit.claim_text,
                        entailment_verdict="ENTAILED",
                        relevance_score=relevance_by_id[src.bullet_id],
                    )
                    final_audits[src.bullet_id] = audit
                elif attempt < MAX_TAILOR_RETRIES:
                    feedback[src.bullet_id] = (
                        f"Previous rewrite rejected ({audit.verdict}, "
                        f"numeric_check_passed={audit.numeric_check_passed}). "
                        "Stay strictly grounded in source_text."
                    )
                    next_pending.append(src)
                else:
                    self._apply_master_fallback(
                        src,
                        attempt=attempt,
                        accepted_diffs=accepted_diffs,
                        final_audits=final_audits,
                        fallback_ids=fallback_ids,
                        rejected_audit=audit,
                    )

            pending = next_pending

        ordered_diffs = [accepted_diffs[b.bullet_id] for b in bullets]
        ordered_audits = [final_audits[b.bullet_id] for b in bullets]
        total_cost = await self._budget.get_job_tailoring_spend(session, job_spec.job_id)
        return ordered_diffs, ordered_audits, fallback_ids, total_cost

    @staticmethod
    async def _defer_without_retry_burn(
        session: AsyncSession,
        *,
        job_row: JobRow,
        defer_until: datetime,
        stage: str,
    ) -> None:
        if job_row.state == JobState.RETRY.value:
            locked = (
                (
                    await session.execute(
                        select(JobRow).where(JobRow.job_id == job_row.job_id).with_for_update()
                    )
                ).scalar_one()
                if isinstance(session, AsyncSession)
                else job_row
            )
            locked.next_retry_at = defer_until
            locked.lease_owner = None
            locked.lease_expires_at = None
            locked.updated_at = datetime.now(UTC)
            return
        await transition_job_state(
            session,
            job_row.job_id,
            JobState.RETRY,
            stage=stage,
            next_retry_at=defer_until,
            clear_lease=True,
        )

    @staticmethod
    def _safe_estimate_cost(
        *,
        model: str,
        messages: list[dict[str, str]],
        max_tokens: int,
    ) -> float:
        try:
            return estimate_cloud_cost_usd(model=model, messages=messages, max_tokens=max_tokens)
        except ValueError:
            return 0.0

    @staticmethod
    def _apply_master_fallback(
        bullet: MasterBullet,
        *,
        attempt: int,
        accepted_diffs: dict[str, TailoredBulletDiff],
        final_audits: dict[str, EntailmentAudit],
        fallback_ids: set[str],
        rejected_audit: EntailmentAudit | None = None,
    ) -> None:
        fallback_ids.add(bullet.bullet_id)
        NLI_GATEKEEPER_OUTCOMES_TOTAL.labels(verdict="fallback_to_master").inc()
        accepted_diffs[bullet.bullet_id] = TailoredBulletDiff(
            bullet_id=bullet.bullet_id,
            original_text=bullet.text,
            tailored_text=bullet.text,
            entailment_verdict=rejected_audit.verdict
            if rejected_audit is not None
            else "UNSUPPORTED",
            relevance_score=0.5,
        )
        final_audits[bullet.bullet_id] = (
            rejected_audit
            if rejected_audit is not None
            else EntailmentAudit(
                verdict="UNSUPPORTED",
                claim_text=bullet.text,
                source_bullet_id=bullet.bullet_id,
                numeric_check_passed=True,
                retry_count=min(attempt, MAX_TAILOR_RETRIES),
            )
        )

    async def process_job(
        self,
        session: AsyncSession,
        *,
        job_row: JobRow,
        job_spec: JobSpec,
        master_resume: MasterResume,
        forwarded_email_body: str | None = None,
    ) -> TailoringResult:
        """Tailor a `GEO_APPROVED` job, persist `tailoring_audits`, and advance state."""
        if job_row.job_id != job_spec.job_id:
            raise ValueError(
                f"Mismatched job_id between job_row ({job_row.job_id}) and job_spec ({job_spec.job_id})"
            )
        try:
            diffs, audits, fallback_ids, total_cost = await self.tailor_bullets(
                session,
                job_spec=job_spec,
                master_resume=master_resume,
                forwarded_email_body=forwarded_email_body,
            )
            await session.execute(
                delete(TailoringAuditRow).where(TailoringAuditRow.job_id == job_row.job_id)
            )
            now = datetime.now(UTC)
            for diff, audit in zip(diffs, audits, strict=True):
                is_rejected = (
                    diff.bullet_id in fallback_ids
                    or audit.verdict != "ENTAILED"
                    or not audit.numeric_check_passed
                )
                session.add(
                    TailoringAuditRow(
                        audit_id=uuid4(),
                        job_id=job_row.job_id,
                        bullet_id=diff.bullet_id,
                        original_text=diff.original_text,
                        tailored_text=diff.tailored_text,
                        rejected_claim_text=audit.claim_text if is_rejected else None,
                        entailment_verdict=audit.verdict,
                        numeric_check_passed=audit.numeric_check_passed,
                        relevance_score=diff.relevance_score,
                        retry_count=audit.retry_count,
                        fallback_to_master=diff.bullet_id in fallback_ids,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.flush()

            await transition_job_state(session, job_row.job_id, JobState.TAILORED, stage="tailor")
            await transition_job_state(
                session, job_row.job_id, JobState.VERIFIED, stage="nli_gatekeeper"
            )
            has_channel = job_row.channel is not None
            next_state = JobState.AWAITING_APPROVAL if has_channel else JobState.NO_CHANNEL
            await transition_job_state(
                session, job_row.job_id, next_state, stage="tailor_route_channel"
            )
        except BudgetExceededError as exc:
            if exc.scope in ("daily_hard", "monthly_hard"):
                # Defer without incrementing retry_count toward FAILED.
                defer_until = datetime.now(UTC) + timedelta(minutes=30)
                await self._defer_without_retry_burn(
                    session,
                    job_row=job_row,
                    defer_until=defer_until,
                    stage="tailoring_budget_defer",
                )
                logger.warning(
                    "tailoring_deferred_budget_cap",
                    trace_id=job_spec.trace_id,
                    job_id=str(job_row.job_id),
                    scope=exc.scope,
                    spent_usd=round(exc.spent_usd, 4),
                    limit_usd=round(exc.limit_usd, 4),
                )
                return TailoringResult(
                    job_id=job_row.job_id,
                    final_state=JobState.RETRY,
                    diffs=(),
                    audits=(),
                    fallback_count=0,
                    total_cost_usd=await self._budget.get_job_tailoring_spend(
                        session, job_row.job_id
                    ),
                    deferred_for_budget=True,
                )
            raise
        except SQLAlchemyError as exc:
            logger.error(
                "tailoring_db_failure",
                trace_id=job_spec.trace_id,
                job_id=str(job_row.job_id),
                error_type=type(exc).__name__,
            )
            if isinstance(session, AsyncSession):
                await session.rollback()
                if session.bind is not None:
                    async with (
                        AsyncSession(bind=session.bind, expire_on_commit=False) as rec_session,
                        rec_session.begin(),
                    ):
                        updated_job = await retry_or_fail_job(
                            rec_session, job_row.job_id, stage="tailoring_error"
                        )
                        spend = await self._budget.get_job_tailoring_spend(
                            rec_session, job_row.job_id
                        )
                else:
                    updated_job = await retry_or_fail_job(
                        session, job_row.job_id, stage="tailoring_error"
                    )
                    spend = await self._budget.get_job_tailoring_spend(session, job_row.job_id)
            else:
                updated_job = await retry_or_fail_job(
                    session, job_row.job_id, stage="tailoring_error"
                )
                spend = await self._budget.get_job_tailoring_spend(session, job_row.job_id)
            return TailoringResult(
                job_id=job_row.job_id,
                final_state=JobState(updated_job.state),
                diffs=(),
                audits=(),
                fallback_count=0,
                total_cost_usd=spend,
            )
        except Exception as exc:
            if self._settings.LLM_ROUTE_MODE == "local" and is_local_transport_error(exc):
                defer_until = datetime.now(UTC) + timedelta(minutes=5)
                await self._defer_without_retry_burn(
                    session,
                    job_row=job_row,
                    defer_until=defer_until,
                    stage="tailoring_ollama_defer",
                )
                logger.warning(
                    "tailoring_deferred_ollama_unavailable",
                    trace_id=job_spec.trace_id,
                    job_id=str(job_row.job_id),
                    error_type=type(exc).__name__,
                )
                return TailoringResult(
                    job_id=job_row.job_id,
                    final_state=JobState.RETRY,
                    diffs=(),
                    audits=(),
                    fallback_count=0,
                    total_cost_usd=await self._budget.get_job_tailoring_spend(
                        session, job_row.job_id
                    ),
                )
            logger.error(
                "tailoring_transient_failure",
                trace_id=job_spec.trace_id,
                job_id=str(job_row.job_id),
                error_type=type(exc).__name__,
            )
            updated_job = await retry_or_fail_job(session, job_row.job_id, stage="tailoring_error")
            return TailoringResult(
                job_id=job_row.job_id,
                final_state=JobState(updated_job.state),
                diffs=(),
                audits=(),
                fallback_count=0,
                total_cost_usd=await self._budget.get_job_tailoring_spend(session, job_row.job_id),
            )

        logger.info(
            "tailoring_completed",
            trace_id=job_spec.trace_id,
            job_id=str(job_row.job_id),
            final_state=next_state.value,
            bullet_count=len(diffs),
            fallback_count=len(fallback_ids),
            total_cost_usd=round(total_cost, 6),
        )
        return TailoringResult(
            job_id=job_row.job_id,
            final_state=next_state,
            diffs=tuple(diffs),
            audits=tuple(audits),
            fallback_count=len(fallback_ids),
            total_cost_usd=total_cost,
        )
