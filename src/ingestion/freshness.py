"""Redirect resolution and live-URL freshness verification for DEDUPED leads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.logging import get_logger
from src.core.schemas.domain import JobState
from src.ingestion.polite_crawlers import PlaywrightRenderClient
from src.queue.employer import canonicalize_url
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)

_CLOSED_MARKERS: tuple[str, ...] = (
    "no longer accepting applications",
    "this job is no longer available",
    "job has expired",
    "position has been filled",
    "this job is closed",
    "the job you are looking for was not found",
    "page not found",
)
_BOT_BLOCK_MARKERS: tuple[str, ...] = (
    "attention required! | cloudflare",
    "cf-browser-verification",
    "checking your browser before accessing",
    "just a moment...",
)
_SPA_INCONCLUSIVE_MARKERS: tuple[str, ...] = (
    "enable javascript",
    "__next_data__",
    'id="root"></div>',
    'id="app"></div>',
)


@dataclass(frozen=True, slots=True)
class FreshnessResult:
    """Outcome of live-URL freshness verification."""

    status: Literal["LIVE_VERIFIED", "EXPIRED_OR_404", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: str
    http_status: int | None = None
    next_state: JobState = JobState.LIVE_VERIFIED


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in markers)


def _infer_render_platform(
    url: str,
) -> (
    Literal["wellfound", "indeed", "trulyremotework", "trulyremote", "myjobmag", "jobberman"] | None
):
    host = urlparse(url).netloc.lower().split(":")[0]
    if host == "wellfound.com" or host.endswith(".wellfound.com"):
        return "wellfound"
    if host == "indeed.com" or host.endswith(".indeed.com"):
        return "indeed"
    if host == "trulyremotework.com" or host.endswith(".trulyremotework.com"):
        return "trulyremotework"
    if host == "trulyremote.co" or host.endswith(".trulyremote.co"):
        return "trulyremote"
    if host == "myjobmag.com" or host.endswith(".myjobmag.com"):
        return "myjobmag"
    if host == "jobberman.com" or host.endswith(".jobberman.com"):
        return "jobberman"
    return None


async def _verify_via_render_client(
    target_url: str,
    *,
    render_client: PlaywrightRenderClient,
    ats_platform: Literal[
        "greenhouse",
        "lever",
        "ashby",
        "workable",
        "wellfound",
        "indeed",
        "trulyremotework",
        "trulyremote",
        "myjobmag",
        "jobberman",
        "generic_form",
    ]
    | None = None,
) -> FreshnessResult:
    rendered = await render_client.render_page(target_url, ats_platform=ats_platform)
    rendered_final = canonicalize_url(str(getattr(rendered, "final_url", None) or target_url))
    rendered_code = getattr(rendered, "http_status", None)
    if rendered.status in {"EXPIRED_OR_404", "SSRF_BLOCKED"}:
        return FreshnessResult(
            status=rendered.status,  # type: ignore[arg-type]
            final_url=rendered_final,
            http_status=rendered_code,
            next_state=JobState.EXPIRED,
        )
    if rendered.status == "BOT_BLOCKED":
        return FreshnessResult(
            status="BOT_BLOCKED",
            final_url=rendered_final,
            http_status=rendered_code,
            next_state=JobState.RETRY,
        )
    if rendered.status == "OK":
        if rendered_code is not None and int(rendered_code) >= 400:
            return FreshnessResult(
                status="FAILED",
                final_url=rendered_final,
                http_status=rendered_code,
                next_state=JobState.RETRY,
            )
        html_clean = rendered.html_sanitized or ""
        if _contains_any(html_clean, _CLOSED_MARKERS):
            return FreshnessResult(
                status="EXPIRED_OR_404",
                final_url=rendered_final,
                http_status=rendered_code,
                next_state=JobState.EXPIRED,
            )
        return FreshnessResult(
            status="LIVE_VERIFIED",
            final_url=rendered_final,
            http_status=rendered_code,
            next_state=JobState.LIVE_VERIFIED,
        )
    return FreshnessResult(
        status="FAILED",
        final_url=rendered_final,
        http_status=rendered_code,
        next_state=JobState.RETRY,
    )


async def check_url_freshness(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    render_client: PlaywrightRenderClient | None = None,
    timeout_seconds: float = 15.0,
) -> FreshnessResult:
    """Verify whether a job URL is live, redirecting cleanly, expired, or bot-blocked."""
    render_platform = _infer_render_platform(url)
    # Try public HTTP freshness check first so live pages do not require an application session.
    try:
        if client is not None:
            resp = await client.get(url, follow_redirects=True, timeout=timeout_seconds)
        else:
            async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True) as local:
                resp = await local.get(url)
    except httpx.HTTPError:
        if render_platform is not None and render_client is not None:
            return await _verify_via_render_client(
                canonicalize_url(url),
                render_client=render_client,
                ats_platform=render_platform,
            )
        return FreshnessResult(
            status="FAILED",
            final_url=canonicalize_url(url),
            http_status=None,
            next_state=JobState.RETRY,
        )

    if (
        render_platform is not None
        and render_client is not None
        and resp.status_code in {403, 429, 503}
    ):
        return await _verify_via_render_client(
            canonicalize_url(url),
            render_client=render_client,
            ats_platform=render_platform,
        )

    final_url = canonicalize_url(str(resp.url))
    body = resp.text or ""

    if resp.status_code in {404, 410}:
        return FreshnessResult(
            status="EXPIRED_OR_404",
            final_url=final_url,
            http_status=resp.status_code,
            next_state=JobState.EXPIRED,
        )

    if resp.status_code in {403, 429} or _contains_any(body, _BOT_BLOCK_MARKERS):
        return FreshnessResult(
            status="BOT_BLOCKED",
            final_url=final_url,
            http_status=resp.status_code,
            next_state=JobState.RETRY,
        )

    if _contains_any(body, _CLOSED_MARKERS):
        return FreshnessResult(
            status="EXPIRED_OR_404",
            final_url=final_url,
            http_status=resp.status_code,
            next_state=JobState.EXPIRED,
        )

    is_inconclusive = resp.status_code >= 400 or (
        _contains_any(body, _SPA_INCONCLUSIVE_MARKERS) and len(body.strip()) < 2000
    )
    if is_inconclusive:
        if render_client is None:
            return FreshnessResult(
                status="FAILED",
                final_url=final_url,
                http_status=resp.status_code,
                next_state=JobState.RETRY,
            )
        return await _verify_via_render_client(
            final_url,
            render_client=render_client,
            ats_platform=render_platform,
        )

    if resp.status_code >= 400:
        return FreshnessResult(
            status="FAILED",
            final_url=final_url,
            http_status=resp.status_code,
            next_state=JobState.RETRY,
        )

    return FreshnessResult(
        status="LIVE_VERIFIED",
        final_url=final_url,
        http_status=resp.status_code,
        next_state=JobState.LIVE_VERIFIED,
    )


async def verify_job_freshness(
    session: AsyncSession,
    *,
    job_id: UUID,
    target_url: str,
    client: httpx.AsyncClient | None = None,
    render_client: PlaywrightRenderClient | None = None,
    max_retries: int = 3,
) -> FreshnessResult:
    """Verify URL freshness and transition `DEDUPED` -> `LIVE_VERIFIED` / `EXPIRED` / `RETRY`."""
    result = await check_url_freshness(
        target_url,
        client=client,
        render_client=render_client,
    )

    if result.next_state == JobState.LIVE_VERIFIED:
        await transition_job_state(
            session,
            job_id,
            JobState.LIVE_VERIFIED,
            stage="freshness_verifier",
        )
    elif result.next_state == JobState.EXPIRED:
        await transition_job_state(
            session,
            job_id,
            JobState.EXPIRED,
            stage="freshness_verifier",
            clear_lease=True,
        )
    else:
        updated = await retry_or_fail_job(
            session,
            job_id,
            stage="freshness_verifier",
            max_retries=max_retries,
        )
        return FreshnessResult(
            status=result.status,
            final_url=result.final_url,
            http_status=result.http_status,
            next_state=JobState(updated.state),
        )

    logger.info(
        "job_freshness_verified",
        job_id=str(job_id),
        status=result.status,
        next_state=result.next_state.value,
        stage="freshness_verifier",
    )
    return result
