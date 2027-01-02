"""Authenticated tenant profile, onboarding, candidate facts, and archetypes REST API."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ConfigDict, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.config import Settings, extract_model_family, get_settings
from src.core.crypto import (
    ALL_BENCHMARKED_MODELS,
    build_keyring,
    decrypt_sensitive_facts,
    encrypt_sensitive_facts,
    parse_master_key,
)
from src.core.db import ArchetypeRow, CandidateFactsRow, SubscriptionRow, UserRow
from src.core.schemas.domain import StrictModel

router = APIRouter(prefix="/v1/me", tags=["me"])

_COUNTRY_CURRENCY_MAP: dict[str, str] = {
    "NG": "NGN",
    "GH": "GHS",
    "KE": "KES",
    "ZA": "ZAR",
    "GB": "GBP",
    "US": "USD",
    "CA": "CAD",
    "AU": "AUD",
    "IN": "INR",
    "BR": "BRL",
    "DE": "EUR",
    "FR": "EUR",
    "NL": "EUR",
    "IE": "EUR",
    "ES": "EUR",
}

_WORKING_HOURS_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


def _validate_iso_country(value: str) -> str:
    cleaned = value.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", cleaned):
        raise ValueError("country must be a 2-letter ISO 3166-1 alpha-2 code")
    return cleaned


def _validate_iana_tz(value: str) -> str:
    cleaned = value.strip()
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: {cleaned!r}") from exc
    return cleaned


def _validate_hours(value: str) -> str:
    cleaned = value.strip()
    match = _WORKING_HOURS_RE.fullmatch(cleaned)
    if not match:
        raise ValueError("working_hours must match HH:MM-HH:MM")
    sh, sm, eh, em = (int(g) for g in match.groups())
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        raise ValueError("working_hours contains out-of-range hour or minute")
    if (sh * 60 + sm) >= (eh * 60 + em):
        raise ValueError("working_hours start must precede end")
    return cleaned


class MeProfileResponse(StrictModel):
    """Sanitized tenant profile returned by `GET /v1/me` and mutations."""

    user_id: UUID
    country: str | None
    preferred_currency: str
    plan: Literal["free", "flexible", "managed"]
    timezone: str
    working_hours: str
    min_timezone_overlap_hours: float
    enabled_niche_boards: list[str]
    visa_sponsorship_required: bool
    llm_route_mode: Literal["local", "cloud"]
    cloud_mini_model: str | None
    tailor_model: str | None
    nli_judge_model: str | None
    embedding_model: str = "text-embedding-3-small"
    auto_submit: bool
    hitl_max_daily_interrupts: int
    budget_monthly_cap_usd: float
    budget_daily_soft_usd: float
    budget_daily_hard_usd: float
    monthly_app_quota: int | None = None
    daily_playwright_limit: int = 0
    onboarding_completed: bool
    onboarding_completed_at: datetime | None


class OnboardingRequest(StrictModel):
    """Post-signup regional and working-hours onboarding payload."""

    country: str
    timezone: str
    working_hours: str = "09:00-18:00"
    min_timezone_overlap_hours: float = Field(default=3.0, ge=0.0, le=24.0)
    enabled_niche_boards: list[str] = Field(default_factory=list)
    visa_sponsorship_required: bool = True

    @field_validator("country")
    @classmethod
    def _v_country(cls, v: str) -> str:
        return _validate_iso_country(v)

    @field_validator("timezone")
    @classmethod
    def _v_tz(cls, v: str) -> str:
        return _validate_iana_tz(v)

    @field_validator("working_hours")
    @classmethod
    def _v_hours(cls, v: str) -> str:
        return _validate_hours(v)


class MeUpdateRequest(StrictModel):
    """Partial update payload for `PATCH /v1/me`."""

    model_config = ConfigDict(extra="forbid")

    country: str | None = None
    timezone: str | None = None
    working_hours: str | None = None
    min_timezone_overlap_hours: float | None = Field(default=None, ge=0.0, le=24.0)
    enabled_niche_boards: list[str] | None = None
    visa_sponsorship_required: bool | None = None
    llm_route_mode: Literal["local", "cloud"] | None = None
    cloud_mini_model: str | None = None
    tailor_model: str | None = None
    nli_judge_model: str | None = None
    auto_submit: bool | None = None
    hitl_max_daily_interrupts: int | None = Field(default=None, ge=1, le=50)
    budget_monthly_cap_usd: float | None = Field(default=None, ge=0.0)
    budget_daily_soft_usd: float | None = Field(default=None, ge=0.0)
    budget_daily_hard_usd: float | None = Field(default=None, ge=0.0)

    @field_validator("country")
    @classmethod
    def _v_country(cls, v: str | None) -> str | None:
        return None if v is None else _validate_iso_country(v)

    @field_validator("timezone")
    @classmethod
    def _v_tz(cls, v: str | None) -> str | None:
        return None if v is None else _validate_iana_tz(v)

    @field_validator("working_hours")
    @classmethod
    def _v_hours(cls, v: str | None) -> str | None:
        return None if v is None else _validate_hours(v)


class CandidateFactsPayload(StrictModel):
    """Tenant-scoped screening facts split into low-stakes and encrypted sensitive fields."""

    low_stakes_facts: dict[str, Any] = Field(default_factory=dict)
    sensitive_facts: dict[str, Any] = Field(default_factory=dict)
    fx_dated_at: datetime | None = None


class ArchetypeItem(StrictModel):
    """Single target role archetype definition."""

    archetype_id: UUID | None = None
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=2000)
    is_active: bool = True


class ArchetypesUpdatePayload(StrictModel):
    """Replace tenant target role archetypes (embedded via pinned `text-embedding-3-small`)."""

    archetypes: list[ArchetypeItem] = Field(max_length=20)


def _to_profile_response(
    user: UserRow,
    *,
    settings: Settings,
    sub: SubscriptionRow | None = None,
) -> MeProfileResponse:
    monthly_quota: int | None
    daily_pw: int
    if sub is not None and sub.status == "active":
        monthly_quota = sub.monthly_app_quota
        daily_pw = sub.daily_playwright_limit
    elif user.plan == "free":
        monthly_quota = settings.FREE_TIER_ANNUAL_APP_QUOTA
        daily_pw = 0
    else:
        monthly_quota = None
        daily_pw = 0
    return MeProfileResponse(
        user_id=user.user_id,
        country=user.country,
        preferred_currency=user.preferred_currency,
        plan=user.plan,  # type: ignore[arg-type]
        timezone=user.timezone,
        working_hours=user.working_hours,
        min_timezone_overlap_hours=user.min_timezone_overlap_hours,
        enabled_niche_boards=list(user.enabled_niche_boards or []),
        visa_sponsorship_required=user.visa_sponsorship_required,
        llm_route_mode=user.llm_route_mode,  # type: ignore[arg-type]
        cloud_mini_model=user.cloud_mini_model,
        tailor_model=user.tailor_model,
        nli_judge_model=user.nli_judge_model,
        auto_submit=user.auto_submit,
        hitl_max_daily_interrupts=user.hitl_max_daily_interrupts,
        budget_monthly_cap_usd=user.budget_monthly_cap_usd,
        budget_daily_soft_usd=user.budget_daily_soft_usd,
        budget_daily_hard_usd=user.budget_daily_hard_usd,
        monthly_app_quota=monthly_quota,
        daily_playwright_limit=daily_pw,
        onboarding_completed=user.onboarding_completed_at is not None,
        onboarding_completed_at=user.onboarding_completed_at,
    )


async def _load_user_and_sub(
    session: AsyncSession, user_id: UUID
) -> tuple[UserRow, SubscriptionRow | None]:
    user = (
        await session.execute(select(UserRow).where(UserRow.user_id == user_id))
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant user not found")
    sub = (
        await session.execute(
            select(SubscriptionRow)
            .where(SubscriptionRow.user_id == user_id, SubscriptionRow.status == "active")
            .order_by(SubscriptionRow.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return user, sub


@router.get("", response_model=MeProfileResponse)
async def get_me(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> MeProfileResponse:
    """Return the authenticated tenant's profile, preferences, and plan quotas."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        user, sub = await _load_user_and_sub(session, tenant.user_id)
        return _to_profile_response(user, settings=cfg, sub=sub)


