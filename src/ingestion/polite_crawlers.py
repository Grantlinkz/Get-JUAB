"""Polite robots.txt-compliant Tier A job-board crawlers (MyJobMag, Jobberman, TrulyRemote)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections.abc import Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, ClassVar, Literal, Protocol
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
from uuid import uuid4

import httpx
from pydantic import TypeAdapter

from src.core.logging import get_logger
from src.core.schemas.domain import JobSpec, JobState
from src.ingestion.health import ConnectorHealthMonitor
from src.intelligence.sanitizer import sanitize_text
from src.queue.employer import canonicalize_url, extract_employer_entity

logger = get_logger(__name__)

_ANY_URL_ADAPTER = TypeAdapter(str)
_JS_SHELL_MARKERS: tuple[str, ...] = (
    "enable javascript",
    "__next_data__",
    'id="root"></div>',
    'id="app"></div>',
    "loading...",
)


_HTML_VOID_ELEMENTS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_DENIED_HOSTS: frozenset[str] = frozenset(
    {
        "juab-core",
        "juab-db",
        "juab-web",
        "juab-playwright",
        "localhost",
        "localhost.localdomain",
    }
)
_DENIED_SUFFIXES: tuple[str, ...] = (".internal", ".local", ".localhost")
_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos if info[4]]


def _is_ip_blocked(raw_ip: str) -> bool:
    cleaned = raw_ip.strip().split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return True
    if (
        isinstance(addr, ipaddress.IPv6Address)
        and addr.ipv4_mapped is not None
        and _is_ip_blocked(str(addr.ipv4_mapped))
    ):
        return True
    if (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    ):
        return True
    return any(addr in net for net in _BLOCKED_NETWORKS)


def _is_hostname_denied(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host or host in _DENIED_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in _DENIED_SUFFIXES)


def _resolve_safe_ips(
    url: str,
    *,
    dns_resolver: Callable[[str], list[str]] | None = None,
    skip_dns: bool = False,
) -> list[str] | None:
    """Validate URL safety and return safe resolved IPs (or `[]` when DNS is skipped)."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if _is_hostname_denied(hostname):
        return None
    try:
        ipaddress.ip_address(hostname)
        return None if _is_ip_blocked(hostname) else [hostname]
    except ValueError:
        pass

    if skip_dns:
        return []

    resolver = dns_resolver or _default_dns_resolver
    try:
        resolved_ips = resolver(hostname)
    except OSError:
        return None
    if not resolved_ips:
        return None
    if any(_is_ip_blocked(ip_str) for ip_str in resolved_ips):
        return None
    return resolved_ips


def _validate_crawler_url(
    url: str,
    *,
    dns_resolver: Callable[[str], list[str]] | None = None,
    skip_dns: bool = False,
) -> bool:
    return _resolve_safe_ips(url, dns_resolver=dns_resolver, skip_dns=skip_dns) is not None


_EXTERNAL_ATS_HOSTS: frozenset[str] = frozenset(
    {
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "jobs.lever.co",
        "jobs.ashbyhq.com",
    }
)
_RENDER_ATS_PLATFORMS: frozenset[str] = frozenset(
    {
        "greenhouse",
        "lever",
        "ashby",
        "wellfound",
        "indeed",
        "trulyremotework",
        "trulyremote",
        "myjobmag",
        "jobberman",
    }
)


class RenderResponseLike(Protocol):
    """Minimal protocol for `juab-playwright` `/rpc/render` response."""

    @property
    def status(self) -> str: ...

    @property
    def html_sanitized(self) -> str | None: ...


class PlaywrightRenderClient(Protocol):
    """Protocol for delegating JS-heavy pages to `juab-playwright` `POST /rpc/render`."""

    async def render_page(
        self,
        url: str,
        *,
        timeout_ms: int = 15000,
        wait_until: str = "networkidle",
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
    ) -> RenderResponseLike: ...


