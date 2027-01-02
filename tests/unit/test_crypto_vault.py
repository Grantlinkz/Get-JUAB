"""Unit tests for AES-256-GCM BYOK encryption vault and sensitive fact storage."""

from __future__ import annotations

import base64
import os
from uuid import uuid4

import pytest

from src.core.crypto import (
    CryptoVaultError,
    build_keyring,
    decrypt_api_key,
    decrypt_sensitive_facts,
    encrypt_api_key,
    encrypt_sensitive_facts,
    mask_api_key,
    parse_master_key,
    scrub_secret_from_error,
    validate_key_format,
    validate_provider,
)


def _gen_key_b64() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def test_encrypt_decrypt_roundtrip_and_unique_nonce() -> None:
    user_id = uuid4()
    key_b64 = _gen_key_b64()
    raw_key = parse_master_key(key_b64)
    keyring = build_keyring(key_b64, current_version=1)
    secret = "sk-proj-1234567890abcdefghij9876"

    blob1 = encrypt_api_key(secret, user_id=user_id, provider="openai", master_key=raw_key)
    blob2 = encrypt_api_key(secret, user_id=user_id, provider="openai", master_key=raw_key)

    assert blob1.nonce != blob2.nonce
    assert blob1.ciphertext != blob2.ciphertext
    assert blob1.fingerprint_last4 == "9876"
    assert decrypt_api_key(blob1, user_id=user_id, provider="openai", keyring=keyring) == secret
    assert decrypt_api_key(blob2, user_id=user_id, provider="openai", keyring=keyring) == secret


def test_aad_mismatch_fails_closed() -> None:
    user_a = uuid4()
    user_b = uuid4()
    key_b64 = _gen_key_b64()
    raw_key = parse_master_key(key_b64)
    keyring = build_keyring(key_b64, current_version=1)
    secret = "sk-ant-api03-abcdefghijklmnop1234"

    blob = encrypt_api_key(secret, user_id=user_a, provider="anthropic", master_key=raw_key)

    with pytest.raises(CryptoVaultError, match="AAD mismatch"):
        decrypt_api_key(blob, user_id=user_b, provider="anthropic", keyring=keyring)

    with pytest.raises(CryptoVaultError, match="AAD mismatch"):
        decrypt_api_key(blob, user_id=user_a, provider="openai", keyring=keyring)


def test_key_rotation_with_previous_master_keys() -> None:
    user_id = uuid4()
    old_b64 = _gen_key_b64()
    new_b64 = _gen_key_b64()
    old_raw = parse_master_key(old_b64)
    secret = "AIzaSyD-example-gemini-key-5678"

    old_blob = encrypt_api_key(
        secret, user_id=user_id, provider="gemini", master_key=old_raw, key_version=1
    )
    keyring = build_keyring(new_b64, previous_keys=f"1:{old_b64}", current_version=2)

    assert decrypt_api_key(old_blob, user_id=user_id, provider="gemini", keyring=keyring) == secret


def test_provider_allowlist_rejects_unbenchmarked() -> None:
    for bad in ("openrouter", "groq", "deepseek", "mistral", "serper", "resend"):
        with pytest.raises(CryptoVaultError, match="Unsupported BYOK provider"):
            validate_provider(bad)
    assert validate_provider("OpenAI") == "openai"
    assert validate_provider("anthropic") == "anthropic"
    assert validate_provider("GEMINI") == "gemini"


def test_validate_key_format_and_masking_and_scrub() -> None:
    with pytest.raises(CryptoVaultError):
        validate_key_format("openai", "")
    with pytest.raises(CryptoVaultError):
        validate_key_format("openai", "short")
    with pytest.raises(CryptoVaultError):
        validate_key_format("openai", "sk-proj has spaces in key")

    secret = "sk-proj-supersecretvalue9999"
    assert mask_api_key(secret) == "sk-...9999"
    assert "supersecret" not in mask_api_key(secret)
    assert mask_api_key("AIzaSyABC1234567890WXYZ") == "AI...WXYZ"

    err = f"401 Unauthorized for key {secret} against api.openai.com"
    scrubbed = scrub_secret_from_error(err, secret)
    assert secret not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_sensitive_facts_roundtrip_and_tenant_binding() -> None:
    user_a = uuid4()
    user_b = uuid4()
    key_b64 = _gen_key_b64()
    raw_key = parse_master_key(key_b64)
    keyring = build_keyring(key_b64, current_version=1)
    payload = {"desired_salary_usd": 90000, "visa_sponsorship_required": True}

    ct, nonce, ver = encrypt_sensitive_facts(payload, user_id=user_a, master_key=raw_key)
    assert decrypt_sensitive_facts(ct, nonce, ver, user_id=user_a, keyring=keyring) == payload

    with pytest.raises(CryptoVaultError):
        decrypt_sensitive_facts(ct, nonce, ver, user_id=user_b, keyring=keyring)


def test_parse_master_key_rejects_wrong_length() -> None:
    too_short = base64.b64encode(b"short").decode("ascii")
    with pytest.raises(CryptoVaultError, match="32 bytes"):
        parse_master_key(too_short)
    with pytest.raises(CryptoVaultError, match="not valid base64"):
        parse_master_key("!!!not-base64!!!")
