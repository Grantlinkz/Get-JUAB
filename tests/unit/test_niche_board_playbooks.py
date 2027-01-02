"""Unit & mock-HTML tests for TrulyRemoteWork, TrulyRemote, MyJobMag, and Jobberman."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from playwright_runner.server import create_playwright_app
from src.ingestion.freshness import _infer_render_platform
from src.ingestion.polite_crawlers import PoliteBoardCrawler
from src.queue.employer import extract_employer_entity
from src.worker import (
    FeedsConfig,
    build_screening_answers,
    infer_ats_platform,
    infer_submission_channel,
    load_candidate_facts,
)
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


def test_niche_board_employer_entity_and_routing() -> None:
    assert (
        extract_employer_entity("Acme Cloud Ltd.", "https://trulyremotework.com/jobs/101")
        == "acmecloud"
    )
    assert extract_employer_entity("Beta AI Inc.", "https://trulyremote.co/jobs/202") == "betaai"
    assert (
        extract_employer_entity("Lagos FinTech Plc", "https://www.myjobmag.com/job/303")
        == "lagosfintech"
    )
    assert (
        extract_employer_entity("Naija Systems", "https://www.jobberman.com/listings/404")
        == "naijasystems"
    )

    for url, expected in (
        ("https://trulyremotework.com/jobs/1", "trulyremotework"),
        ("https://trulyremote.co/jobs/2", "trulyremote"),
        ("https://www.myjobmag.com/job/3", "myjobmag"),
        ("https://www.jobberman.com/listings/4", "jobberman"),
    ):
        assert infer_ats_platform(url) == expected
        assert infer_submission_channel(url) == "playwright_ats"
        assert _infer_render_platform(url) == expected


def test_feeds_config_boards_and_candidate_facts_answers() -> None:
    cfg = FeedsConfig.model_validate(
        {
            "schema_version": "1.1.0",
            "tier_a": {
                "greenhouse": [],
                "boards": ["trulyremotework", "trulyremote", "myjobmag", "jobberman"],
            },
        }
    )
    assert cfg.tier_a.boards == ["trulyremotework", "trulyremote", "myjobmag", "jobberman"]

    facts = load_candidate_facts()
    assert facts is not None
    answers, approved = build_screening_answers(
        facts, email="tunde@example.com", phone="+2348000000000", include_sensitive=False
    )
    assert answers["full_name"] == "Tunde Adebayo"
    assert answers["email"] == "tunde@example.com"
    assert answers["location"] == "Lagos, Nigeria"
    assert approved == []

    sens_answers, sens_approved = build_screening_answers(
        facts, email="tunde@example.com", include_sensitive=True
    )
    assert "desired_salary" in sens_answers
    assert set(sens_approved) == {
        "desired_salary",
        "visa_sponsorship_required",
        "notice_period_days",
        "willingness_to_relocate",
    }


@pytest.mark.asyncio
async def test_polite_crawler_detail_and_offsite_resolution_all_boards() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nAllow: /\nCrawl-delay: 0\n")
        if url == "https://trulyremotework.com/":
            return httpx.Response(
                200,
                text=(
                    '<article class="job-card">'
                    '<a href="/jobs/backend-1">Backend Engineer</a>'
                    '<span class="company">Acme Remote</span>'
                    "</article>"
                ),
            )
        if url == "https://trulyremotework.com/jobs/backend-1":
            return httpx.Response(
                200,
                text=(
                    "<main>Full distributed Python backend role with async PostgreSQL.</main>"
                    '<a href="https://boards.greenhouse.io/acmeremote/jobs/777?utm_source=trw">Apply</a>'
                ),
            )
        if url == "https://trulyremote.co/":
            return httpx.Response(
                200,
                text=(
                    '<article class="job-card">'
                    '<a href="/jobs/api-2">API Engineer</a>'
                    '<span class="company">Beta Co</span>'
                    "</article>"
                ),
            )
        if url == "https://trulyremote.co/jobs/api-2":
            return httpx.Response(
                200,
                text=(
                    "<article>Build FastAPI services with UTC+1 overlap.</article>"
                    '<a href="mailto:careers@betaco.io?subject=API">Email CV</a>'
                ),
            )
        if url == "https://www.myjobmag.com/jobs":
            return httpx.Response(
                200,
                text=(
                    '<article class="job-card">'
                    '<a href="/job/lagos-dev">Python Developer</a>'
                    '<span class="company">Lagos Tech</span>'
                    "</article>"
                ),
            )
        if url == "https://www.myjobmag.com/job/lagos-dev":
            return httpx.Response(
                200,
                text='<div class="job-description">Senior Python and FastAPI developer in Lagos.</div>',
            )
        if url == "https://www.jobberman.com/jobs":
            return httpx.Response(200, text='<div id="root"></div>')
        return httpx.Response(404, text="Not found")

    class _FakeRenderClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        async def render_page(
            self,
            url: str,
            *,
            timeout_ms: int = 15000,
            wait_until: str = "networkidle",
            ats_platform: str | None = None,
        ) -> Any:
            self.calls.append((url, ats_platform))

            class _Resp:
                status = "OK"
                final_url = url
                html_sanitized = (
                    '<article class="job-card">'
                    '<a href="/listings/jb-1">Platform Engineer</a>'
                    '<span class="company">Naija Cloud</span>'
                    '<p class="description">Long enough description for Jobberman platform engineering role.</p>'
                    "</article>"
                )

            return _Resp()

    render_client = _FakeRenderClient()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        crawler = PoliteBoardCrawler(
            client=client, render_client=render_client, default_delay_seconds=0.0
        )
        trw_jobs = await crawler.crawl_board("trulyremotework")
        tr_jobs = await crawler.crawl_board("trulyremote")
        mjm_jobs = await crawler.crawl_board("myjobmag")
        jb_jobs = await crawler.crawl_board("jobberman", resolve_details=False)

    assert len(trw_jobs) == 1
    assert str(trw_jobs[0].canonical_url) == "https://boards.greenhouse.io/acmeremote/jobs/777"
    assert trw_jobs[0].employer_entity == "acmeremote"
    assert "PostgreSQL" in trw_jobs[0].raw_description_sanitized

    assert len(tr_jobs) == 1
    assert tr_jobs[0].recipient_email == "careers@betaco.io"
    assert "FastAPI" in tr_jobs[0].raw_description_sanitized

    assert len(mjm_jobs) == 1
    assert "Lagos" in mjm_jobs[0].raw_description_sanitized

    assert len(jb_jobs) == 1
    assert jb_jobs[0].employer_entity == "naijacloud"
    assert render_client.calls == [("https://www.jobberman.com/jobs", "jobberman")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform,expected_conf_id",
    [
        ("trulyremotework", "TRW-CONF-006"),
        ("trulyremote", "TR-CONF-007"),
        ("myjobmag", "MJM-CONF-008"),
        ("jobberman", "JB-CONF-009"),
    ],
)
async def test_niche_board_playbooks_ready_submitted_question_captcha_and_bot_blocked(
    mock_ats: MockAtsServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    expected_conf_id: str,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "test")
    pdf_file = tmp_path / "resume.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 test")
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    if platform in {"myjobmag", "jobberman"}:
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
    base_payload = {
        "job_id": str(uuid4()),
        "ats_platform": platform,
        "target_url": f"https://mock-ats.example.com/{platform}/apply",
        "pdf_path": "resume.pdf",
        "screening_answers": {"full_name": "Tunde Adebayo", "email": "tunde@example.com"},
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.post("/rpc/submit", json={**base_payload, "auto_submit": False})
        assert len(created_pages) == 1
        assert created_pages[0].final_submit_clicks == 0
        submitted = await client.post("/rpc/submit", json={**base_payload, "auto_submit": True})
        missing_qs = "step=2&missing=1" if platform == "jobberman" else "missing=1"
        paused_q = await client.post(
            "/rpc/submit",
            json={
                **base_payload,
                "target_url": f"https://mock-ats.example.com/{platform}/apply?{missing_qs}",
                "auto_submit": False,
            },
        )
        captcha = await client.post(
            "/rpc/submit",
            json={
                **base_payload,
                "target_url": f"https://mock-ats.example.com/{platform}/apply?captcha=1",
                "auto_submit": False,
            },
        )
        bot_blocked = await client.post(
            "/rpc/submit",
            json={
                **base_payload,
                "target_url": f"https://mock-ats.example.com/{platform}/apply?cloudflare=1",
                "auto_submit": False,
            },
        )

    assert ready.json()["status"] == "READY_TO_SUBMIT"
    assert ready.json()["handoff_url"] is not None
    assert submitted.json()["status"] == "SUBMITTED"
    assert submitted.json()["confirmation_id"] == expected_conf_id
    assert paused_q.json()["status"] == "PAUSED_QUESTION"
    assert paused_q.json()["missing_question"] == "custom_work_auth"
    assert captcha.json()["status"] == "CAPTCHA_PAUSED"
    assert bot_blocked.json()["status"] == "BOT_BLOCKED"


@pytest.mark.asyncio
async def test_auth_missing_session_and_offsite_no_channel_handling(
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
        for auth_plat in ("myjobmag", "jobberman"):
            r_render = await client.post(
                "/rpc/render",
                json={
                    "url": f"https://mock-ats.example.com/{auth_plat}/apply",
                    "ats_platform": auth_plat,
                },
            )
            r_submit = await client.post(
                "/rpc/submit",
                json={
                    "job_id": str(uuid4()),
                    "ats_platform": auth_plat,
                    "target_url": f"https://mock-ats.example.com/{auth_plat}/apply",
                    "pdf_path": "resume.pdf",
                    "screening_answers": {"full_name": "Tunde", "email": "t@example.com"},
                    "auto_submit": False,
                },
            )
            assert r_render.json()["status"] == "BOT_BLOCKED"
            assert r_submit.json()["status"] == "CAPTCHA_PAUSED"

        trw_ext = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "trulyremotework",
                "target_url": "https://mock-ats.example.com/trulyremotework/apply?external=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {},
                "auto_submit": False,
            },
        )
        tr_mailto = await client.post(
            "/rpc/submit",
            json={
                "job_id": str(uuid4()),
                "ats_platform": "trulyremote",
                "target_url": "https://mock-ats.example.com/trulyremote/apply?mailto=1",
                "pdf_path": "resume.pdf",
                "screening_answers": {},
                "auto_submit": False,
            },
        )

    assert trw_ext.json()["status"] == "NO_CHANNEL"
    assert trw_ext.json()["redirect_url"] == "https://boards.greenhouse.io/acme/jobs/42"
    assert tr_mailto.json()["status"] == "NO_CHANNEL"
    assert tr_mailto.json()["redirect_url"] == "mailto:jobs@beta.example.com"