class _JobCardHTMLParser(HTMLParser):
    """Stdlib HTML parser extracting job links, titles, companies, and snippets."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self.cards: list[dict[str, str]] = []
        self._in_card = False
        self._card_depth = 0
        self._current_href = ""
        self._current_title_parts: list[str] = []
        self._current_company_parts: list[str] = []
        self._current_desc_parts: list[str] = []
        self._capture_target: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").lower()
        tag_l = tag.lower()

        is_card_root = tag_l in {"article", "li", "div"} and any(
            tok in classes for tok in ("job-card", "job-listing", "job_item", "search-result")
        )
        if not self._in_card and is_card_root:
            self._in_card = True
            self._card_depth = 1
            raw_data_url = attr_map.get("data-url", "")
            self._current_href = urljoin(self._base_url, raw_data_url) if raw_data_url else ""
            self._current_title_parts = []
            self._current_company_parts = []
            self._current_desc_parts = []
            self._capture_target = None
            return

        if self._in_card:
            self._card_depth += 1
            if tag_l == "a" and not self._current_href and attr_map.get("href"):
                self._current_href = urljoin(self._base_url, attr_map["href"])
                self._capture_target = "title"
            elif any(tok in classes for tok in ("company", "employer")):
                self._capture_target = "company"
            elif any(tok in classes for tok in ("title", "job-title")) or tag_l in {"h2", "h3"}:
                self._capture_target = "title"
            elif any(tok in classes for tok in ("summary", "description", "snippet")):
                self._capture_target = "desc"

    def handle_data(self, data: str) -> None:
        if not self._in_card:
            return
        text = data.strip()
        if not text:
            return
        if self._capture_target == "title":
            self._current_title_parts.append(text)
        elif self._capture_target == "company":
            self._current_company_parts.append(text)
        elif self._capture_target == "desc":
            self._current_desc_parts.append(text)
        else:
            self._current_desc_parts.append(text)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_card:
            return
        self._capture_target = None
        self._card_depth -= 1
        if self._card_depth <= 0:
            title = " ".join(self._current_title_parts).strip()
            company = " ".join(self._current_company_parts).strip() or "Unknown"
            desc = " ".join(self._current_desc_parts).strip() or title
            if self._current_href and title:
                self.cards.append(
                    {
                        "url": self._current_href,
                        "title": title,
                        "company": company,
                        "description": desc,
                    }
                )
            self._in_card = False


def parse_board_html(
    html_text: str,
    *,
    base_url: str,
    connector: str,
    trace_id: str | None = None,
) -> list[JobSpec]:
    """Parse job cards from static or rendered HTML using stdlib `html.parser`."""
    parser = _JobCardHTMLParser(base_url)
    parser.feed(html_text)
    parser.close()

    jobs: list[JobSpec] = []
    for card in parser.cards:
        canonical = canonicalize_url(card["url"])
        company = sanitize_text(card["company"]) or "Unknown"
        title = sanitize_text(card["title"])
        desc = sanitize_text(card["description"]) or title
        if not title:
            continue
        jobs.append(
            JobSpec(
                job_id=uuid4(),
                source_tier="tier_a",
                connector=connector,
                canonical_url=_ANY_URL_ADAPTER.validate_python(canonical),  # type: ignore[arg-type]
                ats_req_id=None,
                company_name=company,
                employer_entity=extract_employer_entity(company, canonical),
                role_title=title,
                raw_description_sanitized=desc,
                state=JobState.DISCOVERED,
                discovered_at=datetime.now(UTC),
                trace_id=trace_id or f"ingest-{connector}-{uuid4().hex[:12]}",
            )
        )
    return jobs


class _DetailPageHTMLParser(HTMLParser):
    """Extract full job description text and off-site apply targets from a detail page."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._skip_depth = 0
        self._desc_depth = 0
        self._desc_parts: list[str] = []
        self._body_parts: list[str] = []
        self.external_ats_url: str | None = None
        self.mailto_email: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _HTML_VOID_ELEMENTS:
            return
        if tag_l in {"script", "style", "noscript", "nav", "header", "footer"}:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            self._skip_depth += 1
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").lower()
        elem_id = attr_map.get("id", "").lower()

        if self._desc_depth > 0:
            self._desc_depth += 1
        elif tag_l in {"main", "article"} or any(
            tok in classes or tok in elem_id
            for tok in ("job-description", "job_description", "description", "job-details")
        ):
            self._desc_depth = 1

        if tag_l == "a" and attr_map.get("href"):
            href = attr_map["href"].strip()
            if href.lower().startswith("mailto:") and self.mailto_email is None:
                addr = href[7:].split("?", 1)[0].strip()
                if addr and "@" in addr:
                    self.mailto_email = addr
            elif self.external_ats_url is None:
                abs_url = urljoin(self._base_url, href)
                host = urlparse(abs_url).netloc.lower().split(":")[0]
                if host in _EXTERNAL_ATS_HOSTS:
                    self.external_ats_url = canonicalize_url(abs_url)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        text = data.strip()
        if not text:
            return
        if self._desc_depth > 0:
            self._desc_parts.append(text)
        else:
            self._body_parts.append(text)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _HTML_VOID_ELEMENTS:
            return
        if self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._desc_depth > 0:
            self._desc_depth -= 1

    def get_description(self) -> str:
        parts = self._desc_parts if self._desc_parts else self._body_parts
        return " ".join(parts).strip()


