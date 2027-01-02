"""Tailscale-only FastAPI lead management and HITL review endpoints."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import AnyHttpUrl, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.db import CandidateFactsRow, JobRow, ResumeProfileRow, TailoringAuditRow
from src.core.logging import get_logger
from src.core.metrics import HUMAN_REVIEW_DWELL_SECONDS
from src.core.schemas.domain import (
    EntailmentAudit,
    GeoEvaluation,
    JobSpec,
    JobState,
    StrictModel,
    TailoredBulletDiff,
)
from src.core.schemas.fixtures import CandidateFacts, MasterResume
from src.execution.screening_guard import format_desired_salary
from src.intelligence.numeric_validator import validate_numeric_consistency
from src.queue.state_machine import is_valid_transition, transition_job_state
from src.synthesis.renderer import ResumeSynthesizer

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/leads", tags=["leads"])

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DEFAULT_MASTER_RESUME_PATH = Path("seed/master_resume.json")
_DEFAULT_CANDIDATE_FACTS_PATH = Path("seed/candidate_facts.json")
_DEFAULT_ARTIFACTS_DIR = Path("artifacts")


class LeadsListResponse(StrictModel):
    """Paginated response for `GET /v1/leads`."""

    items: list[JobSpec]
    total: int = Field(ge=0)


class ManualApplyKit(StrictModel):
    """Personalized copy-paste application kit for `NO_CHANNEL` / manual handoff."""

    apply_url: str
    profile_fields: dict[str, str] = Field(default_factory=dict)
    sensitive_fields: dict[str, str] = Field(default_factory=dict)
    custom_answers: dict[str, str] = Field(default_factory=dict)
    notes: str | None = None


class LeadDiffResponse(StrictModel):
    """Response for `GET /v1/leads/{job_id}/diff`."""

    job: JobSpec
    geo_evaluation: GeoEvaluation | None = None
    diffs: list[TailoredBulletDiff]
    audits: list[EntailmentAudit]
    pdf_page_count: int | None = None
    ats_parse_accuracy: float | None = None
    matched_profile_name: str | None = None
    matched_keywords: list[str] = Field(default_factory=list)
    matched_profile_snapshot: MasterResume | None = None
    manual_apply_kit: ManualApplyKit | None = None


class ApproveLeadRequest(StrictModel):
    """Request body for `POST /v1/leads/{job_id}/approve`."""

    edited_bullets: dict[str, str] | None = None
    approve_sensitive_fields: bool = False
    dwell_seconds: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)


class RejectLeadRequest(StrictModel):
    """Request body for `POST /v1/leads/{job_id}/reject`."""

    reason: str = Field(min_length=1)


class GeoReviewRequest(StrictModel):
    """Request body for `POST /v1/leads/{job_id}/geo-review`."""

    decision: Literal["GEO_APPROVED", "GEO_REJECTED"]
    notes: str | None = None


class SupplyChannelRequest(StrictModel):
    """Request body for `POST /v1/leads/{job_id}/channel`."""

    ats_url: AnyHttpUrl | None = None
    recruiter_email: str | None = None

    @model_validator(mode="after")
    def _validate_channel_input(self) -> SupplyChannelRequest:
        if self.ats_url is None and (
            self.recruiter_email is None or not self.recruiter_email.strip()
        ):
            raise ValueError("Either ats_url or recruiter_email must be provided")
        if self.recruiter_email is not None:
            cleaned = self.recruiter_email.strip()
            if not _EMAIL_PATTERN.match(cleaned):
                raise ValueError("recruiter_email must be a valid email address")
            self.recruiter_email = cleaned.lower()
        return self


class ScreeningAnswerRequest(StrictModel):
    """Request body for `POST /v1/leads/{job_id}/screening-answer`."""

    question_key: str = Field(min_length=1)
    answer: str = Field(min_length=1)
    persist_to_facts: bool = False


class ReconcileLeadRequest(StrictModel):
    """Request body for `POST /v1/leads/{job_id}/reconcile`."""

    target_state: Literal["SUBMITTED", "CONFIRMED", "FAILED"]
    confirmation_id: str | None = None
    notes: str | None = None


class ResolveNoChannelRequest(StrictModel):
    """Request body for `POST /v1/leads/resolve-no-channel`."""

    job_id: UUID | None = None
    batch_size: int = Field(default=10, ge=1, le=50)


class ResolveNoChannelResponse(StrictModel):
    """Response body for `POST /v1/leads/resolve-no-channel`."""

    checked: int = Field(ge=0)
    resolved_ats: int = Field(ge=0)
    resolved_email: int = Field(ge=0)
    still_no_channel: int = Field(ge=0)


def _job_row_to_spec(row: JobRow) -> JobSpec:
    return JobSpec.model_validate(
        {
            "job_id": row.job_id,
            "source_tier": row.source_tier,
            "connector": row.connector,
            "canonical_url": row.canonical_url,
            "ats_req_id": row.ats_req_id,
            "company_name": row.company_name,
            "employer_entity": row.employer_entity,
            "role_title": row.role_title,
            "raw_description_sanitized": row.raw_description_sanitized,
            "recipient_email": row.recipient_email,
            "ats_platform": row.ats_platform,
            "channel_checked_at": row.channel_checked_at,
            "matched_profile_id": row.matched_profile_id,
            "matched_keywords": list(row.matched_keywords or []),
            "state": row.state,
            "missing_question": row.missing_question,
            "discovered_at": row.discovered_at,
            "trace_id": row.trace_id,
        }
    )


def _get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    return sf


async def _load_tenant_custom_screening_answers(
    session: AsyncSession,
    user_id: UUID,
) -> dict[str, str]:
    row = (
        await session.execute(select(CandidateFactsRow).where(CandidateFactsRow.user_id == user_id))
    ).scalar_one_or_none()
    if row is None or not isinstance(row.low_stakes_facts, dict):
        return {}
    raw = row.low_stakes_facts.get("custom_screening_answers")
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


async def _upsert_tenant_custom_screening_answer(
    session: AsyncSession,
    user_id: UUID,
    question_key: str,
    answer: str,
) -> None:
    now = datetime.now(UTC)
    await session.execute(
        pg_insert(CandidateFactsRow)
        .values(user_id=user_id, low_stakes_facts={}, key_version=1, updated_at=now)
        .on_conflict_do_nothing(index_elements=[CandidateFactsRow.user_id])
    )
    row = (
        await session.execute(
            select(CandidateFactsRow).where(CandidateFactsRow.user_id == user_id).with_for_update()
        )
    ).scalar_one()
    low_stakes = dict(row.low_stakes_facts) if isinstance(row.low_stakes_facts, dict) else {}
    existing_custom = low_stakes.get("custom_screening_answers")
    custom = dict(existing_custom) if isinstance(existing_custom, dict) else {}
    custom[question_key] = answer
    low_stakes["custom_screening_answers"] = custom
    row.low_stakes_facts = low_stakes
    row.updated_at = now


async def _resolve_resume_for_job(
    session: AsyncSession,
    request: Request,
    job: JobRow,
) -> MasterResume:
    if job.matched_profile_snapshot is not None:
        return MasterResume.model_validate(job.matched_profile_snapshot)
    if job.matched_profile_id is not None:
        profile = (
            await session.execute(
                select(ResumeProfileRow).where(
                    ResumeProfileRow.profile_id == job.matched_profile_id
                )
            )
        ).scalar_one_or_none()
        if profile is not None:
            return MasterResume.model_validate(profile.resume_json)
    resume_path: Path = getattr(
        request.app.state, "master_resume_path", _DEFAULT_MASTER_RESUME_PATH
    )
    if not resume_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Master resume fixture not found; cannot regenerate revised PDF",
        )
    return MasterResume.model_validate_json(resume_path.read_text(encoding="utf-8"))


async def _rerender_pdf_for_job(
    session: AsyncSession,
    request: Request,
    job: JobRow,
    audits: list[TailoringAuditRow],
) -> None:
    synthesizer: ResumeSynthesizer | None = getattr(request.app.state, "resume_synthesizer", None)
    if synthesizer is None:
        synthesizer = ResumeSynthesizer()

    resume = await _resolve_resume_for_job(session, request, job)
    diffs = [
        TailoredBulletDiff(
            bullet_id=a.bullet_id,
            original_text=a.original_text,
            tailored_text=a.tailored_text,
            entailment_verdict=a.entailment_verdict,  # type: ignore[arg-type]
            relevance_score=float(a.relevance_score),
        )
        for a in audits
    ]
    artifacts_dir: Path = getattr(request.app.state, "artifacts_dir", _DEFAULT_ARTIFACTS_DIR)
    if job.pdf_path:
        existing_pdf = Path(job.pdf_path)
        base_dir = (
            existing_pdf.parent
            if existing_pdf.is_absolute()
            else (artifacts_dir / existing_pdf).parent
        )
    else:
        base_dir = artifacts_dir / str(job.job_id)
    output_path = base_dir / f"{job.job_id}-{uuid4().hex[:8]}.pdf"
    tmp_output_path = output_path.with_name(f".{output_path.name}.tmp")

    try:
        rendered = await synthesizer.synthesize(
            resume=resume,
            diffs=diffs,
            output_path=tmp_output_path,
            job_id=job.job_id,
            trace_id=job.trace_id,
        )
        os.replace(tmp_output_path, output_path)
    except (ImportError, OSError) as exc:
        if tmp_output_path.exists():
            tmp_output_path.unlink(missing_ok=True)
        logger.error(
            "pdf_rerender_failed",
            job_id=str(job.job_id),
            error_type=type(exc).__name__,
            stage="hitl_approve",
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to regenerate revised PDF: {type(exc).__name__}",
        ) from exc

    resolved_artifacts = artifacts_dir.resolve()
    resolved_output = output_path.resolve()
    existing_pdf_path = job.pdf_path
    should_store_relative = (
        existing_pdf_path is not None
        and bool(existing_pdf_path)
        and not Path(existing_pdf_path).is_absolute()
    ) or (not existing_pdf_path and not artifacts_dir.is_absolute())
    if should_store_relative and resolved_output.is_relative_to(resolved_artifacts):
        job.pdf_path = resolved_output.relative_to(resolved_artifacts).as_posix()
    else:
        job.pdf_path = str(output_path)
    job.pdf_page_count = rendered.page_count


@router.get("", response_model=LeadsListResponse)
async def list_leads(
    request: Request,
    state: JobState | None = None,
    channel: Literal["playwright_ats", "resend_email"] | None = None,
    archetype: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> LeadsListResponse:
    """List job leads with optional `state`, `channel`, and `archetype` filters."""
    sf = _get_session_factory(request)
    async with sf() as session:
        filters: list[Any] = [JobRow.user_id == tenant.user_id]
        if state is not None:
            filters.append(JobRow.state == state.value)
        if channel is not None:
            filters.append(JobRow.channel == channel)
        if archetype is not None and archetype.strip():
            filters.append(JobRow.archetype == archetype.strip())

        count_stmt = select(func.count()).select_from(JobRow).where(*filters)
        total = (await session.execute(count_stmt)).scalar_one()

        items_stmt = (
            select(JobRow)
            .where(*filters)
            .order_by(JobRow.discovered_at.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = list((await session.execute(items_stmt)).scalars().all())
        return LeadsListResponse(
            items=[_job_row_to_spec(row) for row in rows],
            total=total,
        )


def _build_manual_apply_kit(
    request: Request,
    job: JobRow,
    matched_snapshot: MasterResume | None,
    *,
    tenant_custom_answers: Mapping[str, str] | None = None,
) -> ManualApplyKit | None:
    """Build personalized copy-paste details for `NO_CHANNEL`, `CAPTCHA_PAUSED`, and `PAUSED_QUESTION`."""
    if job.state not in {
        JobState.NO_CHANNEL.value,
        JobState.CAPTCHA_PAUSED.value,
        JobState.PAUSED_QUESTION.value,
    }:
        return None

    apply_url = job.handoff_url or job.canonical_url
    if (
        not job.handoff_url
        and job.reconcile_notes
        and job.reconcile_notes.startswith("offsite_redirect: ")
    ):
        apply_url = job.reconcile_notes.removeprefix("offsite_redirect: ").strip() or apply_url

    profile_fields: dict[str, str] = {}
    if matched_snapshot is not None:
        prof = matched_snapshot.profile
        profile_fields.update(
            {
                "full_name": prof.full_name,
                "email": prof.email,
                "phone": prof.phone,
                "location": prof.location,
                "timezone": prof.timezone,
                "linkedin_url": prof.linkedin_url,
                "github_url": prof.github_url,
            }
        )

    sensitive_fields: dict[str, str] = {}
    custom_answers: dict[str, str] = {}
    facts_path: Path = getattr(
        request.app.state, "candidate_facts_path", _DEFAULT_CANDIDATE_FACTS_PATH
    )
    if facts_path.is_file():
        try:
            facts = CandidateFacts.model_validate_json(facts_path.read_text(encoding="utf-8"))
            low = facts.low_stakes_autofill
            profile_fields.setdefault("full_name", low.full_name)
            profile_fields.setdefault("location", low.location)
            profile_fields.setdefault("timezone", low.timezone)
            profile_fields.setdefault("linkedin_url", low.linkedin_url)
            profile_fields.setdefault("github_url", low.github_url)
            sens = facts.human_gated_sensitive_fields
            sensitive_fields = {
                "desired_salary": format_desired_salary(sens.desired_salary_range),
                "visa_sponsorship_required": "yes" if sens.visa_sponsorship_required else "no",
                "notice_period_days": str(sens.notice_period.days),
                "willingness_to_relocate": (
                    "yes"
                    if sens.willingness_to_relocate.open_to_relocation_with_sponsorship
                    else "no"
                ),
            }
        except Exception:
            pass

    if tenant_custom_answers:
        for k, v in tenant_custom_answers.items():
            custom_answers[str(k)] = str(v)

    if isinstance(job.screening_answers_override, dict):
        for k, v in job.screening_answers_override.items():
            custom_answers[str(k)] = str(v)

    return ManualApplyKit(
        apply_url=apply_url,
        profile_fields=profile_fields,
        sensitive_fields=sensitive_fields,
        custom_answers=custom_answers,
        notes=job.reconcile_notes,
    )


@router.get("/{job_id}/diff", response_model=LeadDiffResponse)
async def get_lead_diff(
    request: Request,
    job_id: UUID,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> LeadDiffResponse:
    """Return per-bullet diffs, GeoEvaluation, EntailmentAudits, and PDF metadata."""
    sf = _get_session_factory(request)
    async with sf() as session:
        job = (
            await session.execute(
                select(JobRow).where(
                    JobRow.job_id == job_id,
                    JobRow.user_id == tenant.user_id,
                )
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        audit_rows = list(
            (
                await session.execute(
                    select(TailoringAuditRow)
                    .where(
                        TailoringAuditRow.job_id == job_id,
                        TailoringAuditRow.user_id == tenant.user_id,
                    )
                    .order_by(TailoringAuditRow.created_at.asc(), TailoringAuditRow.bullet_id.asc())
                )
            )
            .scalars()
            .all()
        )

        geo_eval = (
            GeoEvaluation.model_validate(job.geo_evaluation)
            if job.geo_evaluation is not None
            else None
        )
        diffs = [
            TailoredBulletDiff(
                bullet_id=a.bullet_id,
                original_text=a.original_text,
                tailored_text=a.tailored_text,
                entailment_verdict=a.entailment_verdict,  # type: ignore[arg-type]
                relevance_score=float(a.relevance_score),
            )
            for a in audit_rows
        ]
        audits = [
            EntailmentAudit(
                verdict=a.entailment_verdict,  # type: ignore[arg-type]
                claim_text=a.tailored_text,
                source_bullet_id=a.bullet_id,
                numeric_check_passed=bool(a.numeric_check_passed),
                retry_count=int(a.retry_count),
            )
            for a in audit_rows
        ]
        matched_profile_name: str | None = None
        if job.matched_profile_id is not None:
            matched_profile_name = (
                await session.execute(
                    select(ResumeProfileRow.name).where(
                        ResumeProfileRow.profile_id == job.matched_profile_id,
                        ResumeProfileRow.user_id == tenant.user_id,
                    )
                )
            ).scalar_one_or_none()

        matched_snapshot = (
            MasterResume.model_validate(job.matched_profile_snapshot)
            if job.matched_profile_snapshot is not None
            else None
        )
        tenant_custom_answers = await _load_tenant_custom_screening_answers(session, tenant.user_id)
        manual_kit = _build_manual_apply_kit(
            request,
            job,
            matched_snapshot,
            tenant_custom_answers=tenant_custom_answers,
        )

        return LeadDiffResponse(
            job=_job_row_to_spec(job),
            geo_evaluation=geo_eval,
            diffs=diffs,
            audits=audits,
            pdf_page_count=job.pdf_page_count,
            ats_parse_accuracy=job.ats_parse_accuracy,
            matched_profile_name=matched_profile_name,
            matched_keywords=list(job.matched_keywords or []),
            matched_profile_snapshot=matched_snapshot,
            manual_apply_kit=manual_kit,
        )


@router.get("/{job_id}/pdf")
async def get_lead_pdf(
    request: Request,
    job_id: UUID,
    download: bool = False,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> FileResponse:
    """Serve the rendered tailored PDF artifact for a lead safely."""
    sf = _get_session_factory(request)
    async with sf() as session:
        job = (
            await session.execute(
                select(JobRow).where(
                    JobRow.job_id == job_id,
                    JobRow.user_id == tenant.user_id,
                )
            )
        ).scalar_one_or_none()
        if job is None or not job.pdf_path:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Tailored PDF not found for lead",
            )

        artifacts_dir = getattr(
            request.app.state, "artifacts_dir", _DEFAULT_ARTIFACTS_DIR
        ).resolve()
        raw_pdf = Path(job.pdf_path)
        candidate = (raw_pdf if raw_pdf.is_absolute() else (artifacts_dir / raw_pdf)).resolve()
        if not candidate.is_relative_to(artifacts_dir):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid PDF artifact path",
            )
        if not candidate.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Tailored PDF file missing on disk",
            )
        disposition = "attachment" if download else "inline"
        return FileResponse(
            path=candidate,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'{disposition}; filename="resume.pdf"',
                "X-Content-Type-Options": "nosniff",
            },
        )


@router.post("/{job_id}/approve", response_model=JobSpec)
async def approve_lead(
    request: Request,
    job_id: UUID,
    body: ApproveLeadRequest,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> JobSpec:
    """Approve an `AWAITING_APPROVAL` lead, re-validating edits and re-rendering PDF."""
    sf = _get_session_factory(request)
    async with sf() as session, session.begin():
        job = (
            await session.execute(
                select(JobRow)
                .where(JobRow.job_id == job_id, JobRow.user_id == tenant.user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        if job.state != JobState.AWAITING_APPROVAL.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Lead must be in AWAITING_APPROVAL state, found {job.state}",
            )
        if job.channel not in {"playwright_ats", "resend_email"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Lead has no valid execution channel configured",
            )

        if body.edited_bullets:
            audits = list(
                (
                    await session.execute(
                        select(TailoringAuditRow)
                        .where(
                            TailoringAuditRow.job_id == job_id,
                            TailoringAuditRow.user_id == tenant.user_id,
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            audit_by_bullet = {a.bullet_id: a for a in audits}
            now = datetime.now(UTC)
            for bullet_id, new_text in body.edited_bullets.items():
                audit = audit_by_bullet.get(bullet_id)
                if audit is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Bullet {bullet_id} not found for lead {job_id}",
                    )
                numeric_res = validate_numeric_consistency(audit.original_text, new_text)
                if not numeric_res.passed:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Numeric consistency check failed for {bullet_id}: {numeric_res.reason}",
                    )
                audit.tailored_text = new_text
                audit.entailment_verdict = "ENTAILED"
                audit.numeric_check_passed = True
                audit.fallback_to_master = False
                audit.updated_at = now

            await _rerender_pdf_for_job(session, request, job, audits)
        elif job.channel == "playwright_ats" and not (job.pdf_path and job.pdf_path.strip()):
            audits = list(
                (
                    await session.execute(
                        select(TailoringAuditRow)
                        .where(
                            TailoringAuditRow.job_id == job_id,
                            TailoringAuditRow.user_id == tenant.user_id,
                        )
                        .order_by(
                            TailoringAuditRow.created_at.asc(),
                            TailoringAuditRow.bullet_id.asc(),
                        )
                    )
                )
                .scalars()
                .all()
            )
            await _rerender_pdf_for_job(session, request, job, audits)

        job.approve_sensitive_fields = body.approve_sensitive_fields
        job.approved_at = datetime.now(UTC)
        if body.dwell_seconds is not None:
            job.dwell_seconds = body.dwell_seconds
            HUMAN_REVIEW_DWELL_SECONDS.observe(body.dwell_seconds)
            if body.dwell_seconds < 10.0:
                logger.warning(
                    "hitl_fast_approval_rubber_stamp_risk",
                    job_id=str(job_id),
                    trace_id=job.trace_id,
                    dwell_seconds=body.dwell_seconds,
                    stage="hitl_approve",
                )

        target_state = JobState.VERIFIED if job.channel == "playwright_ats" else JobState.SENDING
        updated = await transition_job_state(
            session,
            job_id,
            target_state,
            stage="hitl_approve",
            clear_lease=True,
        )
        return _job_row_to_spec(updated)


@router.post("/{job_id}/reject", response_model=JobSpec)
async def reject_lead(
    request: Request,
    job_id: UUID,
    body: RejectLeadRequest,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> JobSpec:
    """Human rejection to `GEO_REJECTED` (geo-stage) or `EXPIRED` (never `FAILED`)."""
    sf = _get_session_factory(request)
    async with sf() as session, session.begin():
        job = (
            await session.execute(
                select(JobRow)
                .where(JobRow.job_id == job_id, JobRow.user_id == tenant.user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        current_state = JobState(job.state)
        target_state = (
            JobState.GEO_REJECTED
            if current_state in {JobState.LIVE_VERIFIED, JobState.GEO_REVIEW}
            else JobState.EXPIRED
        )
        if not is_valid_transition(current_state, target_state):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot reject lead in state {current_state.value}",
            )

        updated = await transition_job_state(
            session,
            job_id,
            target_state,
            stage="hitl_reject",
            clear_lease=True,
            human_reject_reason=body.reason,
        )
        return _job_row_to_spec(updated)


@router.post("/{job_id}/geo-review", response_model=JobSpec)
async def adjudicate_geo_review(
    request: Request,
    job_id: UUID,
    body: GeoReviewRequest,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> JobSpec:
    """Adjudicate a `GEO_REVIEW` lead to `GEO_APPROVED` or `GEO_REJECTED`."""
    sf = _get_session_factory(request)
    async with sf() as session, session.begin():
        job = (
            await session.execute(
                select(JobRow)
                .where(JobRow.job_id == job_id, JobRow.user_id == tenant.user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        if job.state != JobState.GEO_REVIEW.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Lead must be in GEO_REVIEW state, found {job.state}",
            )

        target_state = JobState(body.decision)
        updated = await transition_job_state(
            session,
            job_id,
            target_state,
            stage="hitl_geo_review",
            clear_lease=True,
            human_reject_reason=body.notes if target_state == JobState.GEO_REJECTED else None,
        )
        return _job_row_to_spec(updated)


@router.post("/{job_id}/channel", response_model=JobSpec)
async def supply_lead_channel(
    request: Request,
    job_id: UUID,
    body: SupplyChannelRequest,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> JobSpec:
    """Supply manual ATS URL or recruiter email for a `NO_CHANNEL` lead."""
    sf = _get_session_factory(request)
    async with sf() as session, session.begin():
        job = (
            await session.execute(
                select(JobRow)
                .where(JobRow.job_id == job_id, JobRow.user_id == tenant.user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        if job.state != JobState.NO_CHANNEL.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Lead must be in NO_CHANNEL state, found {job.state}",
            )

        if body.ats_url is not None:
            job.canonical_url = str(body.ats_url)
            resolved_channel = "playwright_ats"
        else:
            assert body.recruiter_email is not None
            job.recipient_email = body.recruiter_email
            resolved_channel = "resend_email"

        job.approved_at = None
        updated = await transition_job_state(
            session,
            job_id,
            JobState.AWAITING_APPROVAL,
            stage="hitl_channel_supply",
            clear_lease=True,
            channel=resolved_channel,
        )
        return _job_row_to_spec(updated)


@router.post("/{job_id}/screening-answer", response_model=JobSpec)
async def supply_screening_answer(
    request: Request,
    job_id: UUID,
    body: ScreeningAnswerRequest,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> JobSpec:
    """Record a missing screening answer for a `PAUSED_QUESTION` lead."""
    sf = _get_session_factory(request)
    submitted_key = body.question_key
    if not submitted_key.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="question_key must not be blank",
        )
    async with sf() as session, session.begin():
        job = (
            await session.execute(
                select(JobRow)
                .where(JobRow.job_id == job_id, JobRow.user_id == tenant.user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        existing_override = dict(job.screening_answers_override or {})
        is_facts_retry = (
            job.state == JobState.AWAITING_APPROVAL.value
            and body.persist_to_facts
            and existing_override.get(submitted_key) == body.answer
        )
        if is_facts_retry:
            await _upsert_tenant_custom_screening_answer(
                session, tenant.user_id, submitted_key, body.answer
            )
            spec = _job_row_to_spec(job)
        else:
            if job.state != JobState.PAUSED_QUESTION.value:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Lead must be in PAUSED_QUESTION state, found {job.state}",
                )

            if job.missing_question and submitted_key != job.missing_question:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"question_key must match paused missing_question '{job.missing_question}'",
                )

            existing_override[submitted_key] = body.answer
            job.screening_answers_override = existing_override
            job.missing_question = None
            job.approved_at = None
            if body.persist_to_facts:
                await _upsert_tenant_custom_screening_answer(
                    session, tenant.user_id, submitted_key, body.answer
                )
            updated = await transition_job_state(
                session,
                job_id,
                JobState.AWAITING_APPROVAL,
                stage="hitl_screening_answer",
                clear_lease=True,
            )
            spec = _job_row_to_spec(updated)

    return spec


@router.post("/{job_id}/reconcile", response_model=JobSpec)
async def reconcile_lead(
    request: Request,
    job_id: UUID,
    body: ReconcileLeadRequest,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> JobSpec:
    """Reconcile `SUBMIT_UNKNOWN`, `CAPTCHA_PAUSED`, or `NO_CHANNEL` lead to `SUBMITTED`, `CONFIRMED`, or `FAILED`."""
    sf = _get_session_factory(request)
    async with sf() as session, session.begin():
        job = (
            await session.execute(
                select(JobRow)
                .where(JobRow.job_id == job_id, JobRow.user_id == tenant.user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

        if job.state == JobState.SUBMITTING.value:
            workers = getattr(request.app.state, "workers", [])
            has_active_workers = any(getattr(w, "is_running", True) for w in workers)
            lease_active = job.lease_expires_at is not None and job.lease_expires_at > datetime.now(
                UTC
            )
            if has_active_workers and lease_active:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot reconcile active SUBMITTING lead while workers are running and lease is unexpired",
                )
            await transition_job_state(
                session,
                job.job_id,
                JobState.SUBMIT_UNKNOWN,
                stage="hitl_reconcile_restore_recovery",
                clear_lease=True,
            )
        elif job.state not in {
            JobState.SUBMIT_UNKNOWN.value,
            JobState.CAPTCHA_PAUSED.value,
            JobState.NO_CHANNEL.value,
        }:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Lead must be in SUBMIT_UNKNOWN, CAPTCHA_PAUSED, or NO_CHANNEL state, "
                    f"found {job.state}"
                ),
            )

        if (
            job.state == JobState.NO_CHANNEL.value
            and job.channel is None
            and body.target_state in {"SUBMITTED", "CONFIRMED"}
        ):
            job.channel = "manual_external"

        if body.confirmation_id is not None:
            job.confirmation_id = body.confirmation_id
        if body.notes is not None:
            job.reconcile_notes = body.notes

        target_state = JobState(body.target_state)
        updated = await transition_job_state(
            session,
            job_id,
            target_state,
            stage="hitl_reconcile",
            clear_lease=True,
        )
        return _job_row_to_spec(updated)


@router.post("/resolve-no-channel", response_model=ResolveNoChannelResponse)
async def resolve_no_channel_leads(
    request: Request,
    body: ResolveNoChannelRequest | None = None,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResolveNoChannelResponse:
    """Trigger an on-demand `ChannelResolver` sweep over `NO_CHANNEL` leads."""
    from src.core.budget import BudgetGovernor
    from src.core.config import get_settings
    from src.execution.ats_rpc_client import AtsRpcClient
    from src.ingestion.tier_b_search import TierBSearchClient
    from src.intelligence.channel_resolver import ChannelResolver
    from src.worker import sweep_no_channel_backlog

    req = body or ResolveNoChannelRequest()
    sf = _get_session_factory(request)
    resolver: ChannelResolver | None = getattr(request.app.state, "channel_resolver", None)
    if resolver is None:
        settings = getattr(request.app.state, "settings", None) or get_settings()
        resolver = ChannelResolver(
            settings=settings,
            render_client=AtsRpcClient(settings=settings),
            search_client=TierBSearchClient(
                settings=settings,
                budget_governor=BudgetGovernor(settings),
            ),
        )

    async with sf() as session, session.begin():
        if req.job_id is not None:
            owned = (
                await session.execute(
                    select(JobRow.job_id).where(
                        JobRow.job_id == req.job_id,
                        JobRow.user_id == tenant.user_id,
                    )
                )
            ).scalar_one_or_none()
            if owned is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")
        counts = await sweep_no_channel_backlog(
            session,
            channel_resolver=resolver,
            batch_size=req.batch_size,
            job_id=req.job_id,
            user_id=tenant.user_id,
        )
    return ResolveNoChannelResponse(**counts)
