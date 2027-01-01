"""Unit tests for serverless scale-to-zero Playwright runner (Option B / ADR-013)."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from playwright_runner.server import (
    _build_handoff_url,
    _decode_inline_pdf,
    create_playwright_app,
)
from playwright_runner.ssrf import is_hostname_denied, validate_target_url
from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings
from src.core.rate_limit import SlidingWindowRateLimiter
from src.execution.ats_rpc_client import AtsRpcClient, playwright_daily_cap_for_plan


def test_ssrf_blocks_flycast_and_internal_suffixes() -> None:
    """Ensure `.flycast` is blocked alongside `.internal`, `.local`, `.localhost`."""
    assert is_hostname_denied("juab-playwright.flycast") is True
    assert is_hostname_denied("my-app.flycast.") is True
    assert is_hostname_denied("metadata.google.internal") is True
    assert is_hostname_denied("service.local") is True
    assert is_hostname_denied("app.localhost") is True
    allowed, reason = validate_target_url(
        "https://juab-playwright.flycast/rpc/submit",
        dns_resolver=lambda _h: ["1.1.1.1"],
    )
    assert allowed is False
    assert reason == "denied_host"


def test_decode_inline_pdf_validates_checksum_and_size() -> None:
    """Inline base64 PDF helper accepts matching SHA-256 and rejects tampered/empty payloads."""
    raw = b"%PDF-1.4\n%test\n"
    b64 = base64.b64encode(raw).decode("ascii")
    digest = hashlib.sha256(raw).hexdigest()

    assert _decode_inline_pdf(b64, digest) == raw
    assert _decode_inline_pdf(b64, None) == raw

    with pytest.raises(ValueError, match="checksum mismatch"):
        _decode_inline_pdf(b64, "0" * 64)
    with pytest.raises(ValueError, match="Empty PDF"):
        _decode_inline_pdf("", None)
    with pytest.raises(ValueError, match="Invalid base64"):
        _decode_inline_pdf("!!!not-base64!!!", None)


def test_build_handoff_url_respects_serverless_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serverless mode must not silently fall back to hardcoded Tailscale IP."""
    job_id = uuid4()
    monkeypatch.delenv("JUAB_HANDOFF_BASE_URL", raising=False)
    monkeypatch.setenv("PLAYWRIGHT_RPC_MODE", "serverless")
    assert _build_handoff_url(job_id) is None

    monkeypatch.setenv("JUAB_HANDOFF_BASE_URL", "https://app.getjuab.com/")
    assert _build_handoff_url(job_id) == f"https://app.getjuab.com/leads/{job_id}/handoff"

    monkeypatch.delenv("JUAB_HANDOFF_BASE_URL", raising=False)
    monkeypatch.setenv("PLAYWRIGHT_RPC_MODE", "local")
    assert _build_handoff_url(job_id) == f"http://100.64.0.20:3000/leads/{job_id}/handoff"


def test_rpc_submit_inline_pdf_and_screenshot_roundtrip(tmp_path: Path) -> None:
    """`POST /rpc/submit` accepts stateless `pdf_bytes_b64` and returns inline PNG."""
    seen_pdf_bytes: list[bytes] = []

    class _FakePage:
        url = "https://boards.greenhouse.io/acme/jobs/1"

        async def goto(self, *_args: Any, **_kwargs: Any) -> Any:
            return type("Resp", (), {"status": 200})()

    class _FakeContext:
        async def route(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def new_page(self) -> _FakePage:
            return _FakePage()

    async def _fake_factory() -> _FakeContext:
        return _FakeContext()

    png_bytes = b"\x89PNG\r\n\x1a\nfake-png"

    async def _fake_playbook(
        _page: Any,
        *,
        pdf_path: str,
        screenshot_path: str,
        **_kwargs: Any,
    ) -> Any:
        seen_pdf_bytes.append(Path(pdf_path).read_bytes())
        Path(screenshot_path).write_bytes(png_bytes)
        from playwright_runner.playbooks.base import PlaybookResult

        return PlaybookResult(
            status="READY_TO_SUBMIT",
            confirmation_screenshot_path=screenshot_path,
        )

    import hashlib as _hl
    import hmac as _hm
    import json as _json
    import time as _time

    import playwright_runner.server as srv

    app = create_playwright_app(
        browser_context_factory=_fake_factory,
        dns_resolver=lambda _h: ["93.184.216.34"],
        artifacts_dir=tmp_path,
        rpc_secret="test-secret",
    )
    orig_runner = srv.run_greenhouse_playbook
    srv.run_greenhouse_playbook = _fake_playbook  # type: ignore[assignment]
    try:
        pdf_raw = b"%PDF-1.4\nhello stateless\n"
        pdf_b64 = base64.b64encode(pdf_raw).decode("ascii")
        pdf_sha = hashlib.sha256(pdf_raw).hexdigest()
        payload = {
            "job_id": str(uuid4()),
            "ats_platform": "greenhouse",
            "target_url": "https://boards.greenhouse.io/acme/jobs/1",
            "pdf_bytes_b64": pdf_b64,
            "pdf_sha256": pdf_sha,
            "auto_submit": False,
        }
        body = _json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ts = str(int(_time.time()))
        sig = _hm.new(b"test-secret", f"{ts}./rpc/submit.".encode() + body, _hl.sha256).hexdigest()
        client = TestClient(app)
        resp = client.post(
            "/rpc/submit",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Juab-Timestamp": ts,
                "X-Juab-Signature": sig,
                "X-Juab-Trace-Id": "trace-abc-123",
                "X-Juab-Job-Id": payload["job_id"],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "READY_TO_SUBMIT"
        assert data["confirmation_screenshot_path"] is None
        assert base64.b64decode(data["confirmation_screenshot_b64"]) == png_bytes
        assert seen_pdf_bytes == [pdf_raw]
    finally:
        srv.run_greenhouse_playbook = orig_runner


@pytest.mark.asyncio
async def test_readonly_render_retries_once_on_503_cold_start() -> None:
    """`/rpc/render` retries once on HTTP 503 and propagates trace header."""
    calls: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"detail": "waking"})
        return httpx.Response(
            200,
            json={
                "status": "OK",
                "final_url": "https://example.com/job",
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
            ),
            base_url="https://runner.example.com",
            client=http_client,
        )
        res = await rpc.render_page("https://example.com/job", trace_id="trace-cold-start-1")

    assert res.status == "OK"
    assert len(calls) == 2
    assert calls[0].headers.get("X-Juab-Trace-Id") == "trace-cold-start-1"
    assert calls[1].headers.get("X-Juab-Trace-Id") == "trace-cold-start-1"


