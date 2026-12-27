"""Unit & integration tests for authenticated Wellfound & Indeed playbooks."""

from __future__ import annotations

import json
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from playwright_runner.auth_refresh import atomic_write_storage_state, get_login_url
from playwright_runner.server import create_playwright_app
from src.core.schemas.domain import JobSpec, JobState
from src.execution.ats_rpc_client import AtsPlatformCircuitBreaker
from src.ingestion.freshness import check_url_freshness
from src.intelligence.dedup import DedupResult
from src.queue.employer import canonicalize_url, extract_employer_entity
from src.worker import infer_ats_platform, infer_submission_channel, ingest_job_specs
from tests.doubles.mock_ats import FakePlaywrightContext, FakePlaywrightPage, MockAtsServer


class _MappedFakePage(FakePlaywrightPage):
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


@pytest.fixture
def mock_ats() -> Generator[MockAtsServer, None, None]:
    server = MockAtsServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_aggregator_employer_entity_and_canonical_url() -> None:
    wf_entity = extract_employer_entity("Acme Labs, Inc.", "https://wellfound.com/jobs/12345")
    in_entity = extract_employer_entity(
        "Beta Systems Ltd.", "https://ng.indeed.com/viewjob?jk=abc123&from=serp&tk=xyz&vjs=3&advn=9"
    )
    assert wf_entity == "acmelabs"
    assert in_entity == "betasystems"
    assert wf_entity != "wellfound.com"
    assert in_entity != "indeed.com"

    canon_indeed = canonicalize_url(
        "https://www.indeed.com/viewjob?jk=abc123&from=serp&tk=xyz&vjs=3&advn=9&utm_source=x"
    )
    assert canon_indeed == "https://www.indeed.com/viewjob?jk=abc123"


def test_infer_channel_and_platform_for_wellfound_and_indeed() -> None:
    assert infer_submission_channel("https://wellfound.com/jobs/999") == "playwright_ats"
    assert infer_submission_channel("https://www.indeed.com/viewjob?jk=123") == "playwright_ats"
    assert infer_ats_platform("https://wellfound.com/jobs/999") == "wellfound"
    assert infer_ats_platform("https://ng.indeed.com/viewjob?jk=123") == "indeed"


def test_auth_refresh_atomic_write_and_login_urls(tmp_path: Path) -> None:
    assert get_login_url("wellfound") == "https://wellfound.com/login"
    assert get_login_url("indeed") == "https://secure.indeed.com/auth"
    target = tmp_path / "wellfound_state.json"
    saved = atomic_write_storage_state({"cookies": [{"name": "sid", "value": "x"}]}, target)
    assert saved == target
    assert json.loads(target.read_text(encoding="utf-8"))["cookies"][0]["name"] == "sid"


@pytest.mark.asyncio
async def test_missing_storage_state_returns_captcha_paused_and_bot_blocked(
    mock_ats: MockAtsServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "test")
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    ctx = _MappedFakeContext(mock_ats.base_url)
    created_pages: list[_MappedFakePage] = []

    async def _factory() -> _MappedFakeContext:
        orig_new_page = ctx.new_page

        async def _tracked_new_page() -> _MappedFakePage:
            page = await orig_new_page()
            created_pages.append(page)
            return page

        ctx.new_page = _tracked_new_page  # type: ignore[method-assign]
        return ctx

    app = create_playwright_app(
        browser_context_factory=_factory,
        dns_resolver=lambda h: ["93.184.216.34"],
        artifacts_dir=tmp_path,
        sessions_dir=sessions_dir,
        rpc_secret="",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        render_resp = await client.post(
            "/rpc/render",
            json={
                "url": "https://mock-ats.example.com/wellfound/apply",
                "ats_platform": "wellfound",
            },
        )
        submit_resp = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "indeed",
                "target_url": "https://mock-ats.example.com/indeed/apply",
                "pdf_path": "resume.pdf",
                "screening_answers": {"full_name": "Ada", "email": "ada@example.com"},
                "auto_submit": False,
            },
        )

    assert render_resp.json()["status"] == "BOT_BLOCKED"
    assert submit_resp.json()["status"] == "CAPTCHA_PAUSED"
    assert submit_resp.json()["handoff_url"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["wellfound", "indeed"])
