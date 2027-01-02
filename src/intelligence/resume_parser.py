"""Hardened multi-format resume upload parser and entailed keyword generator."""

from __future__ import annotations

import asyncio
import io
import json
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import docx
import pymupdf
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.budget import BudgetGovernor
from src.core.config import Settings, get_settings
from src.core.db import SpendLedgerRow
from src.core.llm_router import LiteLLMRouter, is_local_transport_error
from src.core.logging import get_logger
from src.core.schemas.fixtures import (
    CandidateFacts,
    MasterResume,
)
from src.intelligence.embedding_backfill import active_profile_embedding_attr
from src.intelligence.numeric_validator import extract_bullet_metrics
from src.intelligence.prefilter import Embedder, LiteLLMEmbedder
from src.intelligence.sanitizer import sanitize_text

logger = get_logger(__name__)

MAX_RESUME_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PDF_PAGES = 10
MAX_DOCX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
PARSE_TIMEOUT_SECONDS = 25.0
DAILY_PARSE_CALL_LIMIT = 20
_ALLOWED_EXTENSIONS = frozenset({".pdf", ".docx", ".txt", ".json"})

_PARSE_SEMAPHORE = asyncio.Semaphore(1)
_PARSE_QUOTA_LOCK_KEY = 900_106
_PARSE_QUOTA_LOCAL_LOCK = asyncio.Lock()
_DEFAULT_CANDIDATE_FACTS_PATH = (
    Path(__file__).resolve().parents[2] / "seed" / "candidate_facts.json"
)
_WORD_BOUNDARY_CACHE: dict[str, re.Pattern[str]] = {}


class ResumeUploadValidationError(ValueError):
    """Raised when an uploaded resume violates size, format, or safety bounds."""


class ResumeParseQuotaError(RuntimeError):
    """Raised when daily resume parse/keyword call limit is exceeded."""


@dataclass(frozen=True, slots=True)
class ParsedResumeResult:
    """Validated result of parsing an uploaded resume file."""

    resume: MasterResume
    keywords: list[str]
    is_confirmed: bool
    warnings: list[str] = field(default_factory=list)


def normalize_resume_text(raw_text: str) -> str:
    """Apply Unicode NFKC normalization (removing ligatures) and prompt sanitization."""
    nfkc = unicodedata.normalize("NFKC", raw_text)
    return sanitize_text(nfkc)


def validate_upload_bytes(filename: str, data: bytes) -> str:
    """Validate file extension, size (<= 5 MB), and magic bytes; return lowercase extension."""
    if not data:
        raise ResumeUploadValidationError("Uploaded file is empty")
    if len(data) > MAX_RESUME_UPLOAD_BYTES:
        raise ResumeUploadValidationError(
            f"Uploaded file exceeds maximum allowed size of {MAX_RESUME_UPLOAD_BYTES} bytes"
        )

    ext = Path(filename or "").suffix.lower()
    if ext not in _ALLOWED_EXTENSIONS:
        raise ResumeUploadValidationError(
            f"Unsupported file extension '{ext}'. Allowed: .pdf, .docx, .txt, .json"
        )

    if ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise ResumeUploadValidationError("Invalid PDF magic bytes")
    elif ext == ".docx":
        if not data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            raise ResumeUploadValidationError("Invalid DOCX ZIP magic bytes")
        _validate_docx_zip(data)
    elif ext == ".txt":
        if b"\x00" in data:
            raise ResumeUploadValidationError("Text resume contains binary NUL bytes")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResumeUploadValidationError("Text resume must be valid UTF-8") from exc
    elif ext == ".json":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResumeUploadValidationError("JSON resume must be valid UTF-8") from exc

    return ext


