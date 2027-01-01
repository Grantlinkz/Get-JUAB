"""Clerk RS256 JWT verification (via JWKS + cryptography) and FastAPI tenant dependency."""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import structlog
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.core.db import LEGACY_TENANT_UUID, UserRow
from src.core.logging import get_logger

logger = get_logger(__name__)

_JWKS_CACHE_TTL_SECONDS = 3600.0
_JWKS_REFRESH_DEBOUNCE_SECONDS = 30.0
_CLOCK_SKEW_LEEWAY_SECONDS = 30


class AuthVerificationError(ValueError):
    """Sanitized error raised when a Clerk JWT fails cryptographic or claim verification."""


@dataclass(frozen=True, slots=True)
class AuthenticatedTenant:
    """Verified tenant context injected into authenticated FastAPI route handlers."""

    user_id: UUID
    clerk_user_id: str
    email: str
    country: str | None
    timezone: str
    working_hours: str
    plan: str
    onboarding_completed: bool
    is_admin: bool = False


def _b64url_decode(segment: str) -> bytes:
    """Decode an unpadded base64url JWT segment."""
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def _jwk_to_rsa_public_key(jwk: dict[str, Any]) -> rsa.RSAPublicKey:
    """Convert an RSA JWK dict into a `cryptography` `RSAPublicKey`."""
    if jwk.get("kty") != "RSA":
        raise AuthVerificationError("Unsupported JWK key type")
    n_b64 = jwk.get("n")
    e_b64 = jwk.get("e")
    if not isinstance(n_b64, str) or not isinstance(e_b64, str):
        raise AuthVerificationError("Malformed RSA JWK parameters")
    n = int.from_bytes(_b64url_decode(n_b64), "big")
    e = int.from_bytes(_b64url_decode(e_b64), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


class ClerkJWKSClient:
    """Async JWKS fetcher with TTL caching and debounced unknown-`kid` refresh."""

    def __init__(
        self,
        jwks_url: str,
        *,
        ttl_seconds: float = _JWKS_CACHE_TTL_SECONDS,
        refresh_debounce_seconds: float = _JWKS_REFRESH_DEBOUNCE_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._jwks_url = jwks_url
        self._ttl_seconds = ttl_seconds
        self._refresh_debounce_seconds = refresh_debounce_seconds
        self._http_client = http_client
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched_at: float = 0.0

    @property
    def is_cached(self) -> bool:
        return bool(self._keys)

    async def get_signing_key(self, kid: str) -> rsa.RSAPublicKey:
        """Return RSA public key for `kid`, refreshing cache on expiry or debounced miss."""
        now = time.monotonic()
        cache_expired = (now - self._fetched_at) >= self._ttl_seconds
        if not self._keys or cache_expired:
            await self._refresh()
        key = self._keys.get(kid)
        if key is not None:
            return key
        if (time.monotonic() - self._fetched_at) >= self._refresh_debounce_seconds:
            await self._refresh()
            key = self._keys.get(kid)
            if key is not None:
                return key
        raise AuthVerificationError("JWT signing key not found in JWKS")

    async def _refresh(self) -> None:
        if not self._jwks_url:
            raise AuthVerificationError("CLERK_JWKS_URL is not configured")
        close_client = False
        client = self._http_client
        if client is None:
            client = httpx.AsyncClient(timeout=10.0)
            close_client = True
        try:
            resp = await client.get(self._jwks_url)
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:
            logger.warning("clerk_jwks_fetch_failed", error_type=type(exc).__name__)
            raise AuthVerificationError("Unable to fetch Clerk JWKS") from exc
        finally:
            if close_client:
                await client.aclose()

        raw_keys = body.get("keys") if isinstance(body, dict) else None
        if not isinstance(raw_keys, list):
            raise AuthVerificationError("Invalid JWKS response format")
        parsed: dict[str, rsa.RSAPublicKey] = {}
        for entry in raw_keys:
            if isinstance(entry, dict) and isinstance(entry.get("kid"), str):
                parsed[entry["kid"]] = _jwk_to_rsa_public_key(entry)
        self._keys = parsed
        self._fetched_at = time.monotonic()


def verify_jwt_with_public_key(
    token: str,
    public_key: rsa.RSAPublicKey,
    *,
    issuer: str,
    authorized_parties: frozenset[str] = frozenset(),
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Verify RS256 signature and standard claims (`exp`, `nbf`, `iss`, `azp`, `sub`)."""
    parts = token.split(".")
    if len(parts) != 3:
        raise AuthVerificationError("Malformed JWT structure")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(sig_b64)
    except Exception as exc:
        raise AuthVerificationError("Malformed JWT encoding") from exc

    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise AuthVerificationError("Malformed JWT JSON")
    if header.get("alg") != "RS256":
        raise AuthVerificationError("Unsupported JWT algorithm")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise AuthVerificationError("Invalid JWT signature") from exc

    now = time.time() if now_epoch is None else now_epoch
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or (now - _CLOCK_SKEW_LEEWAY_SECONDS) >= exp:
        raise AuthVerificationError("JWT has expired")
    nbf = payload.get("nbf")
    if isinstance(nbf, (int, float)) and (now + _CLOCK_SKEW_LEEWAY_SECONDS) < nbf:
        raise AuthVerificationError("JWT is not yet valid")

    expected_iss = issuer.rstrip("/")
    token_iss = str(payload.get("iss", "")).rstrip("/")
    if not expected_iss or token_iss != expected_iss:
        raise AuthVerificationError("Invalid JWT issuer")

    if authorized_parties:
        azp = payload.get("azp")
        if not isinstance(azp, str) or azp.rstrip("/") not in authorized_parties:
            raise AuthVerificationError("Unauthorized JWT party (azp)")

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise AuthVerificationError("Missing JWT sub claim")
    return payload


def extract_jwt_kid(token: str) -> str:
    """Extract `kid` header without trusting token claims."""
    parts = token.split(".")
    if len(parts) != 3:
        raise AuthVerificationError("Malformed JWT structure")
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
    except Exception as exc:
        raise AuthVerificationError("Malformed JWT header") from exc
    if not isinstance(header, dict) or not isinstance(header.get("kid"), str) or not header["kid"]:
        raise AuthVerificationError("Missing JWT kid header")
    return str(header["kid"])


def _parse_csv_set(raw: str) -> frozenset[str]:
    return frozenset(item.strip().rstrip("/") for item in raw.split(",") if item.strip())


def _is_admin_clerk_user(settings: Settings, clerk_user_id: str) -> bool:
    admins = {item.strip() for item in settings.ADMIN_CLERK_USER_IDS.split(",") if item.strip()}
    return clerk_user_id in admins


def _legacy_tenant(settings: Settings) -> AuthenticatedTenant:
    try:
        legacy_id = UUID(settings.DEFAULT_LEGACY_TENANT_ID)
    except ValueError:
        legacy_id = LEGACY_TENANT_UUID
    return AuthenticatedTenant(
        user_id=legacy_id,
        clerk_user_id="legacy_single_tenant",
        email="legacy@local.invalid",
        country=settings.CANDIDATE_COUNTRY,
        timezone=settings.CANDIDATE_TIMEZONE,
        working_hours=settings.CANDIDATE_WORKING_HOURS,
        plan="managed",
        onboarding_completed=True,
        is_admin=True,
    )


async def _get_or_provision_user(
    session: AsyncSession,
    *,
    clerk_user_id: str,
    email: str,
    full_name: str | None = None,
    avatar_url: str | None = None,
) -> UserRow:
    """Look up user by `clerk_user_id`, lazily provisioning once without resurrecting deleted rows."""
    stmt = select(UserRow).where(UserRow.clerk_user_id == clerk_user_id)
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is not None:
        return row

    insert_stmt = (
        pg_insert(UserRow)
        .values(
            user_id=uuid4(),
            clerk_user_id=clerk_user_id,
            email=email or "unknown@clerk.invalid",
            full_name=full_name,
            avatar_url=avatar_url,
            plan="free",
            status="active",
        )
        .on_conflict_do_nothing(index_elements=[UserRow.clerk_user_id])
    )
    await session.execute(insert_stmt)
    await session.commit()

    refreshed = (await session.execute(stmt)).scalar_one_or_none()
    if refreshed is None:
        raise AuthVerificationError("Unable to provision tenant user")
    return refreshed


def _get_jwks_client(request: Request, settings: Settings) -> ClerkJWKSClient:
    client: ClerkJWKSClient | None = getattr(request.app.state, "clerk_jwks_client", None)
    if client is None:
        jwks_url = (
            settings.CLERK_JWKS_URL.strip()
            or f"{settings.CLERK_ISSUER.rstrip('/')}/.well-known/jwks.json"
        )
        client = ClerkJWKSClient(jwks_url)
        request.app.state.clerk_jwks_client = client
    return client


async def get_db_session(request: Request) -> AsyncSession:
    """Yield a request-scoped SQLAlchemy AsyncSession from app state."""
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        return session


async def get_current_tenant(
    request: Request,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AuthenticatedTenant:
    """Resolve and verify the authenticated tenant for the incoming FastAPI request."""
    app_settings: Settings = getattr(request.app.state, "settings", settings)
    if app_settings.AUTH_MODE == "single_tenant":
        tenant = _legacy_tenant(app_settings)
        structlog.contextvars.bind_contextvars(user_id=str(tenant.user_id))
        return tenant

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Bearer token",
        )
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer token",
        )

    jwks_client = _get_jwks_client(request, app_settings)
    try:
        kid = extract_jwt_kid(token)
        public_key = await jwks_client.get_signing_key(kid)
        claims = verify_jwt_with_public_key(
            token,
            public_key,
            issuer=app_settings.CLERK_ISSUER,
            authorized_parties=_parse_csv_set(app_settings.CLERK_AUTHORIZED_PARTIES),
        )
    except AuthVerificationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    clerk_user_id = str(claims["sub"])
    email = str(claims.get("email") or "unknown@clerk.invalid")
    full_name = str(claims["name"]) if isinstance(claims.get("name"), str) else None
    avatar_url = str(claims["picture"]) if isinstance(claims.get("picture"), str) else None

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        user = await _get_or_provision_user(
            session,
            clerk_user_id=clerk_user_id,
            email=email,
            full_name=full_name,
            avatar_url=avatar_url,
        )

    if user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Account is {user.status}",
        )

    structlog.contextvars.bind_contextvars(user_id=str(user.user_id))
    return AuthenticatedTenant(
        user_id=user.user_id,
        clerk_user_id=user.clerk_user_id,
        email=user.email,
        country=user.country,
        timezone=user.timezone,
        working_hours=user.working_hours,
        plan=user.plan,
        onboarding_completed=user.onboarding_completed_at is not None,
        is_admin=_is_admin_clerk_user(app_settings, user.clerk_user_id),
    )
