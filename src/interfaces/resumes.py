"""Tailscale-only FastAPI endpoints for multi-resume profile management."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from pydantic import Field
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.config import Settings, get_settings
from src.core.db import AppliedLedgerRow, JobRow, ResumeProfileRow
from src.core.llm_router import LiteLLMRouter
from src.core.logging import get_logger
from src.core.schemas.domain import StrictModel
from src.core.schemas.fixtures import (
    MasterResume,
    ResumeProfileSpec,
    ResumeProfileSummary,
    ResumeProfileUpdate,
)
from src.intelligence.numeric_validator import extract_bullet_metrics
from src.intelligence.prefilter import Embedder
from src.intelligence.resume_parser import (
    MAX_RESUME_UPLOAD_BYTES,
    ResumeParseQuotaError,
    ResumeUploadValidationError,
    check_candidate_facts_consistency,
    compute_profile_embedding,
    generate_entailed_keywords,
    parse_uploaded_resume,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/resumes", tags=["resumes"])

MAX_ACTIVE_RESUME_PROFILES = 5


def _tenant_resume_cap_lock_key(user_id: UUID) -> int:
    """Derive a deterministic signed 64-bit advisory lock key per tenant."""
    digest = hashlib.sha256(f"resume_cap:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


class ResumesListResponse(StrictModel):
    """Response for `GET /v1/resumes`."""

    items: list[ResumeProfileSummary]
    total: int = Field(ge=0)
    max_profiles: int = Field(default=MAX_ACTIVE_RESUME_PROFILES, ge=1)


class ResumeProfileDetail(StrictModel):
    """Detailed profile response including parsed `MasterResume` and validation warnings."""

    profile: ResumeProfileSpec
    warnings: list[str] = Field(default_factory=list)


class KeywordsRegenerateRequest(StrictModel):
    """Optional request body for `POST /v1/resumes/{profile_id}/keywords`."""

    keywords: list[str] | None = None
    auto_generate: bool = True


class DeleteResumeResponse(StrictModel):
    """Response for `DELETE /v1/resumes/{profile_id}`."""

    profile_id: UUID
    action: Literal["archived", "deleted"]


def _get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    return sf


def _get_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def _validate_and_normalize_name(raw_name: str) -> str:
    trimmed = raw_name.strip()
    if not trimmed or len(trimmed) > 120:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Profile name must be between 1 and 120 non-whitespace characters",
        )
    return trimmed


def _parse_keywords_form(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return []
    stripped = raw.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in stripped.split(",") if part.strip()]


def _row_to_spec(row: ResumeProfileRow) -> ResumeProfileSpec:
    return ResumeProfileSpec(
        profile_id=row.profile_id,
        name=row.name,
        version=int(row.version),
        keywords=[str(k) for k in (row.keywords or [])],
        resume_json=MasterResume.model_validate(row.resume_json),
        is_active=bool(row.is_active),
        is_confirmed=bool(row.is_confirmed),
        archived_at=row.archived_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _row_to_summary(
    row: ResumeProfileRow, *, facts_path: Path | None = None
) -> ResumeProfileSummary:
    resume = MasterResume.model_validate(row.resume_json)
    bullet_count = sum(len(role.bullets) for role in resume.roles)
    warnings = check_candidate_facts_consistency(resume, facts_path=facts_path)
    return ResumeProfileSummary(
        profile_id=row.profile_id,
        name=row.name,
        version=int(row.version),
        keywords=[str(k) for k in (row.keywords or [])],
        is_active=bool(row.is_active),
        is_confirmed=bool(row.is_confirmed),
        bullet_count=bullet_count,
        role_count=len(resume.roles),
        has_embedding_1536=row.embedding_1536 is not None,
        has_embedding_768=row.embedding_768 is not None,
        warnings=warnings,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _read_upload_bounded(file: UploadFile) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 256)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESUME_UPLOAD_BYTES:
            raise ResumeUploadValidationError(
                f"Uploaded file exceeds maximum allowed size of {MAX_RESUME_UPLOAD_BYTES} bytes"
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("", response_model=ResumesListResponse)
async def list_resumes(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResumesListResponse:
    """List all non-archived resume profiles for the authenticated tenant (max 5)."""
    sf = _get_session_factory(request)
    facts_path: Path | None = getattr(request.app.state, "candidate_facts_path", None)
    async with sf() as session:
        stmt = (
            select(ResumeProfileRow)
            .where(
                ResumeProfileRow.user_id == tenant.user_id,
                ResumeProfileRow.archived_at.is_(None),
            )
            .order_by(ResumeProfileRow.created_at.asc())
        )
        rows = list((await session.execute(stmt)).scalars().all())
        return ResumesListResponse(
            items=[_row_to_summary(row, facts_path=facts_path) for row in rows],
            total=len(rows),
            max_profiles=MAX_ACTIVE_RESUME_PROFILES,
        )


@router.get("/{profile_id}", response_model=ResumeProfileDetail)
async def get_resume_detail(
    request: Request,
    profile_id: UUID,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResumeProfileDetail:
    """Return full parsed `MasterResume` and validation warnings for a profile."""
    sf = _get_session_factory(request)
    facts_path: Path | None = getattr(request.app.state, "candidate_facts_path", None)
    async with sf() as session:
        row = (
            await session.execute(
                select(ResumeProfileRow).where(
                    ResumeProfileRow.profile_id == profile_id,
                    ResumeProfileRow.user_id == tenant.user_id,
                    ResumeProfileRow.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Resume profile not found"
            )
        spec = _row_to_spec(row)
        warnings = check_candidate_facts_consistency(spec.resume_json, facts_path=facts_path)
        return ResumeProfileDetail(profile=spec, warnings=warnings)


@router.post("", response_model=ResumeProfileDetail, status_code=status.HTTP_201_CREATED)
async def create_resume(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    name: Annotated[str, Form(..., min_length=1, max_length=120)],
    keywords: Annotated[str, Form()] = "",
    auto_generate_keywords: Annotated[bool, Form()] = True,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResumeProfileDetail:
    """Upload a new resume profile (`.pdf`/`.docx`/`.txt`/`.json`, <= 5 MB; max 5 active)."""
    sf = _get_session_factory(request)
    cfg = _get_settings(request)
    trace_id: str | None = getattr(request.state, "trace_id", None)
    facts_path: Path | None = getattr(request.app.state, "candidate_facts_path", None)
    llm_router: LiteLLMRouter | None = getattr(request.app.state, "llm_router", None)
    embedder: Embedder | None = getattr(request.app.state, "profile_embedder", None)

    normalized_name = _validate_and_normalize_name(name)
    try:
        data = await _read_upload_bounded(file)
    except ResumeUploadValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    profile_id = uuid4()
    manual_kws = _parse_keywords_form(keywords)

    async with sf() as session, session.begin():
        dialect_name = getattr(getattr(session.bind, "dialect", None), "name", None)
        if dialect_name != "sqlite":
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _tenant_resume_cap_lock_key(tenant.user_id)},
            )

        active_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(ResumeProfileRow)
                    .where(
                        ResumeProfileRow.user_id == tenant.user_id,
                        ResumeProfileRow.archived_at.is_(None),
                    )
                )
            ).scalar_one()
        )
        if active_count >= MAX_ACTIVE_RESUME_PROFILES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Maximum of {MAX_ACTIVE_RESUME_PROFILES} active resume profiles reached",
            )

        try:
            parsed = await parse_uploaded_resume(
                session,
                profile_id=profile_id,
                filename=file.filename or "resume.txt",
                data=data,
                manual_keywords=manual_kws,
                auto_generate_keywords=auto_generate_keywords,
                llm_router=llm_router,
                settings=cfg,
                facts_path=facts_path,
                trace_id=trace_id,
            )
        except ResumeUploadValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except ResumeParseQuotaError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
            ) from exc

        emb_attr, emb_vec = await compute_profile_embedding(
            session,
            name=normalized_name,
            keywords=parsed.keywords,
            resume=parsed.resume,
            embedder=embedder,
            settings=cfg,
            trace_id=trace_id,
        )

        now = datetime.now(UTC)
        row = ResumeProfileRow(
            profile_id=profile_id,
            user_id=tenant.user_id,
            name=normalized_name,
            version=1,
            keywords=parsed.keywords,
            resume_json=parsed.resume.model_dump(mode="json"),
            is_active=True,
            is_confirmed=parsed.is_confirmed,
            archived_at=None,
            created_at=now,
            updated_at=now,
        )
        if emb_vec is not None:
            setattr(row, emb_attr, emb_vec)
        session.add(row)
        await session.flush()

        return ResumeProfileDetail(profile=_row_to_spec(row), warnings=parsed.warnings)


@router.put("/{profile_id}", response_model=ResumeProfileDetail)
async def replace_resume(
    request: Request,
    profile_id: UUID,
    file: Annotated[UploadFile, File(...)],
    name: Annotated[str | None, Form()] = None,
    keywords: Annotated[str | None, Form()] = None,
    auto_generate_keywords: Annotated[bool, Form()] = True,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResumeProfileDetail:
    """Replace an existing resume profile in-place with a newly uploaded file."""
    sf = _get_session_factory(request)
    cfg = _get_settings(request)
    trace_id: str | None = getattr(request.state, "trace_id", None)
    facts_path: Path | None = getattr(request.app.state, "candidate_facts_path", None)
    llm_router: LiteLLMRouter | None = getattr(request.app.state, "llm_router", None)
    embedder: Embedder | None = getattr(request.app.state, "profile_embedder", None)

    normalized_name = _validate_and_normalize_name(name) if name is not None else None
    try:
        data = await _read_upload_bounded(file)
    except ResumeUploadValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    async with sf() as session, session.begin():
        row = (
            await session.execute(
                select(ResumeProfileRow)
                .where(
                    ResumeProfileRow.profile_id == profile_id,
                    ResumeProfileRow.user_id == tenant.user_id,
                    ResumeProfileRow.archived_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Resume profile not found"
            )

        manual_kws = (
            _parse_keywords_form(keywords)
            if keywords is not None
            else [str(k) for k in (row.keywords or [])]
        )
        try:
            parsed = await parse_uploaded_resume(
                session,
                profile_id=profile_id,
                filename=file.filename or "resume.txt",
                data=data,
                manual_keywords=manual_kws,
                auto_generate_keywords=auto_generate_keywords,
                llm_router=llm_router,
                settings=cfg,
                facts_path=facts_path,
                trace_id=trace_id,
            )
        except ResumeUploadValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except ResumeParseQuotaError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
            ) from exc

        next_name = normalized_name if normalized_name is not None else row.name
        emb_attr, emb_vec = await compute_profile_embedding(
            session,
            name=next_name,
            keywords=parsed.keywords,
            resume=parsed.resume,
            embedder=embedder,
            settings=cfg,
            trace_id=trace_id,
        )

        row.name = next_name
        row.version = int(row.version) + 1
        row.keywords = parsed.keywords
        row.resume_json = parsed.resume.model_dump(mode="json")
        row.is_confirmed = parsed.is_confirmed
        row.updated_at = datetime.now(UTC)
        row.embedding_1536 = None
        row.embedding_768 = None
        if emb_vec is not None:
            setattr(row, emb_attr, emb_vec)
        await session.flush()

        return ResumeProfileDetail(profile=_row_to_spec(row), warnings=parsed.warnings)


@router.post("/{profile_id}/keywords", response_model=ResumeProfileSummary)
async def regenerate_resume_keywords(
    request: Request,
    profile_id: UUID,
    body: KeywordsRegenerateRequest | None = None,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResumeProfileSummary:
    """Regenerate or update entailed keywords and re-compute active profile embedding."""
    sf = _get_session_factory(request)
    cfg = _get_settings(request)
    trace_id: str | None = getattr(request.state, "trace_id", None)
    facts_path: Path | None = getattr(request.app.state, "candidate_facts_path", None)
    llm_router: LiteLLMRouter | None = getattr(request.app.state, "llm_router", None)
    embedder: Embedder | None = getattr(request.app.state, "profile_embedder", None)

    req_body = body or KeywordsRegenerateRequest()
    async with sf() as session, session.begin():
        row = (
            await session.execute(
                select(ResumeProfileRow)
                .where(
                    ResumeProfileRow.profile_id == profile_id,
                    ResumeProfileRow.user_id == tenant.user_id,
                    ResumeProfileRow.archived_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Resume profile not found"
            )

        resume = MasterResume.model_validate(row.resume_json)
        manual_kws = (
            req_body.keywords
            if req_body.keywords is not None
            else [str(k) for k in (row.keywords or [])]
        )
        try:
            new_keywords = await generate_entailed_keywords(
                session,
                resume=resume,
                manual_keywords=manual_kws,
                auto_generate=req_body.auto_generate,
                llm_router=llm_router,
                settings=cfg,
                trace_id=trace_id,
            )
        except ResumeParseQuotaError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
            ) from exc

        emb_attr, emb_vec = await compute_profile_embedding(
            session,
            name=row.name,
            keywords=new_keywords,
            resume=resume,
            embedder=embedder,
            settings=cfg,
            trace_id=trace_id,
        )
        row.keywords = new_keywords
        row.version = int(row.version) + 1
        row.updated_at = datetime.now(UTC)
        row.embedding_1536 = None
        row.embedding_768 = None
        if emb_vec is not None:
            setattr(row, emb_attr, emb_vec)
        await session.flush()

        return _row_to_summary(row, facts_path=facts_path)


@router.patch("/{profile_id}", response_model=ResumeProfileDetail)
async def update_resume(
    request: Request,
    profile_id: UUID,
    body: ResumeProfileUpdate,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ResumeProfileDetail:
    """Update profile metadata, keywords, confirmation state, or edited bullets."""
    sf = _get_session_factory(request)
    cfg = _get_settings(request)
    trace_id: str | None = getattr(request.state, "trace_id", None)
    facts_path: Path | None = getattr(request.app.state, "candidate_facts_path", None)
    embedder: Embedder | None = getattr(request.app.state, "profile_embedder", None)

    normalized_name = _validate_and_normalize_name(body.name) if body.name is not None else None
    async with sf() as session, session.begin():
        row = (
            await session.execute(
                select(ResumeProfileRow)
                .where(
                    ResumeProfileRow.profile_id == profile_id,
                    ResumeProfileRow.user_id == tenant.user_id,
                    ResumeProfileRow.archived_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Resume profile not found"
            )

        needs_reembed = False
        if normalized_name is not None:
            row.name = normalized_name
            needs_reembed = True
        if body.keywords is not None:
            row.keywords = [k.strip().lower() for k in body.keywords if k.strip()]
            needs_reembed = True
        if body.is_active is not None:
            row.is_active = body.is_active
        if body.is_confirmed is not None:
            row.is_confirmed = body.is_confirmed

        resume = (
            body.resume_json
            if body.resume_json is not None
            else MasterResume.model_validate(row.resume_json)
        )
        if body.resume_json is not None:
            for role in resume.roles:
                for bullet in role.bullets:
                    if not bullet.metrics:
                        bullet.metrics = extract_bullet_metrics(bullet.text)
            row.resume_json = resume.model_dump(mode="json")
            needs_reembed = True

        if needs_reembed:
            emb_attr, emb_vec = await compute_profile_embedding(
                session,
                name=row.name,
                keywords=[str(k) for k in (row.keywords or [])],
                resume=resume,
                embedder=embedder,
                settings=cfg,
                trace_id=trace_id,
            )
            row.embedding_1536 = None
            row.embedding_768 = None
            if emb_vec is not None:
                setattr(row, emb_attr, emb_vec)

        row.version = int(row.version) + 1
        row.updated_at = datetime.now(UTC)
        await session.flush()

        warnings = check_candidate_facts_consistency(resume, facts_path=facts_path)
        return ResumeProfileDetail(profile=_row_to_spec(row), warnings=warnings)


@router.delete("/{profile_id}", response_model=DeleteResumeResponse)
async def delete_resume(
    request: Request,
    profile_id: UUID,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> DeleteResumeResponse:
    """Soft-delete (`archived_at`) if referenced by `jobs`/`applied_ledger`; hard-delete otherwise."""
    sf = _get_session_factory(request)
    async with sf() as session, session.begin():
        row = (
            await session.execute(
                select(ResumeProfileRow)
                .where(
                    ResumeProfileRow.profile_id == profile_id,
                    ResumeProfileRow.user_id == tenant.user_id,
                    ResumeProfileRow.archived_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Resume profile not found"
            )

        referenced_job_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(JobRow)
                    .where(JobRow.matched_profile_id == profile_id)
                )
            ).scalar_one()
        )
        referenced_ledger_count = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(AppliedLedgerRow)
                    .join(JobRow, AppliedLedgerRow.job_id == JobRow.job_id)
                    .where(JobRow.matched_profile_id == profile_id)
                )
            ).scalar_one()
        )

        if referenced_job_count > 0 or referenced_ledger_count > 0:
            row.archived_at = datetime.now(UTC)
            row.is_active = False
            row.updated_at = datetime.now(UTC)
            await session.flush()
            return DeleteResumeResponse(profile_id=profile_id, action="archived")

        await session.delete(row)
        await session.flush()
        return DeleteResumeResponse(profile_id=profile_id, action="deleted")
