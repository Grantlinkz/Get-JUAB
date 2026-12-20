"""Unit tests for Tier A/B ingestion connectors, polite crawlers, email forwarding, and freshness."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx

from src.core.budget import BudgetExceededError
from src.core.config import Settings
from src.core.schemas.domain import JobState
from src.execution.imap_listener import AsyncImapListener
from src.ingestion.ats_feeds import (
    AtsFeedPoller,
    parse_ashby_payload,
    parse_greenhouse_payload,
    parse_lever_payload,
)
from src.ingestion.email_ingestion import parse_forwarded_job_email
from src.ingestion.freshness import check_url_freshness
from src.ingestion.health import ConnectorHealthMonitor
from src.ingestion.polite_crawlers import PoliteBoardCrawler
from src.ingestion.tier_b_search import TierBSearchClient, compute_serper_cache_key


def test_ats_feed_normalization_greenhouse_lever_ashby() -> None:
    gh_json = {
        "jobs": [
            {
                "id": 12345,
                "title": "Senior Backend Engineer",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/12345?utm_source=x",
                "content": "<p>Build Python services.</p><script>evil()</script>",
            }
        ]
    }
    gh_jobs = parse_greenhouse_payload(gh_json, board_token="acme", company_name="Acme Corp")
    assert len(gh_jobs) == 1
    assert gh_jobs[0].source_tier == "tier_a"
    assert gh_jobs[0].connector == "greenhouse"
    assert gh_jobs[0].ats_req_id == "12345"
    assert gh_jobs[0].employer_entity == "acme"
    assert str(gh_jobs[0].canonical_url) == "https://boards.greenhouse.io/acme/jobs/12345"
    assert "evil()" not in gh_jobs[0].raw_description_sanitized

    gh_xml = """<jobs><job><id>99</id><title>Platform Engineer</title>
    <absolute_url>https://boards.greenhouse.io/acme/jobs/99</absolute_url>
    <content>Distributed systems</content></job></jobs>"""
    assert len(parse_greenhouse_payload(gh_xml, board_token="acme")) == 1

    lever_jobs = parse_lever_payload(
        [
            {
                "id": "lev-1",
                "text": "Staff Python Engineer",
                "hostedUrl": "https://jobs.lever.co/stripe/lev-1",
                "descriptionPlain": "FastAPI and Postgres.",
            }
        ],
        site="stripe",
    )
    assert len(lever_jobs) == 1
    assert lever_jobs[0].connector == "lever"
    assert lever_jobs[0].employer_entity == "stripe"

    ashby_jobs = parse_ashby_payload(
        {
            "jobs": [
                {
                    "id": "ash-7",
                    "title": "AI Systems Engineer",
                    "jobUrl": "https://jobs.ashbyhq.com/linear/ash-7",
                    "descriptionPlain": "Asyncio pipelines.",
                }
            ]
        },
        job_board_name="linear",
    )
    assert len(ashby_jobs) == 1
    assert ashby_jobs[0].connector == "ashby"
    assert ashby_jobs[0].employer_entity == "linear"


async def test_ats_feed_poller_records_health_metrics() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if "greenhouse" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 1,
                            "title": "Eng",
                            "absolute_url": "https://boards.greenhouse.io/a/jobs/1",
                            "content": "Python",
                        }
                    ]
                },
            )
        return httpx.Response(500)

    health = ConnectorHealthMonitor(empty_alert_threshold=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        poller = AtsFeedPoller(client=client, health_monitor=health)
        jobs = await poller.fetch_greenhouse("a")
        err_jobs = await poller.fetch_lever("b")

    assert len(jobs) == 1
    assert err_jobs == []
    summary = health.summary()
    assert summary["greenhouse"]["yielded_total"] == 1
    assert summary["lever"]["errors_total"] == 1
    assert summary["lever"]["empty_yield_alert"] == 1


async def test_polite_crawler_honors_robots_and_delegates_js_pages() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/robots.txt"):
            if "blocked.example.com" in url:
                return httpx.Response(200, text="User-agent: *\nDisallow: /jobs\n")
            return httpx.Response(200, text="User-agent: *\nCrawl-delay: 0\nAllow: /\n")
        if "js.example.com" in url:
            return httpx.Response(
                200, text='<div id="root"></div><script>enable javascript</script>'
            )
        return httpx.Response(
            200,
            text='<article class="job-card"><h2 class="job-title"><a href="/jobs/42">Backend Dev</a></h2><span class="company">Paystack</span></article>',
        )

    render_client = AsyncMock()
    render_client.render_page.return_value = MagicMock(
        status="OK",
        html_sanitized='<div class="job-listing"><a href="https://js.example.com/j/1">Remote Go Engineer</a><span class="company">Monzo</span></div>',
    )

    health = ConnectorHealthMonitor()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        crawler = PoliteBoardCrawler(
            client=client,
            render_client=render_client,
            health_monitor=health,
            default_delay_seconds=0.0,
        )
        blocked = await crawler.crawl_board("myjobmag", url="https://blocked.example.com/jobs")
        static_jobs = await crawler.crawl_board("jobberman", url="https://static.example.com/jobs")
        js_jobs = await crawler.crawl_board("trulyremote", url="https://js.example.com/jobs")

    assert blocked == []
    assert health.get_connector_metrics("myjobmag")["errors_total"] == 1
    assert len(static_jobs) == 1
    assert static_jobs[0].role_title == "Backend Dev"
    assert len(js_jobs) == 1
    assert js_jobs[0].role_title == "Remote Go Engineer"
    render_client.render_page.assert_awaited_once()


def test_forwarded_email_mime_parser_extracts_body_and_attachments() -> None:
    msg = EmailMessage()
    msg["Subject"] = "Fwd: [JUAB-LEAD] Acme - Senior Python Engineer"
    msg["From"] = "recruiter@example.com"
    msg["To"] = "apply@apply.yourdomain.com"
    msg.set_content(
        "Check out this role: https://boards.greenhouse.io/acme/jobs/777?utm_source=mail"
    )
    msg.add_attachment(
        b"Full JD attachment text. Apply at https://jobs.lever.co/acme/888",
        maintype="text",
        subtype="plain",
        filename="jd.txt",
    )

    specs = parse_forwarded_job_email(msg.as_bytes())
    assert len(specs) == 2
    assert all(s.connector == "email_forward" for s in specs)
    assert specs[0].company_name == "Acme"
    assert specs[0].role_title == "Senior Python Engineer"
    assert str(specs[0].canonical_url) == "https://boards.greenhouse.io/acme/jobs/777"


async def test_imap_listener_coordinates_forwarded_leads_without_consuming_ats_replies(
    monkeypatch: Any,
) -> None:
    reply_msg = (
        b"In-Reply-To: <outbox-123@apply.yourdomain.com>\r\nSubject: Re: Application\r\n\r\nThanks!"
    )
    lead_msg = b"Subject: [JUAB-LEAD] Beta - Backend Eng\r\n\r\nhttps://jobs.lever.co/beta/123"

    fake_client = AsyncMock()
    fake_client.wait_hello_from_server = AsyncMock()
    fake_client.login = AsyncMock(return_value=MagicMock(result="OK"))
    fake_client.select = AsyncMock(return_value=("OK", []))
    fake_client.search = AsyncMock(return_value=("OK", [b"10 11"]))
    fake_client.fetch = AsyncMock(
        side_effect=[
            ("OK", [reply_msg]),
            ("OK", [lead_msg]),
        ]
    )
    fake_client.logout = AsyncMock()

    monkeypatch.setattr(
        "src.execution.imap_listener.aioimaplib.IMAP4_SSL", lambda **_kw: fake_client
    )

    session = AsyncMock()
    session.execute.return_value = MagicMock(
        scalars=lambda: MagicMock(all=lambda: ["<outbox-123@apply.yourdomain.com>"])
    )

    listener = AsyncImapListener(
        host="imap.example.com",
        port=993,
        user="u",
        password="p",
        forwarded_leads_folder="JobLeads",
    )
    leads = await listener.poll_forwarded_leads(session=session)
    assert len(leads) == 1
    assert leads[0].company_name == "Beta"
    assert "11" in listener._processed_lead_uids
    assert "10" not in listener._processed_lead_uids


async def test_tier_b_search_serves_24h_cache_even_when_throttled() -> None:
    query = 'site:boards.greenhouse.io "Python" "Remote"'
    cache_key = compute_serper_cache_key(query, locale="en", page=1)
    cached_row = MagicMock(
        cache_key=cache_key,
        results_json=json.dumps(
            [
                {
                    "title": "Backend Engineer - Acme",
                    "link": "https://boards.greenhouse.io/acme/jobs/555",
                    "snippet": "Remote EMEA/UTC+1",
                }
            ]
        ),
        expires_at=datetime.now(UTC) + timedelta(hours=12),
    )

    session = AsyncMock()
    session.execute.return_value = MagicMock(scalar_one_or_none=lambda: cached_row)

    budget = MagicMock()
    budget.reserve_cloud_call = AsyncMock(
        side_effect=BudgetExceededError(scope="tier_b_soft", spent_usd=1.20, limit_usd=1.10)
    )

    client = TierBSearchClient(
        settings=Settings(ENVIRONMENT="test", SERPER_API_KEY="test-key"),
        budget_governor=budget,
    )
    hits = await client.search_dork(session, query)
    assert len(hits) == 1
    assert hits[0].source_tier == "tier_b"
    budget.reserve_cloud_call.assert_not_awaited()

    # Now test cache miss while throttled -> blocked without calling Serper.
    session_miss = AsyncMock()
    session_miss.execute.return_value = MagicMock(scalar_one_or_none=lambda: None)
    throttled_res = await client.search_dork(session_miss, query)
    assert throttled_res == []
    budget.reserve_cloud_call.assert_awaited_once()


async def test_freshness_verifier_handles_redirects_404_bot_block_and_spa() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "redirect" in url:
            return httpx.Response(302, headers={"Location": "https://example.com/final-job"})
        if "final-job" in url:
            return httpx.Response(200, text="<html><body>Senior Python Role</body></html>")
        if "closed" in url:
            return httpx.Response(
                200,
                text="<html><body>This job is closed. No longer accepting applications.</body></html>",
            )
        if "cf" in url:
            return httpx.Response(403, text="Attention Required! | Cloudflare")
        if "spa" in url:
            return httpx.Response(
                200, text='<div id="root"></div><script>enable javascript</script>'
            )
        return httpx.Response(404)

    render_client = AsyncMock()
    render_client.render_page.return_value = MagicMock(
        status="OK",
        final_url="https://example.com/spa",
        http_status=200,
        html_sanitized="<html><body>Active SPA Job</body></html>",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        r_ok = await check_url_freshness("https://example.com/redirect", client=client)
        r_closed = await check_url_freshness("https://example.com/closed", client=client)
        r_cf = await check_url_freshness("https://example.com/cf", client=client)
        r_spa = await check_url_freshness(
            "https://example.com/spa", client=client, render_client=render_client
        )

    assert r_ok.next_state == JobState.LIVE_VERIFIED
    assert r_ok.final_url == "https://example.com/final-job"
    assert r_closed.next_state == JobState.EXPIRED
    assert r_cf.next_state == JobState.RETRY
    assert r_spa.next_state == JobState.LIVE_VERIFIED


def test_health_monitor_throttled_preserves_empty_streak_and_unknown_charset() -> None:
    health = ConnectorHealthMonitor(empty_alert_threshold=3)
    health.record_fetch("serper_dork", status="empty", yielded=0)
    health.record_fetch("serper_dork", status="empty", yielded=0)
    health.record_fetch("serper_dork", status="throttled", yielded=0)
    assert health.get_connector_metrics("serper_dork")["consecutive_empty_runs"] == 2

    raw_unknown_charset = (
        b"Subject: [JUAB-LEAD] Acme - Backend Eng\r\n"
        b'Content-Type: text/plain; charset="x-unknown-charset"\r\n\r\n'
        b"Apply: https://boards.greenhouse.io/acme/jobs/999"
    )
    specs = parse_forwarded_job_email(raw_unknown_charset)
    assert len(specs) == 1
    assert str(specs[0].canonical_url) == "https://boards.greenhouse.io/acme/jobs/999"