async def test_wellfound_and_indeed_playbooks_ready_to_submit_with_auto_submit_false(
    mock_ats: MockAtsServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "test")
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / f"{platform}_state.json").write_text('{"cookies": []}', encoding="utf-8")

    ctx = _MappedFakeContext(mock_ats.base_url)
    created_pages: list[_MappedFakePage] = []

    async def _factory() -> _MappedFakeContext:
        orig_new_page = ctx.new_page

        async def _tracked_new_page() -> _MappedFakePage:
            page = await orig_new_page()
            created_pages.append(page)
            return page

        ctx.new_page = _tracked_new_page  # type: ignore[method-assign]
        return ctx

    app = create_playwright_app(
        browser_context_factory=_factory,
        dns_resolver=lambda h: ["93.184.216.34"],
        artifacts_dir=tmp_path,
        sessions_dir=sessions_dir,
        rpc_secret="",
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
                "screening_answers": {
                    "full_name": "Ada Lovelace",
                    "email": "ada@example.com",
                    "wellfound_intro_note": "Static pre-approved intro note.",
                },
                "auto_submit": False,
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "READY_TO_SUBMIT"
    assert body["handoff_url"] is not None
    assert created_pages and created_pages[-1].final_submit_clicks == 0


@pytest.mark.asyncio
async def test_wellfound_missing_intro_note_and_indeed_external_redirect(
    mock_ats: MockAtsServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "test")
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / "wellfound_state.json").write_text('{"cookies": []}', encoding="utf-8")
    (sessions_dir / "indeed_state.json").write_text('{"cookies": []}', encoding="utf-8")

    ctx = _MappedFakeContext(mock_ats.base_url)
    created_pages: list[_MappedFakePage] = []

    async def _factory() -> _MappedFakeContext:
        orig_new_page = ctx.new_page

        async def _tracked_new_page() -> _MappedFakePage:
            page = await orig_new_page()
            created_pages.append(page)
            return page

        ctx.new_page = _tracked_new_page  # type: ignore[method-assign]
        return ctx

    app = create_playwright_app(
        browser_context_factory=_factory,
        dns_resolver=lambda h: ["93.184.216.34"],
        artifacts_dir=tmp_path,
        sessions_dir=sessions_dir,
        rpc_secret="",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        wf_resp = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "wellfound",
                "target_url": "https://mock-ats.example.com/wellfound/apply?missing_note=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {"full_name": "Ada Lovelace", "email": "ada@example.com"},
                "auto_submit": False,
            },
        )
        in_resp = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "indeed",
                "target_url": "https://mock-ats.example.com/indeed/apply?external=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {"full_name": "Ada Lovelace", "email": "ada@example.com"},
                "auto_submit": False,
            },
        )

    assert wf_resp.json()["status"] == "PAUSED_QUESTION"
    assert wf_resp.json()["missing_question"] == "wellfound_intro_note"
    assert in_resp.json()["status"] == "FAILED"


@pytest.mark.asyncio
async def test_freshness_uses_authenticated_render_and_ingest_resolves_redirect() -> None:
    render_client = MagicMock()
    render_client.render_page = AsyncMock(
        return_value=MagicMock(
            status="OK",
            final_url="https://boards.greenhouse.io/acme/jobs/42",
            http_status=200,
            html_sanitized="<html><body>Senior Python Engineer</body></html>",
        )
    )
    res = await check_url_freshness(
        "https://www.indeed.com/viewjob?jk=abc123&from=serp",
        render_client=render_client,
    )
    assert res.status == "LIVE_VERIFIED"
    assert res.final_url == "https://boards.greenhouse.io/acme/jobs/42"
    render_client.render_page.assert_awaited_once()
    assert render_client.render_page.call_args.kwargs["ats_platform"] == "indeed"

    session = AsyncMock()
    session.add = MagicMock()
    dedup = MagicMock()
    dedup.evaluate = AsyncMock(return_value=DedupResult(outcome="unique", dedup_flag="none"))
    spec = JobSpec(
        job_id=uuid4(),
        source_tier="tier_b",
        connector="serper",
        canonical_url="https://www.indeed.com/viewjob?jk=abc123",
        ats_req_id=None,
        company_name="Acme",
        employer_entity="acme",
        role_title="Backend Engineer",
        raw_description_sanitized="Python FastAPI PostgreSQL remote role",
        state=JobState.DISCOVERED,
        discovered_at=datetime.now(UTC),
        trace_id="t-redirect",
    )
    with patch("src.worker.notify_job_event", new=AsyncMock()):
        inserted = await ingest_job_specs(
            session,
            [spec],
            deduplicator=dedup,
            check_freshness=True,
            render_client=render_client,
        )
    assert inserted == 1
    persisted_row = session.add.call_args[0][0]
    assert persisted_row.canonical_url == "https://boards.greenhouse.io/acme/jobs/42"
    assert persisted_row.employer_entity == "acme"


def test_per_platform_circuit_breaker_trips_and_resets() -> None:
    breaker = AtsPlatformCircuitBreaker(threshold=2)
    assert not breaker.is_tripped("wellfound")
    assert not breaker.record_outcome("wellfound", "CAPTCHA_PAUSED")
    assert breaker.record_outcome("wellfound", "BOT_BLOCKED")
    assert breaker.is_tripped("wellfound")
    assert not breaker.is_tripped("indeed")
    breaker.reset("wellfound")
    assert not breaker.is_tripped("wellfound")
    assert breaker.consecutive_blocks("wellfound") == 0