def parse_detail_page(html_text: str, *, base_url: str) -> tuple[str, str | None, str | None]:
    """Return `(sanitized_description, external_ats_url, mailto_email)` from detail HTML."""
    parser = _DetailPageHTMLParser(base_url)
    parser.feed(html_text)
    parser.close()
    return sanitize_text(parser.get_description()), parser.external_ats_url, parser.mailto_email


def _looks_js_heavy(html_text: str) -> bool:
    lowered = html_text.lower()
    return any(marker in lowered for marker in _JS_SHELL_MARKERS)


class PoliteBoardCrawler:
    """`robots.txt`-compliant, rate-limited Tier A crawler for niche job boards."""

    BOARD_URLS: ClassVar[dict[str, str]] = {
        "myjobmag": "https://www.myjobmag.com/jobs",
        "jobberman": "https://www.jobberman.com/jobs",
        "trulyremote": "https://trulyremote.co/",
        "trulyremotework": "https://trulyremotework.com/",
    }

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        render_client: PlaywrightRenderClient | None = None,
        health_monitor: ConnectorHealthMonitor | None = None,
        user_agent: str = "GetJUABBot/1.1 (+https://apply.yourdomain.com)",
        default_delay_seconds: float = 1.0,
        timeout_seconds: float = 15.0,
        dns_resolver: Callable[[str], list[str]] | None = None,
    ) -> None:
        self._external_client = client
        self._render_client = render_client
        self._health = health_monitor or ConnectorHealthMonitor()
        self._user_agent = user_agent
        self._default_delay_seconds = max(0.0, default_delay_seconds)
        self._timeout = timeout_seconds
        self._dns_resolver = dns_resolver
        self._robots_cache: dict[str, RobotFileParser] = {}
        self._last_host_fetch: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}

    async def _is_url_safe(self, url: str) -> bool:
        skip_dns = self._external_client is not None and self._dns_resolver is None
        return await asyncio.to_thread(
            _validate_crawler_url,
            url,
            dns_resolver=self._dns_resolver,
            skip_dns=skip_dns,
        )

    async def _fetch_once(self, url: str) -> tuple[int, str, str | None]:
        headers = {"User-Agent": self._user_agent}
        if self._external_client is not None:
            if not await self._is_url_safe(url):
                raise httpx.HTTPError(f"Blocked unsafe URL: {url}")
            resp = await self._external_client.get(
                url, headers=headers, timeout=self._timeout, follow_redirects=False
            )
        else:
            resolved_ips = await asyncio.to_thread(
                _resolve_safe_ips,
                url,
                dns_resolver=self._dns_resolver,
                skip_dns=False,
            )
            if not resolved_ips:
                raise httpx.HTTPError(f"Blocked unsafe URL: {url}")
            parsed = urlparse(url.strip())
            hostname = (parsed.hostname or "").strip()
            pinned_headers = {**headers, "Host": parsed.netloc}
            extensions: dict[str, Any] = (
                {"sni_hostname": hostname} if parsed.scheme.lower() == "https" else {}
            )
            last_error: httpx.HTTPError | None = None
            resp = None
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=False) as client:
                for target_ip in resolved_ips:
                    ip_host = f"[{target_ip}]" if ":" in target_ip else target_ip
                    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
                    pinned_url = parsed._replace(netloc=pinned_netloc).geturl()
                    try:
                        resp = await client.get(
                            pinned_url,
                            headers=pinned_headers,
                            extensions=extensions,
                        )
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        last_error = exc
            if resp is None:
                assert last_error is not None
                raise last_error
        assert resp is not None
        location = (
            resp.headers.get("location") if resp.status_code in {301, 302, 303, 307, 308} else None
        )
        return resp.status_code, resp.text, location

    async def _fetch_text(self, url: str) -> tuple[int, str]:
        current_url = url
        for _ in range(10):
            if not await self._is_url_safe(current_url):
                raise httpx.HTTPError(f"Blocked unsafe URL: {current_url}")
            status_code, text, location = await self._fetch_once(current_url)
            if location:
                current_url = urljoin(current_url, location)
                continue
            return status_code, text
        return status_code, text

    async def _get_robot_parser(self, url: str) -> RobotFileParser:
        if not await self._is_url_safe(url):
            rp = RobotFileParser()
            rp.parse(["User-agent: *", "Disallow: /"])
            return rp
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        cached = self._robots_cache.get(origin)
        if cached is not None:
            return cached

        rp = RobotFileParser()
        robots_url = f"{origin}/robots.txt"
        rp.set_url(robots_url)
        try:
            status_code, body = await self._fetch_text(robots_url)
            if status_code == 200:
                rp.parse(body.splitlines())
            elif status_code in {401, 403}:
                rp.parse(["User-agent: *", "Disallow: /"])
            else:
                rp.parse(["User-agent: *", "Allow: /"])
        except httpx.HTTPError:
            rp.parse(["User-agent: *", "Allow: /"])
        self._robots_cache[origin] = rp
        return rp

    async def _respect_rate_limit(self, host: str, rp: RobotFileParser) -> None:
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            crawl_delay = rp.crawl_delay(self._user_agent)
            delay = float(crawl_delay) if crawl_delay is not None else self._default_delay_seconds
            last_ts = self._last_host_fetch.get(host)
            if last_ts is not None and delay > 0:
                elapsed = time.monotonic() - last_ts
                if elapsed < delay:
                    await asyncio.sleep(delay - elapsed)
            self._last_host_fetch[host] = time.monotonic()

    async def _fetch_page_respecting_robots(
        self,
        target_url: str,
        *,
        connector: str,
    ) -> tuple[int, str, str] | None:
        current_url = target_url
        for _ in range(10):
            if not await self._is_url_safe(current_url):
                return None
            rp = await self._get_robot_parser(current_url)
            if not rp.can_fetch(self._user_agent, current_url):
                return None
            host = urlparse(current_url).netloc.lower()
            await self._respect_rate_limit(host, rp)
            status_code, html_text, next_location = await self._fetch_once(current_url)
            if next_location:
                next_url = urljoin(current_url, next_location)
                if not await self._is_url_safe(next_url):
                    return None
                current_url = next_url
                continue
            return status_code, html_text, current_url
        return None

    async def _resolve_job_detail(
        self,
        spec: JobSpec,
        *,
        connector: str,
    ) -> JobSpec:
        detail_url = str(spec.canonical_url)
        try:
            fetched = await self._fetch_page_respecting_robots(detail_url, connector=connector)
        except httpx.HTTPError:
            return spec
        if fetched is None:
            return spec
        status_code, html_text, final_url = fetched
        if status_code >= 400:
            return spec

        detail_desc, ext_ats_url, mailto_email = parse_detail_page(html_text, base_url=final_url)
        updates: dict[str, Any] = {}
        if detail_desc and len(detail_desc) > len(spec.raw_description_sanitized):
            updates["raw_description_sanitized"] = detail_desc
        if ext_ats_url:
            updates["canonical_url"] = _ANY_URL_ADAPTER.validate_python(ext_ats_url)
            updates["employer_entity"] = extract_employer_entity(spec.company_name, ext_ats_url)
        elif mailto_email:
            updates["recipient_email"] = mailto_email
        return spec.model_copy(update=updates) if updates else spec

    async def crawl_board(
        self,
        connector: str,
        *,
        url: str | None = None,
        trace_id: str | None = None,
        resolve_details: bool = True,
        max_detail_fetches: int = 10,
    ) -> list[JobSpec]:
        """Crawl a board URL while honoring `robots.txt` and per-host `Crawl-delay`."""
        target_url = url or self.BOARD_URLS.get(connector)
        if not target_url:
            raise ValueError(f"Unknown board connector: {connector}")

        started = time.perf_counter()
        current_url = target_url
        status_code = 0
        html_text = ""
        try:
            for _ in range(10):
                rp = await self._get_robot_parser(current_url)
                if not rp.can_fetch(self._user_agent, current_url):
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self._health.record_fetch(
                        connector, status="robots_blocked", latency_ms=elapsed_ms
                    )
                    logger.info(
                        "crawler_robots_disallowed",
                        connector=connector,
                        stage="ingestion_tier_a",
                    )
                    return []

                host = urlparse(current_url).netloc.lower()
                await self._respect_rate_limit(host, rp)
                status_code, html_text, next_location = await self._fetch_once(current_url)
                if next_location:
                    current_url = urljoin(current_url, next_location)
                    continue
                break
            else:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self._health.record_fetch(connector, status="http_error", latency_ms=elapsed_ms)
                return []

            if status_code >= 400:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self._health.record_fetch(connector, status="http_error", latency_ms=elapsed_ms)
                return []
        except httpx.HTTPError as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            self._health.record_fetch(connector, status="http_error", latency_ms=elapsed_ms)
            logger.warning(
                "crawler_http_error",
                connector=connector,
                error=type(exc).__name__,
                stage="ingestion_tier_a",
            )
            return []

        jobs = parse_board_html(
            html_text,
            base_url=current_url,
            connector=connector,
            trace_id=trace_id,
        )

        if not jobs and _looks_js_heavy(html_text) and self._render_client is not None:
            render_platform: Any = connector if connector in _RENDER_ATS_PLATFORMS else None
            rendered = await self._render_client.render_page(
                current_url, ats_platform=render_platform
            )
            if rendered.status != "OK":
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                self._health.record_fetch(connector, status="http_error", latency_ms=elapsed_ms)
                return []
            if rendered.html_sanitized:
                rendered_base = str(getattr(rendered, "final_url", None) or current_url)
                jobs = parse_board_html(
                    rendered.html_sanitized,
                    base_url=rendered_base,
                    connector=connector,
                    trace_id=trace_id,
                )

        if resolve_details and jobs and max_detail_fetches > 0:
            resolved_jobs: list[JobSpec] = []
            fetches = 0
            for spec in jobs:
                needs_detail = fetches < max_detail_fetches and (
                    len(spec.raw_description_sanitized) < 200
                    or spec.raw_description_sanitized == spec.role_title
                    or connector in {"trulyremote", "trulyremotework"}
                )
                if needs_detail:
                    fetches += 1
                    resolved_jobs.append(await self._resolve_job_detail(spec, connector=connector))
                else:
                    resolved_jobs.append(spec)
            jobs = resolved_jobs

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._health.record_fetch(
            connector,
            status="ok" if jobs else "empty",
            yielded=len(jobs),
            unique_yielded=len(jobs),
            latency_ms=elapsed_ms,
        )
        return jobs
