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