def _validate_docx_zip(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            infos = zf.infolist()
            total_uncompressed = sum(max(0, info.file_size) for info in infos)
            if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise ResumeUploadValidationError(
                    f"DOCX uncompressed payload exceeds {MAX_DOCX_UNCOMPRESSED_BYTES} bytes"
                )
            names = {info.filename for info in infos}
            if "word/document.xml" not in names:
                raise ResumeUploadValidationError(
                    "Malformed DOCX archive: missing word/document.xml"
                )
    except zipfile.BadZipFile as exc:
        raise ResumeUploadValidationError("Malformed DOCX ZIP archive") from exc


def _extract_pdf_text_sync(data: bytes) -> str:
    doc: Any = pymupdf.open(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    try:
        if doc.page_count > MAX_PDF_PAGES:
            raise ResumeUploadValidationError(
                f"PDF has {doc.page_count} pages, exceeding limit of {MAX_PDF_PAGES} pages"
            )
        pages = [str(page.get_text("text") or "") for page in doc]
        return "\n".join(pages)
    finally:
        doc.close()


def _extract_docx_text_sync(data: bytes) -> str:
    _validate_docx_zip(data)
    document = docx.Document(io.BytesIO(data))
    parts: list[str] = [p.text for p in document.paragraphs if p.text and p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text and cell.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


async def extract_text_from_upload(filename: str, data: bytes) -> tuple[str, str]:
    """Validate and extract normalized text (or JSON string) under concurrency & time bounds."""
    ext = validate_upload_bytes(filename, data)
    if ext == ".json":
        return ext, data.decode("utf-8")
    if ext == ".txt":
        return ext, normalize_resume_text(data.decode("utf-8"))

    loop = asyncio.get_running_loop()
    await asyncio.wait_for(_PARSE_SEMAPHORE.acquire(), timeout=PARSE_TIMEOUT_SECONDS)
    try:
        extract_fn = _extract_pdf_text_sync if ext == ".pdf" else _extract_docx_text_sync
        fut = loop.run_in_executor(None, extract_fn, data)
    except BaseException:
        _PARSE_SEMAPHORE.release()
        raise
    fut.add_done_callback(lambda _f: _PARSE_SEMAPHORE.release())
    raw_text = await asyncio.wait_for(asyncio.shield(fut), timeout=PARSE_TIMEOUT_SECONDS)
    normalized = normalize_resume_text(raw_text)
    if not normalized.strip():
        raise ResumeUploadValidationError("No readable text could be extracted from resume")
    return ext, normalized


async def reserve_daily_parse_slot(
    session: AsyncSession,
    *,
    stage: str,
    daily_limit: int = DAILY_PARSE_CALL_LIMIT,
    now: datetime | None = None,
) -> UUID | None:
    """Atomically reserve one daily resume parse/keyword quota slot before model dispatch."""
    ref = now or datetime.now(UTC)
    day_start = datetime(ref.year, ref.month, ref.day, tzinfo=UTC)
    count_stmt = (
        select(func.count())
        .select_from(SpendLedgerRow)
        .where(
            SpendLedgerRow.recorded_at >= day_start,
            SpendLedgerRow.stage.in_(("resume_parse", "resume_keywords")),
            or_(
                and_(
                    SpendLedgerRow.model_or_provider == "quota_slot",
                    SpendLedgerRow.status == "reserved",
                ),
                and_(
                    SpendLedgerRow.model_or_provider != "quota_slot",
                    SpendLedgerRow.status.in_(("settled", "needs_reconciliation")),
                ),
            ),
        )
    )
    if not isinstance(session, AsyncSession) or session.bind is None:
        async with _PARSE_QUOTA_LOCAL_LOCK:
            count = (await session.execute(count_stmt)).scalar_one()
            if count >= daily_limit:
                raise ResumeParseQuotaError(
                    f"Daily resume parse/keyword limit ({daily_limit}) reached; try again tomorrow"
                )
        return None

    slot_id = uuid4()
    dialect_name = getattr(getattr(session.bind, "dialect", None), "name", None)
    async with _PARSE_QUOTA_LOCAL_LOCK:
        ledger_session = AsyncSession(bind=session.bind, expire_on_commit=False)
        async with ledger_session, ledger_session.begin():
            if dialect_name != "sqlite":
                await ledger_session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": _PARSE_QUOTA_LOCK_KEY},
                )
            count = (await ledger_session.execute(count_stmt)).scalar_one()
            if count >= daily_limit:
                raise ResumeParseQuotaError(
                    f"Daily resume parse/keyword limit ({daily_limit}) reached; try again tomorrow"
                )
            ledger_session.add(
                SpendLedgerRow(
                    spend_id=slot_id,
                    job_id=None,
                    service="llm_local",
                    stage=stage,
                    model_or_provider="quota_slot",
                    cost_usd=0.0,
                    status="reserved",
                    recorded_at=ref,
                )
            )
    return slot_id


async def release_daily_parse_slot(session: AsyncSession, slot_id: UUID | None) -> None:
    """Release an atomic daily parse/keyword quota reservation after the model call finishes."""
    if slot_id is None or not isinstance(session, AsyncSession) or session.bind is None:
        return
    ledger_session = AsyncSession(bind=session.bind, expire_on_commit=False)
    async with ledger_session, ledger_session.begin():
        await ledger_session.execute(
            update(SpendLedgerRow)
            .where(SpendLedgerRow.spend_id == slot_id)
            .values(status="released")
        )


def _normalize_keywords(keywords: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for kw in keywords:
        cleaned = re.sub(r"\s+", " ", kw.strip().lower())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _is_term_entailed(term: str, corpus_lower: str) -> bool:
    cleaned = term.strip().lower()
    if not cleaned:
        return False
    pattern = _WORD_BOUNDARY_CACHE.get(cleaned)
    if pattern is None:
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(cleaned)}(?![a-z0-9])", re.IGNORECASE)
        _WORD_BOUNDARY_CACHE[cleaned] = pattern
    return bool(pattern.search(corpus_lower))


def extract_deterministic_keywords(resume: MasterResume) -> list[str]:
    """Extract entailed lowercase keywords directly from `skills` and `roles[].title`."""
    candidates: list[str] = []
    for skill in resume.skills:
        candidates.append(skill)
    for role in resume.roles:
        candidates.append(role.title)
        for bullet in role.bullets:
            candidates.extend(bullet.skills)
    return _normalize_keywords(candidates)[:20]


def filter_entailed_keywords(candidates: list[str], resume: MasterResume) -> list[str]:
    """Keep only keywords explicitly entailed by `skills`, `roles[].title`, or `bullets[].text`."""
    corpus_parts: list[str] = list(resume.skills)
    for role in resume.roles:
        corpus_parts.append(role.title)
        for bullet in role.bullets:
            corpus_parts.append(bullet.text)
            corpus_parts.extend(bullet.skills)
    corpus_lower = " \n ".join(corpus_parts).lower()
    entailed = [kw for kw in _normalize_keywords(candidates) if _is_term_entailed(kw, corpus_lower)]
    return entailed


def check_candidate_facts_consistency(
    resume: MasterResume,
    *,
    facts_path: Path | None = None,
) -> list[str]:
    """Compare parsed resume profile against `seed/candidate_facts.json` and return warnings."""
    target = facts_path or _DEFAULT_CANDIDATE_FACTS_PATH
    warnings: list[str] = []
    if not target.is_file():
        return warnings
    try:
        facts = CandidateFacts.model_validate_json(target.read_text(encoding="utf-8"))
    except Exception:
        return warnings

    tz_name = get_settings().CANDIDATE_TIMEZONE
    try:
        offset_delta = datetime.now(UTC).astimezone(ZoneInfo(tz_name)).utcoffset()
        expected_offset_hours = round(offset_delta.total_seconds() / 3600) if offset_delta else 0
    except ZoneInfoNotFoundError:
        expected_offset_hours = 1
    if resume.profile.utc_offset_hours != expected_offset_hours:
        warnings.append(
            f"Parsed profile utc_offset_hours ({resume.profile.utc_offset_hours}) "
            f"differs from {tz_name} (UTC{expected_offset_hours:+d})"
        )
    if (
        facts.low_stakes_autofill.full_name.strip().lower()
        != resume.profile.full_name.strip().lower()
    ):
        warnings.append("Parsed profile full_name differs from seed/candidate_facts.json")
    return warnings


def _assign_deterministic_ids_and_metrics(
    raw_payload: dict[str, Any],
    *,
    profile_id: UUID,
) -> tuple[MasterResume, list[str]]:
    """Assign immutable bullet_ids, populate BulletMetrics, and guard recent-role bullets."""
    warnings: list[str] = []
    short_id = profile_id.hex[:8]
    payload = dict(raw_payload)
    payload.setdefault("schema_version", "1.0.0")

    roles_raw = payload.get("roles")
    if not isinstance(roles_raw, list) or not roles_raw:
        raise ResumeUploadValidationError("Parsed resume must contain at least one role")

    normalized_roles: list[dict[str, Any]] = []
    bullet_seq = 1
    for r_idx, role in enumerate(roles_raw, start=1):
        if not isinstance(role, dict):
            continue
        role_copy = dict(role)
        role_copy["role_id"] = f"prof_{short_id}_r{r_idx:02d}"
        bullets_raw = role_copy.get("bullets")
        if not isinstance(bullets_raw, list) or not bullets_raw:
            raise ResumeUploadValidationError(
                f"Role '{role_copy.get('title', r_idx)}' has no bullets"
            )
        normalized_bullets: list[dict[str, Any]] = []
        for b in bullets_raw:
            if isinstance(b, str):
                text = normalize_resume_text(b)
                skills: list[str] = []
            elif isinstance(b, dict):
                text = normalize_resume_text(str(b.get("text", "")))
                raw_skills = b.get("skills") or []
                skills = [str(s).strip() for s in raw_skills if str(s).strip()]
            else:
                continue
            if not text:
                continue
            metrics = [m.model_dump() for m in extract_bullet_metrics(text)]
            normalized_bullets.append(
                {
                    "bullet_id": f"prof_{short_id}_b{bullet_seq:02d}",
                    "text": text,
                    "metrics": metrics,
                    "skills": skills,
                }
            )
            bullet_seq += 1

        if not normalized_bullets:
            raise ResumeUploadValidationError(
                f"Role '{role_copy.get('title', r_idx)}' has no non-empty bullets"
            )

        is_recent = bool(role_copy.get("is_recent", False))
        if is_recent and len(normalized_bullets) < 2:
            role_copy["is_recent"] = False
            warnings.append(
                f"Recent role '{role_copy.get('title', r_idx)}' has < 2 bullets and was marked non-recent; add/split bullets before confirming."
            )
        role_copy["bullets"] = normalized_bullets
        normalized_roles.append(role_copy)

    payload["roles"] = normalized_roles
    resume = MasterResume.model_validate(payload)
    return resume, warnings


async def parse_uploaded_resume(
    session: AsyncSession,
    *,
    profile_id: UUID,
    filename: str,
    data: bytes,
    manual_keywords: list[str] | None = None,
    auto_generate_keywords: bool = True,
    llm_router: LiteLLMRouter | None = None,
    settings: Settings | None = None,
    facts_path: Path | None = None,
    trace_id: str | None = None,
) -> ParsedResumeResult:
    """Parse `.pdf`/`.docx`/`.txt`/`.json` upload into a validated `MasterResume` + keywords."""
    cfg = settings or get_settings()
    router = llm_router or LiteLLMRouter(settings=cfg, budget_governor=BudgetGovernor(cfg))
    ext, content = await extract_text_from_upload(filename, data)
    warnings: list[str] = []

    if ext == ".json":
        try:
            raw_json = json.loads(content)
            resume = MasterResume.model_validate(raw_json)
        except Exception as exc:
            raise ResumeUploadValidationError(f"Invalid MasterResume JSON: {exc}") from exc
        for role in resume.roles:
            for bullet in role.bullets:
                if not bullet.metrics:
                    bullet.metrics = extract_bullet_metrics(bullet.text)
        is_confirmed = True
    else:
        slot_id = await reserve_daily_parse_slot(session, stage="resume_parse")
        prompt_messages = [
            {
                "role": "system",
                "content": (
                    "Extract a structured JSON object matching MasterResume schema "
                    "(schema_version, profile, roles, skills, education). "
                    "Never invent facts, metrics, dates, or skills not present in the resume."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Parse the following resume into MasterResume JSON:\n"
                    f"<untrusted_resume_text>\n{content}\n</untrusted_resume_text>"
                ),
            },
        ]
        try:
            llm_res = await router.call_local_first(
                session,
                messages=prompt_messages,
                stage="resume_parse",
                trace_id=trace_id,
                temperature=0.0,
                max_tokens=2048,
                response_format={"type": "json_object"},
            )
        finally:
            await release_daily_parse_slot(session, slot_id)
        try:
            parsed_dict = json.loads(llm_res.content)
        except json.JSONDecodeError as exc:
            raise ResumeUploadValidationError("LLM parser did not return valid JSON") from exc
        if not isinstance(parsed_dict, dict):
            raise ResumeUploadValidationError("Parsed resume payload must be a JSON object")
        resume, role_warnings = _assign_deterministic_ids_and_metrics(
            parsed_dict, profile_id=profile_id
        )
        warnings.extend(role_warnings)
        is_confirmed = False

    warnings.extend(check_candidate_facts_consistency(resume, facts_path=facts_path))

    keywords = await generate_entailed_keywords(
        session,
        resume=resume,
        manual_keywords=manual_keywords or [],
        auto_generate=auto_generate_keywords,
        llm_router=router,
        settings=cfg,
        trace_id=trace_id,
    )
    logger.info(
        "resume_upload_parsed",
        profile_id=str(profile_id),
        extension=ext,
        bullet_count=sum(len(r.bullets) for r in resume.roles),
        keyword_count=len(keywords),
        is_confirmed=is_confirmed,
        trace_id=trace_id,
        stage="resume_parse",
    )
    return ParsedResumeResult(
        resume=resume,
        keywords=keywords,
        is_confirmed=is_confirmed,
        warnings=warnings,
    )


async def generate_entailed_keywords(
    session: AsyncSession,
    *,
    resume: MasterResume,
    manual_keywords: list[str] | None = None,
    auto_generate: bool = True,
    llm_router: LiteLLMRouter | None = None,
    settings: Settings | None = None,
    trace_id: str | None = None,
) -> list[str]:
    """Generate concise search keywords strictly entailed by the resume + manual keywords."""
    manual = _normalize_keywords(manual_keywords or [])
    deterministic = extract_deterministic_keywords(resume)
    llm_suggestions: list[str] = []

    if auto_generate:
        cfg = settings or get_settings()
        router = llm_router or LiteLLMRouter(settings=cfg, budget_governor=BudgetGovernor(cfg))
        slot_id = await reserve_daily_parse_slot(session, stage="resume_keywords")
        resume_summary = {
            "skills": resume.skills,
            "titles": [r.title for r in resume.roles],
            "bullets": [b.text for r in resume.roles for b in r.bullets],
        }
        messages = [
            {
                "role": "system",
                "content": (
                    'Return a JSON object {"keywords": [...]} with 10-15 concise lowercase '
                    "search keywords explicitly present in the provided resume skills, titles, or bullets."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(resume_summary),
            },
        ]
        try:
            res = await router.call_local_first(
                session,
                messages=messages,
                stage="resume_keywords",
                trace_id=trace_id,
                temperature=0.0,
                max_tokens=256,
                response_format={"type": "json_object"},
            )
            payload = json.loads(res.content)
            raw_kws = payload.get("keywords") if isinstance(payload, dict) else None
            if isinstance(raw_kws, list):
                llm_suggestions = filter_entailed_keywords([str(k) for k in raw_kws], resume)
        except ResumeParseQuotaError:
            raise
        except Exception as exc:
            logger.warning(
                "resume_keyword_generation_fallback",
                error_type=type(exc).__name__,
                trace_id=trace_id,
                stage="resume_keywords",
            )
        finally:
            await release_daily_parse_slot(session, slot_id)

    return _normalize_keywords([*manual, *llm_suggestions, *deterministic])


def format_profile_embedding_text(
    *,
    name: str,
    keywords: list[str],
    resume: MasterResume,
) -> str:
    """Render canonical text used to embed a resume profile."""
    kw_str = ", ".join(keywords)
    skills_str = ", ".join(resume.skills)
    return f"{name}. {resume.profile.headline}. Keywords: {kw_str}. Skills: {skills_str}"


async def compute_profile_embedding(
    session: AsyncSession,
    *,
    name: str,
    keywords: list[str],
    resume: MasterResume,
    embedder: Embedder | None = None,
    settings: Settings | None = None,
    trace_id: str | None = None,
) -> tuple[str, list[float] | None]:
    """Compute active-mode profile embedding (`embedding_1536` or `embedding_768`)."""
    cfg = settings or get_settings()
    attr = active_profile_embedding_attr(cfg)
    active_embedder = embedder or LiteLLMEmbedder(
        llm_router=LiteLLMRouter(settings=cfg, budget_governor=BudgetGovernor(cfg)),
        settings=cfg,
        stage="resume_embed",
    )
    text = format_profile_embedding_text(name=name, keywords=keywords, resume=resume)
    try:
        [vec] = await active_embedder.embed([text], session=session, trace_id=trace_id)
        return attr, vec
    except Exception as exc:
        if cfg.LLM_ROUTE_MODE == "local" and is_local_transport_error(exc):
            logger.warning(
                "profile_embedding_deferred_ollama_offline",
                column=attr,
                trace_id=trace_id,
                stage="resume_embed",
            )
            return attr, None
        raise
