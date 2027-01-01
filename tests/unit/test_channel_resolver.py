"""Unit tests for Stage 2 & 4 `ChannelResolver`, backlog sweep, and API endpoint."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from src.core.config import Settings
from src.core.db import JobRow
from src.core.schemas.domain import JobState
from src.intelligence.channel_resolver import ChannelResolver
from src.main import create_app
from src.worker import sweep_no_channel_backlog


class _FakeResult:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    def __init__(
        self,
        jobs: list[JobRow] | None = None,
        *,
        suppressed_emails: set[str] | None = None,
    ) -> None:
        self.jobs = jobs or []
        self.suppressed = {e.lower() for e in (suppressed_emails or set())}

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def begin(self) -> _FakeSession:
        return self

    async def execute(self, stmt: Any) -> _FakeResult:
        sql = str(stmt)
        params = stmt.compile().params
        if "FROM bounce_suppression" in sql:
            for val in params.values():
                if isinstance(val, str) and val.lower() in self.suppressed:
                    return _FakeResult([uuid4()])
            return _FakeResult([])
        if "FROM jobs" in sql:
            return _FakeResult(self.jobs)
        return _FakeResult([])

    async def flush(self) -> None:
        return None


class _FakeRenderClient:
    def __init__(self, pages: dict[str, tuple[str, str]]) -> None:
        self._pages = pages
        self.calls: list[str] = []

    async def render_page(
        self,
        url: str,
        *,
        timeout_ms: int = 15000,
        wait_until: str = "networkidle",
        ats_platform: Any = None,
    ) -> Any:
        self.calls.append(url)
        status, html = self._pages.get(url, ("EXPIRED_OR_404", ""))
        return SimpleNamespace(status=status, final_url=url, html_sanitized=html)


class _FakeSearchClient:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    async def search_raw(
        self, session: Any, query: str, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        return (self._items, False)


def _make_job(
    *,
    canonical_url: str = "https://acme.example.com/jobs/backend",
    desc: str = "Build distributed systems.",
    state: JobState = JobState.GEO_APPROVED,
) -> JobRow:
    now = datetime.now(UTC)
    return JobRow(
        job_id=uuid4(),
        source_tier="tier_b",
        connector="serper_dork",
        canonical_url=canonical_url,
        ats_req_id=None,
        content_hash="hash-1",
        company_name="Acme Corp",
        employer_entity="acme.example.com",
        role_title="Backend Engineer",
        normalized_role_title="backend engineer",
        raw_description_sanitized=desc,
        state=state.value,
        trace_id="trace-cr",
        discovered_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_channel_resolver_jd_scan_extracts_workable_and_filters_noreply() -> None:
    job = _make_job(
        desc="Questions? Email noreply@acme.com or apply at https://apply.workable.com/acme/j/12345/"
    )
    resolver = ChannelResolver(settings=Settings(), url_validator=lambda _: True)
    res = await resolver.resolve(_FakeSession(), job=job)  # type: ignore[arg-type]
    assert res.outcome == "resolved_ats"
    assert res.channel == "playwright_ats"
    assert res.ats_platform == "workable"
    assert res.resolved_url == "https://apply.workable.com/acme/j/12345"


@pytest.mark.asyncio
async def test_channel_resolver_render_extracts_embedded_ashby_iframe() -> None:
    job = _make_job()
    render_client = _FakeRenderClient(
        {
            job.canonical_url: (
                "OK",
                '<html><body><iframe src="https://jobs.ashbyhq.com/acme/role-1"></iframe></body></html>',
            )
        }
    )
    resolver = ChannelResolver(
        settings=Settings(),
        render_client=render_client,
        url_validator=lambda _: True,
    )
    res = await resolver.resolve(_FakeSession(), job=job)  # type: ignore[arg-type]
    assert res.outcome == "resolved_ats"
    assert res.ats_platform == "ashby"
    assert res.resolved_url == "https://jobs.ashbyhq.com/acme/role-1"


@pytest.mark.asyncio
async def test_channel_resolver_render_follows_one_careers_subpage_and_detects_generic_form() -> (
    None
):
    job = _make_job()
    sub_url = "https://acme.example.com/careers"
    render_client = _FakeRenderClient(
        {
            job.canonical_url: ("OK", '<html><body><a href="/careers">Careers</a></body></html>'),
            sub_url: (
                "OK",
                '<html><body><form method="post"><input type="email" name="email" required></form></body></html>',
            ),
        }
    )
    resolver = ChannelResolver(
        settings=Settings(GENERIC_FORM_ENABLED=True),
        render_client=render_client,
        url_validator=lambda _: True,
    )
    res = await resolver.resolve(_FakeSession(), job=job)  # type: ignore[arg-type]
    assert res.outcome == "resolved_generic_form"
    assert res.channel == "playwright_ats"
    assert res.ats_platform == "generic_form"
    assert res.resolved_url == sub_url


@pytest.mark.asyncio
async def test_channel_resolver_search_fallback_validates_mx() -> None:
    job = _make_job()
    search_client = _FakeSearchClient(
        [
            {
                "link": "https://acme.example.com/about",
                "title": "Careers",
                "snippet": "Send CV to careers@acme.example.com",
            }
        ]
    )
    resolver_no_mx = ChannelResolver(
        settings=Settings(CHANNEL_RESOLVER_ENABLE_SEARCH=True),
        search_client=search_client,  # type: ignore[arg-type]
        mx_checker=lambda _: _async_bool(False),
    )
    res_fail = await resolver_no_mx.resolve(_FakeSession(), job=job)  # type: ignore[arg-type]
    assert res_fail.outcome == "no_channel"

    resolver_ok_mx = ChannelResolver(
        settings=Settings(CHANNEL_RESOLVER_ENABLE_SEARCH=True),
        search_client=search_client,  # type: ignore[arg-type]
        mx_checker=lambda _: _async_bool(True),
    )
    res_ok = await resolver_ok_mx.resolve(_FakeSession(), job=job)  # type: ignore[arg-type]
    assert res_ok.outcome == "resolved_email"
    assert res_ok.recipient_email == "careers@acme.example.com"


async def _async_bool(val: bool) -> bool:
    return val


@pytest.mark.asyncio
async def test_sweep_no_channel_backlog_and_api_endpoint() -> None:
    job = _make_job(
        desc="Email talent@acme.example.com",
        state=JobState.NO_CHANNEL,
    )
    session = _FakeSession(jobs=[job])
    resolver = ChannelResolver(settings=Settings(), url_validator=lambda _: True)

    counts = await sweep_no_channel_backlog(
        session,  # type: ignore[arg-type]
        channel_resolver=resolver,
        batch_size=10,
    )
    assert counts == {"checked": 1, "resolved_ats": 0, "resolved_email": 1, "still_no_channel": 0}
    assert job.state == JobState.AWAITING_APPROVAL.value
    assert job.recipient_email == "talent@acme.example.com"

    # API endpoint test
    job2 = _make_job(desc="Email jobs@acme.example.com", state=JobState.NO_CHANNEL)
    app = create_app(settings=Settings(ENVIRONMENT="test", AUTH_MODE="single_tenant"))
    app.state.session_factory = lambda: _FakeSession(jobs=[job2])
    app.state.channel_resolver = resolver

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.post("/v1/leads/resolve-no-channel", json={"job_id": str(job2.job_id)})
    assert resp.status_code == 200
    assert resp.json()["resolved_email"] == 1
    assert job2.state == JobState.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_lead_diff_includes_manual_apply_kit_for_no_channel() -> None:
    job = _make_job(
        canonical_url="https://acme.example.com/careers/apply",
        state=JobState.NO_CHANNEL,
    )
    job.reconcile_notes = "offsite_redirect: https://acme.example.com/careers/apply"
    job.screening_answers_override = {"why_acme": "Distributed systems fit"}
    app = create_app(settings=Settings(ENVIRONMENT="test", AUTH_MODE="single_tenant"))
    app.state.session_factory = lambda: _FakeSession(jobs=[job])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        resp = await client.get(f"/v1/leads/{job.job_id}/diff")
    assert resp.status_code == 200
    kit = resp.json()["manual_apply_kit"]
    assert kit is not None
    assert kit["apply_url"] == "https://acme.example.com/careers/apply"
    assert kit["custom_answers"]["why_acme"] == "Distributed systems fit"
    assert "full_name" in kit["profile_fields"]
    assert "desired_salary" in kit["sensitive_fields"]
