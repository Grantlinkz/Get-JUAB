"""Integration tests for Greenhouse/Lever/Ashby playbooks and browser-level SSRF blocking."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from playwright_runner.server import create_playwright_app
from tests.doubles.mock_ats import FakePlaywrightContext, FakePlaywrightPage, MockAtsServer


@pytest.fixture
def mock_ats() -> Generator[MockAtsServer, None, None]:
    server = MockAtsServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


class _MappedFakePage(FakePlaywrightPage):
    """Maps `mock-ats.example.com` to the local `MockAtsServer` while keeping SSRF intact."""

    def __init__(self, context: FakePlaywrightContext, real_base_url: str) -> None:
        super().__init__(context)
        self._real_base_url = real_base_url

    async def goto(self, url: str, **kwargs: Any) -> Any:
        if self._context.route_handler is not None:
            from tests.doubles.mock_ats import _FakeRoute

            await self._context.route_handler(_FakeRoute(url, self._context))
            if url in self._context.blocked_urls:
                raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        mapped = url.replace("https://mock-ats.example.com", self._real_base_url)
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            resp = await client.get(mapped)
        self.url = url
        self._html = resp.text
        from tests.doubles.mock_ats import _FakeHttpResponse, _FakeRoute, _SimpleDomParser

        parser = _SimpleDomParser()
        parser.feed(self._html)
        parser.close()
        self._elements = parser.elements
        if self._context.route_handler is not None:
            for sub_url in parser.subresources:
                await self._context.route_handler(_FakeRoute(sub_url, self._context))
        return _FakeHttpResponse(resp.status_code)


class _MappedFakeContext(FakePlaywrightContext):
    def __init__(self, real_base_url: str) -> None:
        super().__init__()
        self._real_base_url = real_base_url

    async def new_page(self) -> _MappedFakePage:
        return _MappedFakePage(self, self._real_base_url)


@pytest.mark.parametrize(
    ("platform", "answers"),
    [
        (
            "greenhouse",
            {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"},
        ),
        (
            "lever",
            {"full_name": "Ada Lovelace", "email": "ada@example.com"},
        ),
        (
            "ashby",
            {"full_name": "Ada Lovelace", "email": "ada@example.com"},
        ),
    ],
)
async def test_all_three_ats_playbooks_pass_with_auto_submit_false(
    mock_ats: MockAtsServer,
    tmp_path: Path,
    platform: str,
    answers: dict[str, str],
) -> None:
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    ctx = _MappedFakeContext(mock_ats.base_url)

    async def _factory() -> _MappedFakeContext:
        return ctx

    app = create_playwright_app(
        browser_context_factory=_factory,
        dns_resolver=lambda h: ["93.184.216.34"] if h == "mock-ats.example.com" else ["127.0.0.1"],
        artifacts_dir=tmp_path,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": platform,
                "target_url": f"https://mock-ats.example.com/{platform}/apply",
                "pdf_path": "resume.pdf",
                "screening_answers": answers,
                "auto_submit": False,
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "READY_TO_SUBMIT"
    assert body["handoff_url"] is not None


async def test_playwright_runner_handles_missing_question_captcha_cloudflare_and_ssrf_subresource(
    mock_ats: MockAtsServer,
    tmp_path: Path,
) -> None:
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    contexts: list[_MappedFakeContext] = []

    async def _factory() -> _MappedFakeContext:
        c = _MappedFakeContext(mock_ats.base_url)
        contexts.append(c)
        return c

    app = create_playwright_app(
        browser_context_factory=_factory,
        dns_resolver=lambda h: ["93.184.216.34"] if h == "mock-ats.example.com" else ["127.0.0.1"],
        artifacts_dir=tmp_path,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Missing required screening question -> PAUSED_QUESTION
        r_missing = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "greenhouse",
                "target_url": "https://mock-ats.example.com/greenhouse/apply?missing=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "email": "a@b.com",
                },
                "auto_submit": False,
            },
        )
        assert r_missing.json()["status"] == "PAUSED_QUESTION"
        assert r_missing.json()["missing_question"] == "custom_work_auth"

        # 2. CAPTCHA -> CAPTCHA_PAUSED + handoff_url
        r_captcha = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "greenhouse",
                "target_url": "https://mock-ats.example.com/greenhouse/apply?captcha=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {},
                "auto_submit": False,
            },
        )
        assert r_captcha.json()["status"] == "CAPTCHA_PAUSED"
        assert r_captcha.json()["handoff_url"] is not None

        # 3. Cloudflare -> BOT_BLOCKED
        r_cf = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "greenhouse",
                "target_url": "https://mock-ats.example.com/greenhouse/apply?cloudflare=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {},
                "auto_submit": False,
            },
        )
        assert r_cf.json()["status"] == "BOT_BLOCKED"

        # 4. Browser-level context.route blocks metadata subresource iframe
        r_ssrf_sub = await client.post(
            "/rpc/render",
            json={
                "url": "https://mock-ats.example.com/greenhouse/apply?ssrf_subresource=http://169.254.169.254/latest/meta-data/",
            },
        )
        assert r_ssrf_sub.json()["status"] == "OK"
        assert "http://169.254.169.254/latest/meta-data/" in contexts[-1].blocked_urls

        # 5. Direct SSRF target -> SSRF_BLOCKED
        r_ssrf_direct = await client.post(
            "/rpc/render",
            json={"url": "http://169.254.169.254/latest/meta-data/"},
        )
        assert r_ssrf_direct.json()["status"] == "SSRF_BLOCKED"


async def test_chromium_ssrf_route_interceptor_enforces_real_browser_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify real Chromium enforces route-level SSRF denial using disposable local fixtures."""
    playwright_async = pytest.importorskip("playwright.async_api")
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from playwright_runner import ssrf as ssrf_mod

    allowed_hits: list[str] = []
    denied_hits: list[str] = []

    class _FixtureHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/allowed"):
                allowed_hits.append(self.path)
                body = b"<html><body><p>Allowed Fixture</p></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                denied_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def _policy_validate(
        url: str,
        *,
        dns_resolver: Any = None,
        dns_timeout_seconds: float = 2.0,
    ) -> tuple[bool, str | None]:
        if "/allowed" in url:
            return True, None
        return False, "denied_fixture"

    monkeypatch.setattr(ssrf_mod, "async_validate_target_url", _policy_validate)

    try:
        async with playwright_async.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            context = await browser.new_context()
            await ssrf_mod.attach_ssrf_route_interceptor(context)
            page = await context.new_page()

            await page.goto(f"http://127.0.0.1:{port}/allowed")
            assert allowed_hits == ["/allowed"]

            with pytest.raises(playwright_async.Error):
                await page.goto(f"http://127.0.0.1:{port}/denied")
            assert denied_hits == []

            await context.close()
            await browser.close()
    finally:
        server.shutdown()
        server.server_close()