@router.post("/onboarding", response_model=MeProfileResponse)
async def complete_onboarding(
    payload: OnboardingRequest,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> MeProfileResponse:
    """Persist initial country, timezone, working hours, and mark onboarding complete."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        user, sub = await _load_user_and_sub(session, tenant.user_id)
        user.country = payload.country
        user.preferred_currency = _COUNTRY_CURRENCY_MAP.get(payload.country, "USD")
        user.timezone = payload.timezone
        user.working_hours = payload.working_hours
        user.min_timezone_overlap_hours = payload.min_timezone_overlap_hours
        user.enabled_niche_boards = [
            b.strip().lower() for b in payload.enabled_niche_boards if b.strip()
        ]
        user.visa_sponsorship_required = payload.visa_sponsorship_required
        user.auto_submit = False
        user.onboarding_completed_at = datetime.now(UTC)
        await session.commit()
        await session.refresh(user)
        return _to_profile_response(user, settings=cfg, sub=sub)


@router.patch("", response_model=MeProfileResponse)
async def update_me(
    payload: MeUpdateRequest,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> MeProfileResponse:
    """Update tenant preferences with ADR-002 cross-family and admin-only local mode guards."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    if payload.llm_route_mode == "local" and not tenant.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="llm_route_mode='local' is restricted to operator admin accounts",
        )
    if payload.auto_submit is True and not tenant.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="auto_submit remains locked false until the per-tenant review gate is met",
        )

    for model_field in (payload.cloud_mini_model, payload.tailor_model, payload.nli_judge_model):
        if model_field is not None and model_field not in ALL_BENCHMARKED_MODELS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Model '{model_field}' is not in the benchmarked OpenAI/Anthropic/Gemini allowlist",
            )

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        user, sub = await _load_user_and_sub(session, tenant.user_id)
        eff_tailor = (
            payload.tailor_model
            if payload.tailor_model is not None
            else (user.tailor_model or cfg.TAILOR_MODEL)
        )
        eff_judge = (
            payload.nli_judge_model
            if payload.nli_judge_model is not None
            else (user.nli_judge_model or cfg.NLI_JUDGE_MODEL)
        )
        if extract_model_family(eff_tailor) == extract_model_family(eff_judge):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="ADR-002 violation: tailor_model and nli_judge_model must belong to distinct model families",
            )

        if payload.country is not None:
            user.country = payload.country
            user.preferred_currency = _COUNTRY_CURRENCY_MAP.get(
                payload.country, user.preferred_currency
            )
        if payload.timezone is not None:
            user.timezone = payload.timezone
        if payload.working_hours is not None:
            user.working_hours = payload.working_hours
        if payload.min_timezone_overlap_hours is not None:
            user.min_timezone_overlap_hours = payload.min_timezone_overlap_hours
        if payload.enabled_niche_boards is not None:
            user.enabled_niche_boards = [
                b.strip().lower() for b in payload.enabled_niche_boards if b.strip()
            ]
        if payload.visa_sponsorship_required is not None:
            user.visa_sponsorship_required = payload.visa_sponsorship_required
        if payload.llm_route_mode is not None:
            user.llm_route_mode = payload.llm_route_mode
        if payload.cloud_mini_model is not None:
            user.cloud_mini_model = payload.cloud_mini_model
        if payload.tailor_model is not None:
            user.tailor_model = payload.tailor_model
        if payload.nli_judge_model is not None:
            user.nli_judge_model = payload.nli_judge_model
        if payload.auto_submit is not None:
            user.auto_submit = payload.auto_submit
        if payload.hitl_max_daily_interrupts is not None:
            user.hitl_max_daily_interrupts = payload.hitl_max_daily_interrupts
        if payload.budget_monthly_cap_usd is not None:
            user.budget_monthly_cap_usd = min(
                payload.budget_monthly_cap_usd, cfg.PLATFORM_MONTHLY_BUDGET_CAP_USD
            )
        if payload.budget_daily_soft_usd is not None:
            user.budget_daily_soft_usd = payload.budget_daily_soft_usd
        if payload.budget_daily_hard_usd is not None:
            user.budget_daily_hard_usd = payload.budget_daily_hard_usd

        await session.commit()
        await session.refresh(user)
        return _to_profile_response(user, settings=cfg, sub=sub)


