"""Signed Resend webhook handler (Svix v1 HMAC-SHA256 verification)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import LEGACY_TENANT_UUID, BounceSuppressionRow, EmailOutboxRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState
from src.queue.state_machine import reconcile_accepted_outbox_job, transition_job_state

logger = get_logger(__name__)

router = APIRouter(tags=["webhooks"])


class ResendWebhookAck(BaseModel):
    """Webhook acknowledgment payload matching OpenAPI 3.1."""

    model_config = ConfigDict(extra="forbid")
    received: bool = True


class ResendWebhookData(BaseModel):
    """Subset of Resend webhook `data` object."""

    model_config = ConfigDict(extra="allow")
    email_id: str | None = None
    to: list[str] = Field(default_factory=list)
    bounce: dict[str, Any] | None = None


class ResendWebhookEvent(BaseModel):
    """Resend webhook event envelope."""

    model_config = ConfigDict(extra="allow")
    type: str
    data: ResendWebhookData


def verify_svix_signature(
    *,
    headers: Mapping[str, str],
    body: bytes,
    secret: str,
    tolerance_seconds: int = 300,
    now_epoch: float | None = None,
) -> None:
    """Verify Svix v1 webhook signature and replay window (`<= 5 min`)."""
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook secret not configured",
        )

    lowered = {k.lower(): v for k, v in headers.items()}
    svix_id = lowered.get("svix-id", "").strip()
    svix_timestamp = lowered.get("svix-timestamp", "").strip()
    svix_signature = lowered.get("svix-signature", "").strip()

    if not svix_id or not svix_timestamp or not svix_signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Svix signature headers",
        )

    try:
        ts = int(svix_timestamp)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Svix timestamp",
        ) from exc

    reference_time = time.time() if now_epoch is None else now_epoch
    if abs(reference_time - ts) > tolerance_seconds:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook timestamp outside replay tolerance",
        )

    raw_secret = secret[6:] if secret.startswith("whsec_") else secret
    try:
        secret_bytes = base64.b64decode(raw_secret, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook secret encoding",
        ) from exc

    signed_content = f"{svix_id}.{svix_timestamp}.".encode() + body
    expected_digest = hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()
    expected_b64 = base64.b64encode(expected_digest).decode("ascii")

    candidates = [
        part.split(",", 1)[1]
        for part in svix_signature.split()
        if part.startswith("v1,") and "," in part
    ]
    if not any(hmac.compare_digest(expected_b64, candidate) for candidate in candidates):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )


async def process_resend_webhook_event(
    session: AsyncSession,
    event: ResendWebhookEvent,
) -> None:
    """Apply a verified Resend webhook event to `email_outbox`, `bounce_suppression`, and `jobs`."""
    resend_email_id = event.data.email_id
    outbox_ref: tuple[UUID, UUID] | None = None
    if resend_email_id:
        row_ref = (
            await session.execute(
                select(EmailOutboxRow.outbox_id, EmailOutboxRow.job_id).where(
                    EmailOutboxRow.resend_email_id == resend_email_id
                )
            )
        ).first()
        if row_ref is not None:
            outbox_ref = (row_ref.outbox_id, row_ref.job_id)

    now = datetime.now(UTC)
    event_type = event.type.lower()
    job: JobRow | None = None
    outbox: EmailOutboxRow | None = None

    if event_type in {"email.sent", "email.delivered"}:
        if outbox_ref is not None:
            outbox_id, job_id = outbox_ref
            job = (
                await session.execute(
                    select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            outbox = (
                await session.execute(
                    select(EmailOutboxRow)
                    .where(EmailOutboxRow.outbox_id == outbox_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if outbox is not None:
                if outbox.status not in {"CONFIRMED", "BOUNCED"}:
                    outbox.status = "SENT"
                outbox.sent_at = outbox.sent_at or now
                outbox.updated_at = now
                if (
                    job is not None
                    and outbox.status != "BOUNCED"
                    and job.channel == "resend_email"
                    and (job.recipient_email or "").strip().lower() == outbox.recipient_email
                ):
                    if job.state in {JobState.SENDING.value, JobState.SUBMIT_UNKNOWN.value}:
                        await transition_job_state(
                            session,
                            job.job_id,
                            JobState.SUBMITTED,
                            stage="resend_webhook_delivered",
                            clear_lease=True,
                            channel="resend_email",
                        )
                    elif job.state in {
                        JobState.FAILED.value,
                        JobState.NO_CHANNEL.value,
                        JobState.RETRY.value,
                    }:
                        await reconcile_accepted_outbox_job(
                            session,
                            job,
                            JobState.SUBMITTED,
                            stage="resend_webhook_delivered",
                        )
        return

    if event_type in {"email.bounced", "email.complained"}:
        if outbox_ref is not None:
            outbox_id, job_id = outbox_ref
            job = (
                await session.execute(
                    select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            outbox = (
                await session.execute(
                    select(EmailOutboxRow)
                    .where(EmailOutboxRow.outbox_id == outbox_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()

        recipients = [r.strip().lower() for r in event.data.to if r.strip()]
        if outbox is not None and not recipients:
            recipients = [outbox.recipient_email.strip().lower()]

        bounce_info = event.data.bounce or {}
        reason = str(bounce_info.get("message") or event_type)
        bounce_type = str(bounce_info.get("type") or event_type)

        if outbox is not None and outbox.user_id != LEGACY_TENANT_UUID:
            owner_user_id = outbox.user_id
        elif job is not None:
            owner_user_id = job.user_id
        elif outbox is not None:
            owner_user_id = outbox.user_id
        else:
            owner_user_id = LEGACY_TENANT_UUID
        for recipient in recipients:
            stmt = (
                pg_insert(BounceSuppressionRow)
                .values(
                    suppression_id=uuid4(),
                    user_id=owner_user_id,
                    recipient_email=recipient,
                    reason=reason,
                    bounce_type=bounce_type,
                    source_job_id=outbox.job_id if outbox is not None else None,
                    suppressed_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        BounceSuppressionRow.user_id,
                        BounceSuppressionRow.recipient_email,
                    ]
                )
            )
            await session.execute(stmt)

        if outbox is not None:
            outbox.status = "BOUNCED"
            outbox.last_error = event_type
            outbox.updated_at = now
            if (
                job is not None
                and job.channel == "resend_email"
                and (job.recipient_email or "").strip().lower() == outbox.recipient_email
                and job.state in {JobState.SENDING.value, JobState.SUBMITTED.value}
            ):
                await transition_job_state(
                    session,
                    job.job_id,
                    JobState.NO_CHANNEL,
                    stage="resend_webhook_bounce",
                    clear_lease=True,
                )
        return

    logger.info("resend_webhook_event_observed", event_type=event_type, stage="resend_webhook")


@router.post("/v1/webhooks/resend", response_model=ResendWebhookAck)
async def handle_resend_webhook(request: Request) -> ResendWebhookAck:
    """Verify Svix v1 signature and process Resend email lifecycle webhook events."""
    body = await request.body()
    settings = request.app.state.settings
    verify_svix_signature(
        headers=request.headers,
        body=body,
        secret=settings.RESEND_WEBHOOK_SECRET,
    )
    try:
        event = ResendWebhookEvent.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid Resend webhook payload",
        ) from exc
    session_factory = request.app.state.session_factory
    async with session_factory() as session, session.begin():
        await process_resend_webhook_event(session, event)
    return ResendWebhookAck(received=True)
