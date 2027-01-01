"""Multi-layer SSRF blocklist for `juab-playwright` (host, DNS, redirect, and browser route)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse
from weakref import WeakKeyDictionary

DENIED_HOSTS: frozenset[str] = frozenset(
    {
        "juab-core",
        "juab-db",
        "juab-web",
        "juab-playwright",
        "localhost",
        "localhost.localdomain",
    }
)

DENIED_SUFFIXES: tuple[str, ...] = (".internal", ".local", ".localhost", ".flycast")

_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT / Tailscale
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local & cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),  # IPv6 ULA
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
)

DnsResolver = Callable[[str], list[str]]

_DNS_MAX_WORKERS = 8
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=_DNS_MAX_WORKERS, thread_name_prefix="juab-dns")
_DNS_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def _get_dns_semaphore(loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
    sem = _DNS_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_DNS_MAX_WORKERS)
        _DNS_SEMAPHORES[loop] = sem
    return sem


async def _resolve_hostname_bounded(
    resolver: DnsResolver,
    hostname: str,
    timeout_seconds: float,
) -> list[str]:
    """Resolve `hostname` in a dedicated bounded pool, retaining the slot until completion."""
    loop = asyncio.get_running_loop()
    sem = _get_dns_semaphore(loop)
    await asyncio.wait_for(sem.acquire(), timeout=timeout_seconds)
    try:
        fut = loop.run_in_executor(_DNS_EXECUTOR, resolver, hostname)
    except BaseException:
        sem.release()
        raise
    fut.add_done_callback(lambda _f: sem.release())
    return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout_seconds)


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ips.append(str(sockaddr[0]))
    return ips


def is_ip_blocked(raw_ip: str) -> bool:
    """Return True if `raw_ip` (including IPv6-mapped IPv4) falls in any denied CIDR."""
    cleaned = raw_ip.strip().split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return True

    if (
        isinstance(addr, ipaddress.IPv6Address)
        and addr.ipv4_mapped is not None
        and is_ip_blocked(str(addr.ipv4_mapped))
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


def is_hostname_denied(hostname: str) -> bool:
    """Return True if `hostname` matches an internal container or local host."""
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    if host in DENIED_HOSTS:
        return True
    return any(host.endswith(suffix) for suffix in DENIED_SUFFIXES)


def validate_target_url(
    url: str,
    *,
    dns_resolver: DnsResolver | None = None,
) -> tuple[bool, str | None]:
    """Validate scheme, hostname, literal IP, and resolved DNS IPs against SSRF rules."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False, "disallowed_scheme"

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if is_hostname_denied(hostname):
        return False, "denied_host"

    try:
        ipaddress.ip_address(hostname)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False

    if is_literal_ip:
        if is_ip_blocked(hostname):
            return False, "blocked_ip_cidr"
        return True, None

    resolver = dns_resolver or _default_dns_resolver
    try:
        resolved_ips = resolver(hostname)
    except OSError:
        return False, "dns_resolution_failed"

    if not resolved_ips:
        return False, "dns_empty"

    for ip_str in resolved_ips:
        if is_ip_blocked(ip_str):
            return False, "blocked_resolved_ip"

    return True, None


async def async_validate_target_url(
    url: str,
    *,
    dns_resolver: DnsResolver | None = None,
    dns_timeout_seconds: float = 2.0,
) -> tuple[bool, str | None]:
    """Validate URL asynchronously with bounded DNS resolution off the event loop."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False, "disallowed_scheme"

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if is_hostname_denied(hostname):
        return False, "denied_host"

    try:
        ipaddress.ip_address(hostname)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False

    if is_literal_ip:
        if is_ip_blocked(hostname):
            return False, "blocked_ip_cidr"
        return True, None

    resolver = dns_resolver or _default_dns_resolver
    try:
        resolved_ips = await _resolve_hostname_bounded(resolver, hostname, dns_timeout_seconds)
    except TimeoutError:
        return False, "dns_timeout"
    except OSError:
        return False, "dns_resolution_failed"

    if not resolved_ips:
        return False, "dns_empty"

    for ip_str in resolved_ips:
        if is_ip_blocked(ip_str):
            return False, "blocked_resolved_ip"

    return True, None


def _pin_http_url_to_ip(url: str, ip_str: str) -> tuple[str, str]:
    """Replace hostname in an HTTP URL with a validated IP literal and return `(pinned_url, host_header)`."""
    parsed = urlparse(url)
    host_header = parsed.netloc
    ip_host = f"[{ip_str}]" if ":" in ip_str else ip_str
    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port is not None else ip_host
    pinned_url = urlunparse(parsed._replace(netloc=pinned_netloc))
    return pinned_url, host_header


async def attach_ssrf_route_interceptor(
    context: Any,
    *,
    dns_resolver: DnsResolver | None = None,
    dns_timeout_seconds: float = 2.0,
) -> None:
    """Attach Playwright `context.route('**/*', ...)` validating every hop before connection."""

    async def _route_handler(route: Any) -> None:
        req_url = str(route.request.url)
        allowed, _reason = await async_validate_target_url(
            req_url,
            dns_resolver=dns_resolver,
            dns_timeout_seconds=dns_timeout_seconds,
        )
        if not allowed:
            await route.abort("accessdenied")
            return

        if not hasattr(route, "fetch") or not hasattr(route, "fulfill"):
            await route.continue_()
            return

        method = str(getattr(route.request, "method", "GET") or "GET")
        raw_headers = dict(getattr(route.request, "headers", {}) or {})
        headers = {k: v for k, v in raw_headers.items() if k.lower() != "host"}
        post_data = getattr(route.request, "post_data_buffer", None)

        fetch_url = req_url
        parsed = urlparse(req_url.strip())
        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        if parsed.scheme.lower() == "http" and hostname:
            try:
                ipaddress.ip_address(hostname)
                is_literal_ip = True
            except ValueError:
                is_literal_ip = False
            if not is_literal_ip:
                resolver = dns_resolver or _default_dns_resolver
                try:
                    resolved_ips = await _resolve_hostname_bounded(
                        resolver, hostname, dns_timeout_seconds
                    )
                except (TimeoutError, OSError):
                    await route.abort("accessdenied")
                    return
                if not resolved_ips or any(is_ip_blocked(ip) for ip in resolved_ips):
                    await route.abort("accessdenied")
                    return
                fetch_url, host_header = _pin_http_url_to_ip(req_url, resolved_ips[0])
                headers["Host"] = host_header

        response = await route.fetch(
            url=fetch_url,
            method=method,
            headers=headers,
            post_data=post_data,
            max_redirects=0,
        )
        status = int(response.status)
        if status in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if location:
                next_url = urljoin(req_url, location)
                hop_allowed, _hop_reason = await async_validate_target_url(
                    next_url,
                    dns_resolver=dns_resolver,
                    dns_timeout_seconds=dns_timeout_seconds,
                )
                if not hop_allowed:
                    await route.abort("accessdenied")
                    return

        await route.fulfill(response=response)

    await context.route("**/*", _route_handler)
