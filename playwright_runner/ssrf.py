"""Multi-layer SSRF blocklist for `juab-playwright` (host, DNS, redirect, and browser route)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin, urlparse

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

DENIED_SUFFIXES: tuple[str, ...] = (".internal", ".local", ".localhost")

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
        resolved_ips = await asyncio.wait_for(
            asyncio.to_thread(resolver, hostname),
            timeout=dns_timeout_seconds,
        )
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

        current_url = req_url
        method = str(getattr(route.request, "method", "GET") or "GET")
        raw_headers = dict(getattr(route.request, "headers", {}) or {})
        headers = {k: v for k, v in raw_headers.items() if k.lower() != "host"}
        post_data = getattr(route.request, "post_data_buffer", None)

        response = None
        for _ in range(10):
            response = await route.fetch(
                url=current_url,
                method=method,
                headers=headers,
                post_data=post_data,
                max_redirects=0,
            )
            status = int(response.status)
            if status in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    break
                next_url = urljoin(current_url, location)
                hop_allowed, _hop_reason = await async_validate_target_url(
                    next_url,
                    dns_resolver=dns_resolver,
                    dns_timeout_seconds=dns_timeout_seconds,
                )
                if not hop_allowed:
                    await route.abort("accessdenied")
                    return
                if status == 303 or (status in {301, 302} and method.upper() == "POST"):
                    method = "GET"
                    post_data = None
                current_url = next_url
                continue
            await route.fulfill(response=response)
            return

        await route.abort("failed")

    await context.route("**/*", _route_handler)
