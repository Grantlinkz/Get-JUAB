"""Idempotent Clerk webhook handler with Svix HMAC-SHA256 signature verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.core.db import (
    BillingWebhookEventRow,
    CandidateFactsRow,
    SubscriptionRow,
    UserApiKeyRow,
    UserRow,
)
from src.core.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])

_SVIX_TOLERANCE_SECONDS = 300


def verify_svix_signature(
    *,
    payload: bytes,
    svix_id: str,
    svix_timestamp: str,
    svix_signature: str,
    secret: str,
    now_epoch: float | None = None,
) -> bool:
    """Verify Clerk/Svix webhook HMAC-SHA256 signature per Svix specification."""
    if not (svix_id and svix_timestamp and svix_signature and secret):
        return False
    try:
        ts_int = int(svix_timestamp)
    except ValueError:
        return False
    now = time.time() if now_epoch is None else now_epoch
    if abs(now - ts_int) > _SVIX_TOLERANCE_SECONDS:
        return False

    raw_secret_b64 = secret.removeprefix("whsec_").strip()
    try:
        key_bytes = base64.b64decode(raw_secret_b64)
    except Exception:
        return False

    signed_content = f"{svix_id}.{svix_timestamp}.".encode() + payload
    expected = base64.b64encode(
        hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
    ).decode("ascii")
    for part in svix_signature.split(" "):
        if "," not in part:
            continue
        version, sig_value = part.split(",", 1)
        if version == "v1" and hmac.compare_digest(expected, sig_value.strip()):
            return True
    return False


def _extract_primary_email(data: dict[str, Any]) -> str:
    addresses = data.get("email_addresses")
    primary_id = data.get("primary_email_address_id")
    if isinstance(addresses, list):
        for entry in addresses:
            if isinstance(entry, dict) and entry.get("id") == primary_id:
                addr = entry.get("email_address")
                if isinstance(addr, str) and addr.strip():
                    return addr.strip().lower()
        for entry in addresses:
            if isinstance(entry, dict) and isinstance(entry.get("email_address"), str):
                return str(entry["email_address"]).strip().lower()
    return "unknown@clerk.invalid"


def _extract_full_name(data: dict[str, Any]) -> str | None:
    first = str(data.get("first_name") or "").strip()
    last = str(data.get("last_name") or "").strip()
    combined = f"{first} {last}".strip()
    return combined or None


@router.post("/clerk")
async def handle_clerk_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> dict[str, str]:
    """Process Clerk `user.created`, `user.updated`, and `user.deleted` events idempotently."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    body = await request.body()
    svix_id = request.headers.get("svix-id", "")
    svix_ts = request.headers.get("svix-timestamp", "")
    svix_sig = request.headers.get("svix-signature", "")

    if not verify_svix_signature(
        payload=body,
        svix_id=svix_id,
        svix_timestamp=svix_ts,
        svix_signature=svix_sig,
        secret=cfg.CLERK_WEBHOOK_SECRET,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Clerk webhook signature",
        )

    try:
        event = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid JSON payload",
        ) from exc

    event_type = str(event.get("type") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    clerk_user_id = str(data.get("id") or "").strip()
    if not clerk_user_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Missing data.id in Clerk webhook",
        )

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        dedup_res = await session.execute(
            pg_insert(BillingWebhookEventRow)
            .values(
                event_pk=uuid4(),
                gateway="clerk",
                event_id=svix_id,
                event_type=event_type[:80],
            )
            .on_conflict_do_nothing(
                index_elements=[BillingWebhookEventRow.gateway, BillingWebhookEventRow.event_id]
            )
            .returning(BillingWebhookEventRow.event_pk)
        )
        if dedup_res.scalar_one_or_none() is None:
            await session.rollback()
            return {"status": "duplicate_ignored"}

        if event_type in ("user.created", "user.updated"):
            email = _extract_primary_email(data)
            full_name = _extract_full_name(data)
            avatar_url = data.get("image_url") if isinstance(data.get("image_url"), str) else None
            existing = (
                await session.execute(select(UserRow).where(UserRow.clerk_user_id == clerk_user_id))
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    UserRow(
                        user_id=uuid4(),
                        clerk_user_id=clerk_user_id,
                        email=email,
                        full_name=full_name,
                        avatar_url=avatar_url,
                        plan="free",
                        status="active",
                    )
                )
            elif existing.status != "deleted":
                existing.email = email
                existing.full_name = full_name
                existing.avatar_url = avatar_url

        elif event_type == "user.deleted":
            existing = (
                await session.execute(select(UserRow).where(UserRow.clerk_user_id == clerk_user_id))
            ).scalar_one_or_none()
            if existing is not None:
                existing.status = "deleted"
                existing.deleted_at = datetime.now(UTC)
                await session.execute(
                    delete(UserApiKeyRow).where(UserApiKeyRow.user_id == existing.user_id)
                )
                await session.execute(
                    delete(CandidateFactsRow).where(CandidateFactsRow.user_id == existing.user_id)
                )
                # Retain financial audit records anonymized (`user_id = NULL`).
                await session.execute(
                    update(SubscriptionRow)
                    .where(SubscriptionRow.user_id == existing.user_id)
                    .values(user_id=None)
                )
                logger.info("clerk_user_deleted_purged_secrets", user_id=str(existing.user_id))

        await session.commit()
    return {"status": "processed"}