def test_plan_daily_caps_and_burst_limiter() -> None:
    """Verify Option B v1.2+ daily caps (`0`/`8`/`15`/`20`) and default settings."""
    settings = Settings(
        _env_file=None,
        AUTH_MODE="single_tenant",
        PLAYWRIGHT_RPC_MODE="serverless",
    )
    assert settings.PLAYWRIGHT_RPC_TIMEOUT_SECONDS == 90
    assert settings.PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD == 5.00
    assert playwright_daily_cap_for_plan("free", settings) == 0
    assert playwright_daily_cap_for_plan("flexible_t3", settings) == 8
    assert playwright_daily_cap_for_plan("flexible_t1", settings) == 15
    assert playwright_daily_cap_for_plan("flexible_t2", settings) == 15
    assert playwright_daily_cap_for_plan("managed", settings) == 20


@pytest.mark.asyncio
async def test_burst_limiter_allows_three_per_window() -> None:
    """Burst control enforces max 3 submits per 10-minute sliding window."""
    limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=600.0)
    assert await limiter.allow("tenant-1", now=0.0) is True
    assert await limiter.allow("tenant-1", now=10.0) is True
    assert await limiter.allow("tenant-1", now=20.0) is True
    assert await limiter.allow("tenant-1", now=30.0) is False
    assert await limiter.allow("tenant-1", now=601.0) is True


@pytest.mark.asyncio
async def test_budget_governor_playwright_serverless_cap() -> None:
    """Budget Governor alerts at 80% and hard-throttles at 100% of serverless cap."""
    settings = Settings(
        _env_file=None,
        AUTH_MODE="single_tenant",
        PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD=5.00,
        BUDGET_MONTHLY_CAP_USD=49.00,
        BUDGET_VPS_FIXED_MONTHLY_USD=17.00,
    )
    gov = BudgetGovernor(settings)

    class _FakeResult:
        def __init__(self, value: float) -> None:
            self._value = value

        def scalar_one(self) -> float:
            return self._value

    class _FakeSession:
        def __init__(self, pw_spend: float, total_spend: float) -> None:
            self._values = [pw_spend, 0.0, total_spend]
            self._idx = 0

        async def execute(self, _stmt: Any) -> _FakeResult:
            val = self._values[min(self._idx, len(self._values) - 1)]
            self._idx += 1
            return _FakeResult(val)

    # At 80% ($4.00 / $5.00) with $0.0015 estimated -> allowed (emits warning)
    spent = await gov.check_playwright_serverless_allowed(
        _FakeSession(4.00, 21.00),  # type: ignore[arg-type]
        estimated_cost_usd=0.0015,
    )
    assert spent == 4.00

    # At 100% ($5.00 / $5.00) -> raises BudgetExceededError
    with pytest.raises(BudgetExceededError) as exc_info:
        await gov.check_playwright_serverless_allowed(
            _FakeSession(5.00, 22.00),  # type: ignore[arg-type]
            estimated_cost_usd=0.0015,
        )
    assert exc_info.value.scope == "playwright_serverless_monthly"
