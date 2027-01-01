"""AES-256-GCM encryption vault for BYOK LLM API keys and sensitive candidate facts."""

from __future__ import annotations

import base64
import binascii
import json
import os
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BYOK_ALLOWED_PROVIDERS: frozenset[str] = frozenset({"openai", "anthropic", "gemini"})

BENCHMARKED_MODELS_BY_PROVIDER: dict[str, tuple[str, ...]] = {
    "openai": (
        "openai/gpt-4o-mini",
        "openai/gpt-4o",
        "openai/gpt-4.1-mini",
        "openai/gpt-4.1",
        "openai/o4-mini",
    ),
    "anthropic": (
        "anthropic/claude-3-5-haiku-latest",
        "anthropic/claude-3-5-sonnet-latest",
        "anthropic/claude-3-7-sonnet-latest",
    ),
    "gemini": (
        "gemini/gemini-2.0-flash",
        "gemini/gemini-2.5-flash",
        "gemini/gemini-2.5-pro",
    ),
}

ALL_BENCHMARKED_MODELS: frozenset[str] = frozenset(
    model for models in BENCHMARKED_MODELS_BY_PROVIDER.values() for model in models
)

_NONCE_SIZE_BYTES = 12
_KEY_SIZE_BYTES = 32
_MIN_KEY_LENGTH = 16


class CryptoVaultError(ValueError):
    """Sanitized error raised on invalid keys, bad AAD, or decryption failure."""


@dataclass(frozen=True, slots=True)
class EncryptedKeyBlob:
    """Encrypted payload and metadata persisted in PostgreSQL (`BYTEA`)."""

    ciphertext: bytes
    nonce: bytes
    key_version: int
    fingerprint_last4: str


def _build_aad(user_id: UUID, scope: str, key_version: int) -> bytes:
    """Bind ciphertext strictly to tenant ID, scope/provider, and key version."""
    return f"{user_id}:{scope}:v{key_version}".encode()


def parse_master_key(encoded: str) -> bytes:
    """Decode and validate a base64-encoded 32-byte AES-256 master key."""
    cleaned = encoded.strip()
    if not cleaned:
        raise CryptoVaultError("BYOK_MASTER_KEY is empty")
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CryptoVaultError("BYOK_MASTER_KEY is not valid base64") from exc
    if len(raw) != _KEY_SIZE_BYTES:
        raise CryptoVaultError(
            f"BYOK_MASTER_KEY must decode to exactly {_KEY_SIZE_BYTES} bytes (got {len(raw)})"
        )
    return raw


def build_keyring(
    current_key: str,
    previous_keys: str = "",
    *,
    current_version: int = 1,
) -> dict[int, bytes]:
    """Construct `{key_version: raw_32_bytes}` keyring supporting zero-downtime rotation."""
    keyring: dict[int, bytes] = {current_version: parse_master_key(current_key)}
    cleaned_prev = previous_keys.strip()
    if not cleaned_prev:
        return keyring
    for entry in cleaned_prev.split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" not in item:
            raise CryptoVaultError("BYOK_PREVIOUS_MASTER_KEYS entries must match version:base64")
        version_str, b64_key = item.split(":", 1)
        try:
            version = int(version_str.strip())
        except ValueError as exc:
            raise CryptoVaultError("BYOK_PREVIOUS_MASTER_KEYS version must be an integer") from exc
        if version < 1:
            raise CryptoVaultError("BYOK_PREVIOUS_MASTER_KEYS version must be >= 1")
        if version in keyring:
            raise CryptoVaultError(f"Duplicate key version {version} in keyring")
        keyring[version] = parse_master_key(b64_key)
    return keyring


def validate_provider(provider: str) -> str:
    """Validate provider is in the benchmarked v1.2 BYOK allowlist."""
    normalized = provider.strip().lower()
    if normalized not in BYOK_ALLOWED_PROVIDERS:
        allowed = ", ".join(sorted(BYOK_ALLOWED_PROVIDERS))
        raise CryptoVaultError(
            f"Unsupported BYOK provider '{normalized}'. Allowed benchmarked providers: {allowed}"
        )
    return normalized


def validate_key_format(provider: str, plaintext: str) -> str:
    """Reject empty, whitespace-containing, or suspiciously short API keys."""
    validate_provider(provider)
    cleaned = plaintext.strip()
    if not cleaned:
        raise CryptoVaultError("API key must not be empty")
    if any(ch.isspace() for ch in cleaned):
        raise CryptoVaultError("API key must not contain whitespace")
    if len(cleaned) < _MIN_KEY_LENGTH:
        raise CryptoVaultError(f"API key must be at least {_MIN_KEY_LENGTH} characters")
    return cleaned


def mask_api_key(plaintext: str) -> str:
    """Return a safe masked preview (e.g. `sk-...a9f2`) with no secret exposure."""
    cleaned = plaintext.strip()
    if len(cleaned) <= 6:
        return "***"
    last4 = cleaned[-4:]
    if cleaned.startswith("sk-"):
        return f"sk-...{last4}"
    if cleaned.startswith("AI"):
        return f"AI...{last4}"
    prefix = cleaned[:2]
    return f"{prefix}...{last4}"