@router.get("/facts", response_model=CandidateFactsPayload)
async def get_my_facts(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CandidateFactsPayload:
    """Return tenant-scoped `candidate_facts` (decrypting sensitive fields in memory only)."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        row = (
            await session.execute(
                select(CandidateFactsRow).where(CandidateFactsRow.user_id == tenant.user_id)
            )
        ).scalar_one_or_none()
        if row is None:
            return CandidateFactsPayload()
        sensitive: dict[str, Any] = {}
        if row.sensitive_facts_ciphertext and row.sensitive_facts_nonce and cfg.BYOK_MASTER_KEY:
            keyring = build_keyring(
                cfg.BYOK_MASTER_KEY,
                cfg.BYOK_PREVIOUS_MASTER_KEYS,
                current_version=cfg.BYOK_KEY_VERSION,
            )
            sensitive = decrypt_sensitive_facts(
                row.sensitive_facts_ciphertext,
                row.sensitive_facts_nonce,
                row.key_version,
                user_id=tenant.user_id,
                keyring=keyring,
            )
        return CandidateFactsPayload(
            low_stakes_facts=dict(row.low_stakes_facts or {}),
            sensitive_facts=sensitive,
            fx_dated_at=row.fx_dated_at,
        )


@router.put("/facts", response_model=CandidateFactsPayload)
async def put_my_facts(
    payload: CandidateFactsPayload,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CandidateFactsPayload:
    """Persist tenant-scoped `candidate_facts`, encrypting sensitive fields with AES-256-GCM."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    ct: bytes | None = None
    nonce: bytes | None = None
    key_version = cfg.BYOK_KEY_VERSION
    if payload.sensitive_facts:
        if not cfg.BYOK_MASTER_KEY:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Encryption master key is not configured",
            )
        master_key = parse_master_key(cfg.BYOK_MASTER_KEY)
        ct, nonce, key_version = encrypt_sensitive_facts(
            payload.sensitive_facts,
            user_id=tenant.user_id,
            master_key=master_key,
            key_version=key_version,
        )
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        row = (
            await session.execute(
                select(CandidateFactsRow).where(CandidateFactsRow.user_id == tenant.user_id)
            )
        ).scalar_one_or_none()
        if row is None:
            row = CandidateFactsRow(user_id=tenant.user_id)
            session.add(row)
        row.low_stakes_facts = payload.low_stakes_facts
        row.sensitive_facts_ciphertext = ct
        row.sensitive_facts_nonce = nonce
        row.key_version = key_version
        row.fx_dated_at = payload.fx_dated_at
        await session.commit()
    return payload


