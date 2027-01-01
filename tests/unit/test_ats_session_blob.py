"""Unit tests for encrypted ATS session storage and inline `storage_state_b64` RPC."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import playwright_runner.server as srv
from playwright_runner.server import (
    _configure_json_logging,
    _decode_inline_storage_state,
    _write_ephemeral_session_file,
    create_playwright_app,
)
from src.core.config import Settings
from src.core.crypto import CryptoVaultError, decrypt_ats_session, encrypt_ats_session
from src.execution.ats_rpc_client import AtsRpcClient


def test_encrypt_decrypt_ats_session_roundtrip_and_aad_isolation() -> None:
    master_key = os.urandom(32)
    user_a = uuid4()
    user_b = uuid4()
    state = {"cookies": [{"name": "sid", "value": "secret-cookie", "domain": ".wellfound.com"}]}

    ct, nonce, ver = encrypt_ats_session(
        state,
        user_id=user_a,
        platform="wellfound",
        master_key=master_key,
        key_version=1,
    )
    assert ver == 1
    assert (
        decrypt_ats_session(
            ct, nonce, ver, user_id=user_a, platform="wellfound", keyring={1: master_key}
        )
        == state
    )

    # Wrong tenant fails AAD verification
    with pytest.raises(CryptoVaultError, match="decryption failed"):
        decrypt_ats_session(
            ct, nonce, ver, user_id=user_b, platform="wellfound", keyring={1: master_key}
        )

    # Wrong platform fails AAD verification
    with pytest.raises(CryptoVaultError, match="decryption failed"):
        decrypt_ats_session(
            ct, nonce, ver, user_id=user_a, platform="indeed", keyring={1: master_key}
        )


def test_decode_inline_storage_state_validation() -> None:
    valid_raw = json.dumps({"cookies": [], "origins": []}).encode("utf-8")
    valid_b64 = base64.b64encode(valid_raw).decode("ascii")
    assert _decode_inline_storage_state(valid_b64) == valid_raw

    with pytest.raises(ValueError, match="Invalid base64"):
        _decode_inline_storage_state("!!!bad!!!")
    with pytest.raises(ValueError, match="Empty"):
        _decode_inline_storage_state("")
    with pytest.raises(ValueError, match="non-empty JSON object"):
        _decode_inline_storage_state(base64.b64encode(b"[]").decode("ascii"))
    with pytest.raises(ValueError, match="Invalid JSON"):
        _decode_inline_storage_state(base64.b64encode(b"{not-json").decode("ascii"))


def test_ephemeral_session_file_cleanup() -> None:
    raw = json.dumps({"cookies": [{"name": "a", "value": "b"}]}).encode("utf-8")
    tmp_dir, path = _write_ephemeral_session_file(raw)
    assert path.is_file()
    assert path.read_bytes() == raw
    tmp_dir.cleanup()
    assert not path.exists()


def test_rpc_submit_accepts_inline_storage_state_and_redacts_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakePage:
        url = "https://wellfound.com/jobs/123"

        async def goto(self, *_args: Any, **_kwargs: Any) -> Any:
            return type("Resp", (), {"status": 200})()

    class _FakeContext:
        async def route(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def new_page(self) -> _FakePage:
            return _FakePage()

    captured_state_paths: list[Path] = []
    captured_modes: list[int] = []

    async def _spy_default_context(
        _app: Any, *, storage_state_path: Path | None = None
    ) -> tuple[None, None, _FakeContext]:
        assert storage_state_path is not None
        captured_state_paths.append(storage_state_path)
        mode = storage_state_path.stat().st_mode & 0o777
        captured_modes.append(mode)
        return None, None, _FakeContext()

    monkeypatch.setattr(srv, "_default_browser_context", _spy_default_context)

    async def _fake_playbook(*_args: Any, **_kwargs: Any) -> Any:
        from playwright_runner.playbooks.base import PlaybookResult

        return PlaybookResult(status="READY_TO_SUBMIT")

    app = create_playwright_app(
        browser_context_factory=None,
        dns_resolver=lambda _h: ["93.184.216.34"],
        artifacts_dir=tmp_path,
        rpc_secret="test-secret",
    )
    orig = srv.run_wellfound_playbook
    srv.run_wellfound_playbook = _fake_playbook  # type: ignore[assignment]
    try:
        state_b64 = base64.b64encode(b'{"cookies":[{"name":"wf","value":"tok"}]}').decode("ascii")
        pdf_b64 = base64.b64encode(b"%PDF-1.4\ntest\n").decode("ascii")
        payload = {
            "job_id": str(uuid4()),
            "ats_platform": "wellfound",
            "target_url": "https://wellfound.com/jobs/123",
            "pdf_bytes_b64": pdf_b64,
            "storage_state_b64": state_b64,
            "auto_submit": False,
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ts = str(int(time.time()))
        sig = hmac.new(
            b"test-secret", f"{ts}./rpc/submit.".encode() + body, hashlib.sha256
        ).hexdigest()
        client = TestClient(app)
        resp = client.post(
            "/rpc/submit",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Juab-Timestamp": ts,
                "X-Juab-Signature": sig,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "READY_TO_SUBMIT"
        assert len(captured_state_paths) == 1
        assert captured_modes[0] == 0o600 or os.name == "nt"
        assert not captured_state_paths[0].exists()
    finally:
        srv.run_wellfound_playbook = orig

    # Verify JSON formatter redacts storage_state_b64
    logger = _configure_json_logging()
    formatter = logger.handlers[0].formatter
    assert formatter is not None
    rec = logging.LogRecord(
        name="juab_playwright",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="test",
        args=(),
        exc_info=None,
    )
    rec.extra_fields = {"storage_state_b64": "eyJjb29raWVzIjpbXX0="}
    assert json.loads(formatter.format(rec))["storage_state_b64"] == "[REDACTED]"


@pytest.mark.asyncio
async def test_render_page_forwards_storage_state_b64() -> None:
    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "status": "OK",
                "final_url": "https://wellfound.com/jobs/1",
                "http_status": 200,
                "html_sanitized": "<main>ok</main>",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        rpc = AtsRpcClient(
            settings=Settings(
                _env_file=None,
                AUTH_MODE="single_tenant",
                PLAYWRIGHT_RPC_MODE="serverless",
                JUAB_HANDOFF_BASE_URL="https://app.getjuab.com",
            ),
            base_url="https://runner.example.com",
            client=http_client,
        )
        res = await rpc.render_page(
            "https://wellfound.com/jobs/1",
            ats_platform="wellfound",
            storage_state_b64="eyJjb29raWVzIjpbXX0=",
        )
    assert res.status == "OK"
    assert captured[0]["storage_state_b64"] == "eyJjb29raWVzIjpbXX0="
