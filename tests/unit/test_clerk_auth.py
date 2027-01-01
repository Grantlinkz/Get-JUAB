"""Unit tests for Clerk RS256 JWT verification, Svix webhook HMAC, and startup config."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from src.core.auth import (
    AuthVerificationError,
    extract_jwt_kid,
    verify_jwt_with_public_key,
)
from src.core.config import Settings, validate_startup_config
from src.interfaces.clerk_webhook import verify_svix_signature


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_rs256(
    private_key: rsa.RSAPrivateKey,
    payload: dict[str, object],
    *,
    kid: str = "kid-1",
    alg: str = "RS256",
) -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def test_verify_valid_and_invalid_rs256_jwt() -> None:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = priv.public_key()
    now = 1_800_000_000.0
    iss = "https://clerk.example.dev"

    token = _sign_rs256(
        priv,
        {
            "sub": "user_123",
            "iss": iss,
            "azp": "https://app.example.com",
            "exp": now + 300,
            "nbf": now - 10,
        },
        kid="k-abc",
    )
    assert extract_jwt_kid(token) == "k-abc"
    claims = verify_jwt_with_public_key(
        token,
        pub,
        issuer=iss,
        authorized_parties=frozenset({"https://app.example.com"}),
        now_epoch=now,
    )
    assert claims["sub"] == "user_123"

    # Expired token fails closed
    expired = _sign_rs256(priv, {"sub": "user_123", "iss": iss, "exp": now - 120})
    with pytest.raises(AuthVerificationError, match="expired"):
        verify_jwt_with_public_key(expired, pub, issuer=iss, now_epoch=now)

    # Wrong issuer fails closed
    wrong_iss = _sign_rs256(priv, {"sub": "user_123", "iss": "https://evil.dev", "exp": now + 300})
    with pytest.raises(AuthVerificationError, match="issuer"):
        verify_jwt_with_public_key(wrong_iss, pub, issuer=iss, now_epoch=now)

    # Wrong azp fails closed
    with pytest.raises(AuthVerificationError, match="azp"):
        verify_jwt_with_public_key(
            token,
            pub,
            issuer=iss,
            authorized_parties=frozenset({"https://other.example.com"}),
            now_epoch=now,
        )


def test_verify_svix_signature_roundtrip() -> None:
    raw_secret = os.urandom(32)
    secret = "whsec_" + base64.b64encode(raw_secret).decode("ascii")
    payload = b'{"type":"user.created","data":{"id":"user_abc"}}'
    svix_id = "msg_12345"
    now = int(time.time())
    svix_ts = str(now)
    signed = f"{svix_id}.{svix_ts}.".encode() + payload
    sig = base64.b64encode(hmac.new(raw_secret, signed, hashlib.sha256).digest()).decode("ascii")

    assert verify_svix_signature(
        payload=payload,
        svix_id=svix_id,
        svix_timestamp=svix_ts,
        svix_signature=f"v1,{sig}",
        secret=secret,
        now_epoch=float(now),
    )
    assert not verify_svix_signature(
        payload=payload + b" ",
        svix_id=svix_id,
        svix_timestamp=svix_ts,
        svix_signature=f"v1,{sig}",
        secret=secret,
        now_epoch=float(now),
    )
    assert not verify_svix_signature(
        payload=payload,
        svix_id=svix_id,
        svix_timestamp=str(now - 900),
        svix_signature=f"v1,{sig}",
        secret=secret,
        now_epoch=float(now),
    )


def test_startup_fail_fast_clerk_mode() -> None:
    bad_cfg = Settings(AUTH_MODE="clerk", CLERK_ISSUER="", BYOK_MASTER_KEY="")
    with pytest.raises(ValueError, match="CLERK_ISSUER"):
        validate_startup_config(bad_cfg)

    bad_key_cfg = Settings(
        AUTH_MODE="clerk",
        CLERK_ISSUER="https://clerk.example.dev",
        BYOK_MASTER_KEY="bm90LTMyLWJ5dGVz",
    )
    with pytest.raises(ValueError, match="32 bytes"):
        validate_startup_config(bad_key_cfg)

    good_cfg = Settings(
        AUTH_MODE="clerk",
        CLERK_ISSUER="https://clerk.example.dev",
        BYOK_MASTER_KEY=base64.b64encode(os.urandom(32)).decode("ascii"),
    )
    validate_startup_config(good_cfg)

    # Single-tenant mode skips Clerk startup requirement
    validate_startup_config(Settings(AUTH_MODE="single_tenant"))
