"""Pre-`NO_CHANNEL` multi-stage ChannelResolver (JD scan -> rendered DOM -> budgeted search)."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin, urlparse
from uuid import UUID

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import BounceSuppressionRow, JobRow
from src.core.logging import get_logger
from src.core.metrics import CHANNEL_RESOLVER_OUTCOMES_TOTAL
from src.ingestion.polite_crawlers import PlaywrightRenderClient, _validate_crawler_url
from src.ingestion.tier_b_search import TierBSearchClient
from src.intelligence.dedup import DedupCandidate, ThreeLayerDeduplicator
from src.queue.employer import (
    AtsPlatform,
    canonicalize_url,
    extract_employer_entity,
    infer_ats_platform,
)

logger = get_logger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>\"')\]`]+", re.IGNORECASE)
_MAILTO_RE = re.compile(r"mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")

_DEDICATED_ATS_PLATFORMS: frozenset[AtsPlatform] = frozenset(
    {"greenhouse", "lever", "ashby", "workable"}
)
_HIRING_LOCAL_PARTS: frozenset[str] = frozenset(
    {"jobs", "careers", "hiring", "talent", "recruiting", "hr", "apply", "recruitment"}
)
_IGNORED_LOCAL_PARTS: frozenset[str] = frozenset(
    {
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "support",
        "privacy",
        "security",
        "legal",
        "abuse",
        "postmaster",
        "mailer-daemon",
        "notifications",
        "newsletter",
    }
)
_APPLY_CTA_MARKERS: tuple[str, ...] = (
    "apply now",
    "apply for this",
    "apply online",
    "submit application",
)


@dataclass(frozen=True, slots=True)
class ChannelResolutionResult:
    """Outcome of `ChannelResolver.resolve`."""

    outcome: Literal[
        "resolved_ats",
        "resolved_email",
        "resolved_generic_form",
        "no_channel",
        "duplicate_applied",
    ]
    channel: Literal["playwright_ats", "resend_email"] | None = None
    ats_platform: AtsPlatform | None = None
    resolved_url: str | None = None
    recipient_email: str | None = None
    stage: str = "channel_resolver"


class _ChannelHtmlInspector(HTMLParser):
    """Single-pass HTML parser extracting iframes, links, mailto targets, and forms."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self.iframe_srcs: list[str] = []
        self.anchor_hrefs: list[tuple[str, str]] = []
        self.mailto_emails: list[str] = []
        self.has_application_form: bool = False
        self.apply_cta_urls: list[str] = []
        self._in_anchor = False
        self._current_href = ""
        self._anchor_text: list[str] = []
        self._in_form = False
        self._form_has_apply_input = False
        self._form_is_search_only = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if tag_l == "iframe":
            src = attr_map.get("src", "")
            if src:
                self.iframe_srcs.append(urljoin(self._base_url, src))
        elif tag_l == "a":
            href = attr_map.get("href", "")
            if href.lower().startswith("mailto:"):
                addr = href[7:].split("?", 1)[0].strip().lower()
                if addr:
                    self.mailto_emails.append(addr)
            elif href and not href.startswith("#") and not href.lower().startswith("javascript:"):
                self._in_anchor = True
                self._current_href = urljoin(self._base_url, href)
                self._anchor_text = []
        elif tag_l == "form":
            self._in_form = True
            self._form_has_apply_input = False
            self._form_is_search_only = False
            action = attr_map.get("action", "")
            if action and action.lower().startswith(("http://", "https://", "/")):
                resolved_action = urljoin(self._base_url, action)
                if infer_ats_platform(resolved_action) is not None:
                    self.iframe_srcs.append(resolved_action)
        elif tag_l in {"input", "textarea", "select"} and self._in_form:
            input_type = attr_map.get("type", "text").lower()
            name = attr_map.get("name", "").lower()
            if input_type == "search" or name in {"q", "query", "search"}:
                self._form_is_search_only = True
            elif (
                input_type in {"file", "email"}
                or tag_l == "textarea"
                or any(tok in name for tok in ("name", "email", "resume", "cv", "phone", "cover"))
            ):
                self._form_has_apply_input = True

    def handle_data(self, data: str) -> None:
        if self._in_anchor:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "a" and self._in_anchor:
            text = " ".join("".join(self._anchor_text).split()).strip()
            self.anchor_hrefs.append((self._current_href, text))
            lowered = text.lower()
            if lowered == "apply" or any(marker in lowered for marker in _APPLY_CTA_MARKERS):
                self.apply_cta_urls.append(self._current_href)
            self._in_anchor = False
            self._current_href = ""
            self._anchor_text = []
        elif tag_l == "form" and self._in_form:
            if self._form_has_apply_input and not self._form_is_search_only:
                self.has_application_form = True
            self._in_form = False


async def _default_mx_checker(domain: str) -> bool:
    """Verify MX record existence via Google DNS-over-HTTPS."""
    clean_domain = domain.strip().lower().rstrip(".")
    if not clean_domain or "." not in clean_domain:
        return False
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(
                "https://dns.google/resolve",
                params={"name": clean_domain, "type": "MX"},
            )
            resp.raise_for_status()
            data = resp.json()
            answers = data.get("Answer", [])
            return isinstance(answers, list) and len(answers) > 0
    except (httpx.HTTPError, ValueError):
        return False


