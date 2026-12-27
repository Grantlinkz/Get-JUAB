"""Employer entity normalization, URL canonicalization, and role-title normalization."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_ATS_SLUG_HOSTS: dict[str, int] = {
    "boards.greenhouse.io": 0,
    "job-boards.greenhouse.io": 0,
    "jobs.lever.co": 0,
    "jobs.ashbyhq.com": 0,
    "apply.workable.com": 0,
}

_AGGREGATOR_HOSTS: frozenset[str] = frozenset(
    {
        "wellfound.com",
        "indeed.com",
        "trulyremotework.com",
        "trulyremote.co",
        "myjobmag.com",
        "jobberman.com",
    }
)

_CAREERS_SUBDOMAINS: tuple[str, ...] = (
    "www.",
    "careers.",
    "jobs.",
    "talent.",
    "recruiting.",
    "apply.",
    "hire.",
)

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:inc|incorporated|ltd|limited|llc|l\.l\.c|plc|gmbh|corp|corporation|co|sa|bv|pty)\b\.?",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "gh_src",
        "lever-source",
        "ref",
        "source",
        "from",
        "tk",
        "vjs",
        "advn",
    }
)


def canonicalize_url(raw_url: str) -> str:
    """Normalize scheme, lowercase host, strip tracking params and trailing slash."""
    parsed = urlparse(raw_url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query = urlencode(sorted(filtered_query))
    return urlunparse((scheme, netloc, path, parsed.params, query, ""))


def normalize_role_title(role_title: str) -> str:
    """Normalize a job title into a deterministic lowercase slug."""
    cleaned = _NON_ALNUM_RE.sub(" ", role_title.lower()).strip()
    return re.sub(r"\s+", " ", cleaned)


def _normalize_company_name(company_name: str) -> str:
    stripped = _LEGAL_SUFFIX_RE.sub(" ", company_name.lower())
    return _NON_ALNUM_RE.sub("", stripped)


def extract_employer_entity(company_name: str, canonical_url: str) -> str:
    """Extract canonical `employer_entity` from ATS slugs, direct domains, or company name."""
    parsed = urlparse(canonical_url.strip())
    host = parsed.netloc.lower().split(":")[0]
    for prefix in _CAREERS_SUBDOMAINS:
        if host.startswith(prefix) and host not in _ATS_SLUG_HOSTS:
            host = host[len(prefix) :]

    if host in _ATS_SLUG_HOSTS:
        parts = [p for p in parsed.path.split("/") if p]
        idx = _ATS_SLUG_HOSTS[host]
        if len(parts) > idx:
            slug = _NON_ALNUM_RE.sub("", parts[idx].lower())
            if slug:
                return slug

    is_aggregator = host in _AGGREGATOR_HOSTS or any(
        host.endswith(f".{agg}") for agg in _AGGREGATOR_HOSTS
    )

    if host and "." in host and host not in _ATS_SLUG_HOSTS and not is_aggregator:
        parts = host.split(".")
        if len(parts) >= 2:
            # e.g. stripe.com -> stripe.com, careers.acme.co.uk -> acme.co.uk
            if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net"} and len(parts[-1]) == 2:
                return ".".join(parts[-3:])
            return ".".join(parts[-2:])

    fallback = _normalize_company_name(company_name)
    return fallback or "unknown"
