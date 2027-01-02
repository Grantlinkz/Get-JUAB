"""Write-only encrypted BYOK LLM API key vault endpoints (`/v1/api-keys`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import Field
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.config import Settings, get_settings
from src.core.crypto import (
    CryptoVaultError,
    EncryptedKeyBlob,
    build_keyring,
    decrypt_api_key,
    encrypt_api_key,
    mask_api_key,
    parse_master_key,
    scrub_secret_from_error,
    validate_provider,
)
from src.core.db import UserApiKeyRow
from src.core.rate_limit import api_key_verify_limiter
from src.core.schemas.domain import StrictModel

router = APIRouter(prefix="/v1/api-keys", tags=["api-keys"])

_VERIFY_ENDPOINTS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models",
}


class ApiKeyMetadata(StrictModel):
    """Write-only BYOK API key metadata (never contains plaintext key material)."""

    provider: Literal["openai", "anthropic", "gemini"]
    label: str
    masked_preview: str
    is_active: bool
    validation_status: Literal["unverified", "valid", "invalid"]
    last_validation_error: str | None = None
    last_validated_at: datetime | None = None
    last_used_at: datetime | None = None
    updated_at: datetime


class ApiKeyUpsertRequest(StrictModel):
    """Write-only upsert request. Explicitly forbids custom `base_url` (SSRF protection)."""

    api_key: str = Field(min_length=16, max_length=512)
    label: str = Field(default="", max_length=80)
    is_active: bool = True


def _to_metadata(row: UserApiKeyRow) -> ApiKeyMetadata:
    prefix = "AI" if row.provider == "gemini" else "sk-"
    masked = f"{prefix}...{row.key_fingerprint_last4}"
    return ApiKeyMetadata(
        provider=row.provider,  # type: ignore[arg-type]
        label=row.label,
        masked_preview=masked,
        is_active=row.is_active,
        validation_status=row.validation_status,  # type: ignore[arg-type]
        last_validation_error=row.last_validation_error,
        last_validated_at=row.last_validated_at,
        last_used_at=row.last_used_at,
        updated_at=row.updated_at,
    )


def _validate_provider_or_422(provider: str) -> str:
    try:
        return validate_provider(provider)
    except CryptoVaultError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


async def _probe_provider_key(provider: str, plaintext_key: str) -> tuple[bool, str | None]:
    """Call fixed vendor model-list endpoint to verify key validity without SSRF risk."""
    url = _VERIFY_ENDPOINTS[provider]
    headers: dict[str, str] = {}
    params: dict[str, str] = {}
    if provider == "openai":
        headers["Authorization"] = f"Bearer {plaintext_key}"
    elif provider == "anthropic":
        headers["x-api-key"] = plaintext_key
        headers["anthropic-version"] = "2023-06-01"
    elif provider == "gemini":
        params["key"] = plaintext_key
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers, params=params)
        if 200 <= resp.status_code < 300:
            return True, None
        return False, f"Provider returned HTTP {resp.status_code}"
    except httpx.TimeoutException:
        return False, "Provider verification timed out"
    except Exception as exc:
        sanitized = scrub_secret_from_error(str(exc), plaintext_key)[:240]
        return False, f"Verification error: {sanitized or type(exc).__name__}"


@router.get("", response_model=list[ApiKeyMetadata])
async def list_api_keys(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> list[ApiKeyMetadata]:
    """List masked BYOK API key metadata for the authenticated tenant."""
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        rows = (
            (
                await session.execute(
                    select(UserApiKeyRow)
                    .where(UserApiKeyRow.user_id == tenant.user_id)
                    .order_by(UserApiKeyRow.provider)
                )
            )
            .scalars()
            .all()
        )
        return [_to_metadata(row) for row in rows]


@router.put("/{provider}", response_model=ApiKeyMetadata)
async def upsert_api_key(
    provider: str,
    payload: ApiKeyUpsertRequest,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> ApiKeyMetadata:
    """Encrypt and store a BYOK LLM key for the authenticated tenant (write-only)."""
    normalized = _validate_provider_or_422(provider)
    cfg: Settings = getattr(request.app.state, "settings", settings)
    try:
        master_key = parse_master_key(cfg.BYOK_MASTER_KEY)
        blob = encrypt_api_key(
            payload.api_key,
            user_id=tenant.user_id,
            provider=normalized,
            master_key=master_key,
            key_version=cfg.BYOK_KEY_VERSION,
        )
    except CryptoVaultError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    now = datetime.now(UTC)
    async with sf() as session:
        stmt = (
            pg_insert(UserApiKeyRow)
            .values(
                key_id=uuid4(),
                user_id=tenant.user_id,
                provider=normalized,
                label=payload.label.strip(),
                key_ciphertext=blob.ciphertext,
                key_nonce=blob.nonce,
                key_version=blob.key_version,
                key_fingerprint_last4=blob.fingerprint_last4,
                is_active=payload.is_active,
                validation_status="unverified",
                last_validation_error=None,
                last_validated_at=None,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_user_api_keys_user_provider",
                set_={
                    "label": payload.label.strip(),
                    "key_ciphertext": blob.ciphertext,
                    "key_nonce": blob.nonce,
                    "key_version": blob.key_version,
                    "key_fingerprint_last4": blob.fingerprint_last4,
                    "is_active": payload.is_active,
                    "validation_status": "unverified",
                    "last_validation_error": None,
                    "last_validated_at": None,
                    "updated_at": now,
                },
            )
            .returning(UserApiKeyRow)
        )
        row = (await session.execute(stmt)).scalar_one()
        await session.commit()
        meta = _to_metadata(row)
    return meta.model_copy(update={"masked_preview": mask_api_key(payload.api_key)})


@router.post("/{provider}/verify", response_model=ApiKeyMetadata)
async def verify_api_key(
    provider: str,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> ApiKeyMetadata:
    """Rate-limited verification calling fixed vendor endpoint; scrubs key from errors."""
    normalized = _validate_provider_or_422(provider)
    allowed = await api_key_verify_limiter.allow(f"verify:{tenant.user_id}")
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for API key verification (max 5/min)",
        )

    cfg: Settings = getattr(request.app.state, "settings", settings)
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        row = (
            await session.execute(
                select(UserApiKeyRow).where(
                    UserApiKeyRow.user_id == tenant.user_id,
                    UserApiKeyRow.provider == normalized,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No API key configured for provider '{normalized}'",
            )
        try:
            keyring = build_keyring(
                cfg.BYOK_MASTER_KEY,
                cfg.BYOK_PREVIOUS_MASTER_KEYS,
                current_version=cfg.BYOK_KEY_VERSION,
            )
            plaintext = decrypt_api_key(
                EncryptedKeyBlob(
                    ciphertext=row.key_ciphertext,
                    nonce=row.key_nonce,
                    key_version=row.key_version,
                    fingerprint_last4=row.key_fingerprint_last4,
                ),
                user_id=tenant.user_id,
                provider=normalized,
                keyring=keyring,
            )
        except CryptoVaultError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Unable to decrypt stored API key",
            ) from exc

        probed_ciphertext = row.key_ciphertext
        probed_nonce = row.key_nonce
        ok, err_msg = await _probe_provider_key(normalized, plaintext)
        upd_stmt = (
            update(UserApiKeyRow)
            .where(
                UserApiKeyRow.user_id == tenant.user_id,
                UserApiKeyRow.provider == normalized,
                UserApiKeyRow.key_ciphertext == probed_ciphertext,
                UserApiKeyRow.key_nonce == probed_nonce,
            )
            .values(
                validation_status="valid" if ok else "invalid",
                last_validation_error=err_msg[:255] if err_msg else None,
                last_validated_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            .returning(UserApiKeyRow)
        )
        updated_row = (await session.execute(upd_stmt)).scalar_one_or_none()
        if updated_row is None:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="API key was modified during verification; please retry",
            )
        await session.commit()
        return _to_metadata(updated_row)


@router.delete("/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_api_key(
    provider: str,
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> Response:
    """Delete a tenant's BYOK LLM API key from the vault."""
    normalized = _validate_provider_or_422(provider)
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        result = await session.execute(
            delete(UserApiKeyRow)
            .where(
                UserApiKeyRow.user_id == tenant.user_id,
                UserApiKeyRow.provider == normalized,
            )
            .returning(UserApiKeyRow.key_id)
        )
        deleted_id = result.scalar_one_or_none()
        await session.commit()
    if deleted_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No API key configured for provider '{normalized}'",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