@router.get("/archetypes", response_model=list[ArchetypeItem])
async def get_my_archetypes(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> list[ArchetypeItem]:
    """List tenant-scoped target role archetypes."""
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        rows = (
            (
                await session.execute(
                    select(ArchetypeRow).where(ArchetypeRow.user_id == tenant.user_id)
                )
            )
            .scalars()
            .all()
        )
        return [
            ArchetypeItem(
                archetype_id=row.archetype_id,
                name=row.name,
                description=row.description,
                is_active=row.is_active,
            )
            for row in rows
        ]


@router.put("/archetypes", response_model=list[ArchetypeItem])
async def put_my_archetypes(
    payload: ArchetypesUpdatePayload,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> list[ArchetypeItem]:
    """Replace tenant target role archetypes using zero-vector placeholder until embedded."""
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    saved: list[ArchetypeItem] = []
    async with sf() as session:
        await session.execute(delete(ArchetypeRow).where(ArchetypeRow.user_id == tenant.user_id))
        for item in payload.archetypes:
            aid = item.archetype_id or uuid4()
            row = ArchetypeRow(
                archetype_id=aid,
                user_id=tenant.user_id,
                name=item.name,
                description=item.description,
                embedding=[0.0] * 1536,
                is_active=item.is_active,
            )
            session.add(row)
            saved.append(
                ArchetypeItem(
                    archetype_id=aid,
                    name=item.name,
                    description=item.description,
                    is_active=item.is_active,
                )
            )
        await session.commit()
    return saved
