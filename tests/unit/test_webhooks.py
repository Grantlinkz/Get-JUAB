"""Unit tests for Svix v1 Resend webhook signature and replay verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

import pytest
from fastapi import HTTPException

from src.interfaces.webhooks import verify_svix_signature


def _sign(svix_id: str, ts: int, body: bytes, raw_key: bytes) -> str:
    payload = f"{svix_id}.{ts}.{body.decode('utf-8')}".encode()
    digest = hmac.new(raw_key, payload, hashlib.sha256).digest()
    return f"v1,{base64.b64encode(digest).decode('ascii')}"


def test_svix_signature_accepts_valid_request() -> None:
    raw_key = b"super_secret_32_bytes_key_value!"
    secret = f"whsec_{base64.b64encode(raw_key).decode('ascii')}"
    body = b'{"type":"email.delivered","data":{"email_id":"re_123"}}'
    now = int(time.time())
    sig = _sign("msg_1", now, body, raw_key)

    verify_svix_signature(
        headers={
            "svix-id": "msg_1",
            "svix-timestamp": str(now),
            "svix-signature": sig,
        },
        body=body,
        secret=secret,
        now_epoch=float(now + 10),
    )


def test_svix_signature_rejects_tampered_replay_or_missing_headers() -> None:
    raw_key = b"super_secret_32_bytes_key_value!"
    secret = f"whsec_{base64.b64encode(raw_key).decode('ascii')}"
    body = b'{"type":"email.bounced","data":{"email_id":"re_456"}}'
    now = 1_700_000_000
    sig = _sign("msg_2", now, body, raw_key)

    # Wrong signature
    with pytest.raises(HTTPException) as exc:
        verify_svix_signature(
            headers={"svix-id": "msg_2", "svix-timestamp": str(now), "svix-signature": "v1,bad"},
            body=body,
            secret=secret,
            now_epoch=float(now),
        )
    assert exc.value.status_code == 401

    # Replay outside 5-minute tolerance
    with pytest.raises(HTTPException) as exc_replay:
        verify_svix_signature(
            headers={"svix-id": "msg_2", "svix-timestamp": str(now), "svix-signature": sig},
            body=body,
            secret=secret,
            now_epoch=float(now + 301),
        )
    assert exc_replay.value.status_code == 401

    # Missing headers
    with pytest.raises(HTTPException) as exc_missing:
        verify_svix_signature(headers={}, body=body, secret=secret, now_epoch=float(now))
    assert exc_missing.value.status_code == 401


@pytest.mark.asyncio
async def test_webhook_skips_bounced_acceptance_and_ignores_stale_bounce_for_replacement() -> None:
    """Acceptance does not revive BOUNCED outbox; stale bounce does not reset replacement job."""
    from datetime import UTC, datetime
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from src.core.db import EmailOutboxRow, JobRow
    from src.core.schemas.domain import JobState
    from src.interfaces.webhooks import ResendWebhookEvent, process_resend_webhook_event

    job_id = uuid4()
    now = datetime.now(UTC)
    job = MagicMock(
        spec=JobRow,
        job_id=job_id,
        state=JobState.NO_CHANNEL.value,
        channel="resend_email",
        recipient_email="old@acme.com",
        trace_id="trace-wh-1",
    )
    bounced_outbox = EmailOutboxRow(
        outbox_id=uuid4(),
        job_id=job_id,
        idempotency_key=f"juab-email-{job_id}",
        message_id=f"<juab-{job_id}@apply.yourdomain.com>",
        recipient_email="old@acme.com",
        subject="Hello",
        status="BOUNCED",
        resend_email_id="re_old_1",
        created_at=now,
        updated_at=now,
    )

    def _exec(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        sql = str(stmt)
        if "bounce_suppression" in sql:
            return MagicMock(scalar_one_or_none=lambda: None)
        if (
            "email_outbox" in sql
            and "outbox_id" in sql
            and "WHERE email_outbox.resend_email_id" in sql
        ):
            row = MagicMock(outbox_id=bounced_outbox.outbox_id, job_id=job_id)
            return MagicMock(first=lambda: row)
        if "email_outbox" in sql:
            return MagicMock(scalar_one_or_none=lambda: bounced_outbox)
        return MagicMock(scalar_one_or_none=lambda: job)

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_exec)

    # 1. Delayed email.delivered for BOUNCED outbox must keep job in NO_CHANNEL and outbox BOUNCED.
    delivered_event = ResendWebhookEvent.model_validate(
        {"type": "email.delivered", "data": {"email_id": "re_old_1"}}
    )
    await process_resend_webhook_event(session, delivered_event)
    assert bounced_outbox.status == "BOUNCED"
    assert job.state == JobState.NO_CHANNEL.value

    # 2. Duplicate bounce for old_outbox must not move replacement SUBMITTED job back to NO_CHANNEL.
    job.state = JobState.SUBMITTED.value
    job.recipient_email = "new@acme.com"
    bounce_event = ResendWebhookEvent.model_validate(
        {"type": "email.bounced", "data": {"email_id": "re_old_1", "to": ["old@acme.com"]}}
    )
    await process_resend_webhook_event(session, bounce_event)
    assert bounced_outbox.status == "BOUNCED"
    assert job.state == JobState.SUBMITTED.value