def scrub_secret_from_error(message: str, plaintext: str) -> str:
    """Strip any occurrence of the plaintext key from outbound error messages."""
    if not plaintext:
        return message
    scrubbed = message.replace(plaintext, "[REDACTED]")
    cleaned = plaintext.strip()
    if cleaned and cleaned != plaintext:
        scrubbed = scrubbed.replace(cleaned, "[REDACTED]")
    return scrubbed


def encrypt_api_key(
    plaintext: str,
    *,
    user_id: UUID,
    provider: str,
    master_key: bytes,
    key_version: int = 1,
) -> EncryptedKeyBlob:
    """Encrypt a tenant BYOK API key using AES-256-GCM bound to `(user_id, provider, version)`."""
    if len(master_key) != _KEY_SIZE_BYTES:
        raise CryptoVaultError(f"Master key must be {_KEY_SIZE_BYTES} bytes")
    normalized_provider = validate_provider(provider)
    cleaned = validate_key_format(normalized_provider, plaintext)
    nonce = os.urandom(_NONCE_SIZE_BYTES)
    aad = _build_aad(user_id, normalized_provider, key_version)
    ciphertext = AESGCM(master_key).encrypt(nonce, cleaned.encode("utf-8"), aad)
    return EncryptedKeyBlob(
        ciphertext=ciphertext,
        nonce=nonce,
        key_version=key_version,
        fingerprint_last4=cleaned[-4:],
    )


def decrypt_api_key(
    blob: EncryptedKeyBlob,
    *,
    user_id: UUID,
    provider: str,
    keyring: dict[int, bytes],
) -> str:
    """Decrypt a tenant BYOK API key verifying AES-256-GCM tag and tenant/provider AAD."""
    normalized_provider = validate_provider(provider)
    master_key = keyring.get(blob.key_version)
    if master_key is None:
        raise CryptoVaultError(f"Master key version {blob.key_version} not found in keyring")
    aad = _build_aad(user_id, normalized_provider, blob.key_version)
    try:
        plaintext_bytes = AESGCM(master_key).decrypt(blob.nonce, blob.ciphertext, aad)
    except InvalidTag as exc:
        raise CryptoVaultError("API key decryption failed (integrity/AAD mismatch)") from exc
    return plaintext_bytes.decode("utf-8")


def encrypt_sensitive_facts(
    facts: dict[str, Any],
    *,
    user_id: UUID,
    master_key: bytes,
    key_version: int = 1,
) -> tuple[bytes, bytes, int]:
    """Encrypt sensitive `candidate_facts` JSON payload bound to `(user_id, candidate_facts)`."""
    if len(master_key) != _KEY_SIZE_BYTES:
        raise CryptoVaultError(f"Master key must be {_KEY_SIZE_BYTES} bytes")
    nonce = os.urandom(_NONCE_SIZE_BYTES)
    aad = _build_aad(user_id, "candidate_facts", key_version)
    payload = json.dumps(facts, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ciphertext = AESGCM(master_key).encrypt(nonce, payload, aad)
    return ciphertext, nonce, key_version


def decrypt_sensitive_facts(
    ciphertext: bytes,
    nonce: bytes,
    key_version: int,
    *,
    user_id: UUID,
    keyring: dict[int, bytes],
) -> dict[str, Any]:
    """Decrypt sensitive `candidate_facts` payload verifying integrity and tenant AAD."""
    master_key = keyring.get(key_version)
    if master_key is None:
        raise CryptoVaultError(f"Master key version {key_version} not found in keyring")
    aad = _build_aad(user_id, "candidate_facts", key_version)
    try:
        raw = AESGCM(master_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise CryptoVaultError("Sensitive candidate facts decryption failed") from exc
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise CryptoVaultError("Decrypted candidate facts payload must be a JSON object")
    return parsed


def encrypt_ats_session(
    storage_state: dict[str, Any],
    *,
    user_id: UUID,
    platform: str,
    master_key: bytes,
    key_version: int = 1,
) -> tuple[bytes, bytes, int]:
    """Encrypt Playwright `storage_state` JSON bound to `(user_id, ats_session:<platform>)`."""
    if len(master_key) != _KEY_SIZE_BYTES:
        raise CryptoVaultError(f"Master key must be {_KEY_SIZE_BYTES} bytes")
    norm_platform = platform.strip().lower()
    if not norm_platform:
        raise CryptoVaultError("ATS platform must not be empty")
    nonce = os.urandom(_NONCE_SIZE_BYTES)
    aad = _build_aad(user_id, f"ats_session:{norm_platform}", key_version)
    payload = json.dumps(storage_state, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ciphertext = AESGCM(master_key).encrypt(nonce, payload, aad)
    return ciphertext, nonce, key_version


def decrypt_ats_session(
    ciphertext: bytes,
    nonce: bytes,
    key_version: int,
    *,
    user_id: UUID,
    platform: str,
    keyring: dict[int, bytes],
) -> dict[str, Any]:
    """Decrypt Playwright `storage_state` payload verifying integrity and tenant+platform AAD."""
    master_key = keyring.get(key_version)
    if master_key is None:
        raise CryptoVaultError(f"Master key version {key_version} not found in keyring")
    norm_platform = platform.strip().lower()
    aad = _build_aad(user_id, f"ats_session:{norm_platform}", key_version)
    try:
        raw = AESGCM(master_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise CryptoVaultError("ATS session decryption failed") from exc
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise CryptoVaultError("Decrypted ATS session payload must be a JSON object")
    return parsed