def _filter_hiring_emails(emails: list[str], *, require_hiring_prefix: bool) -> list[str]:
    hiring: list[str] = []
    other: list[str] = []
    seen: set[str] = set()
    for raw in emails:
        addr = raw.strip().lower().rstrip(".,;:)")
        if not addr or "@" not in addr or addr in seen:
            continue
        local, _, domain = addr.partition("@")
        if not local or "." not in domain:
            continue
        if local in _IGNORED_LOCAL_PARTS or local.startswith("noreply"):
            continue
        seen.add(addr)
        if local in _HIRING_LOCAL_PARTS:
            hiring.append(addr)
        elif not require_hiring_prefix:
            other.append(addr)
    return hiring + other


class ChannelResolver:
    """Resolves `NO_CHANNEL` dead-ends via JD scan, rendered DOM, and budgeted search."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        render_client: PlaywrightRenderClient | None = None,
        search_client: TierBSearchClient | None = None,
        url_validator: Callable[[str], bool] | None = None,
        mx_checker: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._render_client = render_client
        self._search_client = search_client
        self._url_validator = url_validator or _validate_crawler_url
        self._mx_checker = mx_checker or _default_mx_checker
        self._dedup = ThreeLayerDeduplicator(settings=self._settings)

    async def _is_suppressed_email(
        self, session: AsyncSession, email: str, *, user_id: UUID | None = None
    ) -> bool:
        stmt = select(BounceSuppressionRow.suppression_id).where(
            func.lower(BounceSuppressionRow.recipient_email) == email.lower()
        )
        if user_id is not None:
            stmt = stmt.where(BounceSuppressionRow.user_id == user_id)
        row_id = (await session.execute(stmt)).scalar_one_or_none()
        return row_id is not None

    async def _evaluate_ats_url(
        self,
        session: AsyncSession,
        job: JobRow,
        raw_url: str,
        *,
        stage: str,
    ) -> ChannelResolutionResult | None:
        try:
            platform = infer_ats_platform(raw_url)
        except ValueError:
            return None
        if platform not in _DEDICATED_ATS_PLATFORMS:
            return None
        if not self._url_validator(raw_url):
            return None
        canonical = canonicalize_url(raw_url)
        dedup_res = await self._dedup.evaluate(
            session,
            DedupCandidate(
                job_id=job.job_id,
                canonical_url=canonical,
                ats_req_id=job.ats_req_id,
                content_hash=job.content_hash,
                employer_entity=extract_employer_entity(job.company_name, canonical),
                normalized_role_title=job.normalized_role_title,
                recipient_email=job.recipient_email,
            ),
        )
        if dedup_res.outcome == "applied_duplicate":
            return ChannelResolutionResult(
                outcome="duplicate_applied",
                resolved_url=canonical,
                stage=f"{stage}_duplicate",
            )
        return ChannelResolutionResult(
            outcome="resolved_ats",
            channel="playwright_ats",
            ats_platform=platform,
            resolved_url=canonical,
            stage=stage,
        )

    async def _first_unsuppressed_email(
        self,
        session: AsyncSession,
        candidates: list[str],
        *,
        user_id: UUID | None = None,
        verify_mx: bool = False,
    ) -> str | None:
        for email in candidates:
            if await self._is_suppressed_email(session, email, user_id=user_id):
                continue
            if verify_mx:
                domain = email.partition("@")[2]
                if not await self._mx_checker(domain):
                    continue
            return email
        return None

    async def _inspect_html(
        self,
        session: AsyncSession,
        job: JobRow,
        html: str,
        base_url: str,
        *,
        stage: str,
    ) -> tuple[ChannelResolutionResult | None, list[str]]:
        inspector = _ChannelHtmlInspector(base_url)
        inspector.feed(html)
        inspector.close()

        candidate_urls = list(inspector.iframe_srcs) + [href for href, _ in inspector.anchor_hrefs]
        for url in candidate_urls:
            res = await self._evaluate_ats_url(session, job, url, stage=stage)
            if res is not None:
                return res, []

        mailto_candidates = _filter_hiring_emails(
            inspector.mailto_emails, require_hiring_prefix=False
        )
        text_emails = _filter_hiring_emails(_EMAIL_RE.findall(html), require_hiring_prefix=True)
        email = await self._first_unsuppressed_email(
            session, mailto_candidates + text_emails, user_id=job.user_id
        )
        if email is not None:
            return (
                ChannelResolutionResult(
                    outcome="resolved_email",
                    channel="resend_email",
                    recipient_email=email,
                    stage=stage,
                ),
                [],
            )

        if self._settings.GENERIC_FORM_ENABLED and (
            inspector.has_application_form or inspector.apply_cta_urls
        ):
            target = canonicalize_url(base_url)
            if not inspector.has_application_form and inspector.apply_cta_urls:
                cta_url = inspector.apply_cta_urls[0]
                if self._url_validator(cta_url):
                    target = canonicalize_url(cta_url)
            return (
                ChannelResolutionResult(
                    outcome="resolved_generic_form",
                    channel="playwright_ats",
                    ats_platform="generic_form",
                    resolved_url=target,
                    stage=stage,
                ),
                [],
            )

        base_host = urlparse(base_url).netloc.lower()
        subpages = [
            href
            for href, text in inspector.anchor_hrefs
            if urlparse(href).netloc.lower() == base_host
            and any(
                tok in href.lower() or tok in text.lower() for tok in ("career", "contact", "jobs")
            )
            and href != base_url
        ]
        return None, subpages[:1]

    async def resolve(self, session: AsyncSession, *, job: JobRow) -> ChannelResolutionResult:
        """Attempt to resolve an application channel before falling back to `NO_CHANNEL`."""
        result = await self._resolve_inner(session, job=job)
        CHANNEL_RESOLVER_OUTCOMES_TOTAL.labels(outcome=result.outcome).inc()
        logger.info(
            "channel_resolver_completed",
            job_id=str(job.job_id),
            outcome=result.outcome,
            channel=result.channel,
            ats_platform=result.ats_platform,
            stage=result.stage,
            trace_id=job.trace_id,
        )
        return result

    async def _resolve_inner(
        self, session: AsyncSession, *, job: JobRow
    ) -> ChannelResolutionResult:
        desc = job.raw_description_sanitized or ""

        # 1. Deterministic JD Scan
        for raw_url in _URL_RE.findall(desc):
            ats_res = await self._evaluate_ats_url(
                session, job, raw_url.rstrip(".,;:)>"), stage="channel_resolver_jd"
            )
            if ats_res is not None:
                return ats_res

        mailto_jd = _filter_hiring_emails(_MAILTO_RE.findall(desc), require_hiring_prefix=False)
        plain_jd = _filter_hiring_emails(_EMAIL_RE.findall(desc), require_hiring_prefix=True)
        jd_email = await self._first_unsuppressed_email(
            session, mailto_jd + plain_jd, user_id=job.user_id
        )
        if jd_email is not None:
            return ChannelResolutionResult(
                outcome="resolved_email",
                channel="resend_email",
                recipient_email=jd_email,
                stage="channel_resolver_jd",
            )

        # 2. Rendered DOM & Iframe Inspection via juab-playwright /rpc/render
        if self._render_client is not None and self._url_validator(job.canonical_url):
            rendered = await self._render_client.render_page(
                job.canonical_url, timeout_ms=10000, wait_until="networkidle"
            )
            if rendered.status == "OK":
                final_url = str(getattr(rendered, "final_url", None) or job.canonical_url)
                final_ats = await self._evaluate_ats_url(
                    session, job, final_url, stage="channel_resolver_render_redirect"
                )
                if final_ats is not None:
                    return final_ats

                html = rendered.html_sanitized or ""
                if html:
                    dom_res, subpages = await self._inspect_html(
                        session, job, html, final_url, stage="channel_resolver_render"
                    )
                    if dom_res is not None:
                        return dom_res
                    for sub_url in subpages:
                        if not self._url_validator(sub_url):
                            continue
                        sub_rendered = await self._render_client.render_page(
                            sub_url, timeout_ms=10000, wait_until="networkidle"
                        )
                        if sub_rendered.status == "OK" and sub_rendered.html_sanitized:
                            sub_res, _ = await self._inspect_html(
                                session,
                                job,
                                sub_rendered.html_sanitized,
                                str(getattr(sub_rendered, "final_url", None) or sub_url),
                                stage="channel_resolver_render_subpage",
                            )
                            if sub_res is not None:
                                return sub_res

        # 3. Budget-Governed Cached Search + MX Check
        if self._settings.CHANNEL_RESOLVER_ENABLE_SEARCH and self._search_client is not None:
            company = job.company_name.strip().replace('"', "")
            if company and company.lower() != "unknown":
                query = (
                    f'"{company}" ("careers@" OR "jobs@" OR "greenhouse.io" OR '
                    '"lever.co" OR "ashbyhq.com" OR "apply.workable.com")'
                )
                organic, _ = await self._search_client.search_raw(session, query)
                for item in organic:
                    link = str(item.get("link") or "").strip()
                    if link:
                        ats_res = await self._evaluate_ats_url(
                            session, job, link, stage="channel_resolver_search"
                        )
                        if ats_res is not None:
                            return ats_res
                    snippet = f"{item.get('title', '')} {item.get('snippet', '')}"
                    search_emails = _filter_hiring_emails(
                        _EMAIL_RE.findall(snippet), require_hiring_prefix=True
                    )
                    verified_email = await self._first_unsuppressed_email(
                        session, search_emails, user_id=job.user_id, verify_mx=True
                    )
                    if verified_email is not None:
                        return ChannelResolutionResult(
                            outcome="resolved_email",
                            channel="resend_email",
                            recipient_email=verified_email,
                            stage="channel_resolver_search",
                        )

        return ChannelResolutionResult(outcome="no_channel", stage="channel_resolver")
