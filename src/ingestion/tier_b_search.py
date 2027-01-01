"""Tier B 24h TTL cached Serper search dorks gated by BudgetGovernor."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

import httpx
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings, get_settings
from src.core.db import SerperCacheRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobSpec, JobState
from src.ingestion.health import ConnectorHealthMonitor
from src.intelligence.sanitizer import sanitize_text
from src.queue.employer import canonicalize_url, extract_employer_entity

logger = get_logger(__name__)

_ANY_URL_ADAPTER = TypeAdapter(str)
_SERPER_SEARCH_URL = "https://google.serper.dev/search"
_DEFAULT_SERPER_COST_USD = 0.001
_CACHE_TTL_HOURS = 24


def normalize_dork_query(query: str) -> str:
    """Normalize whitespace and casing for deterministic Serper cache keys."""
    return re.sub(r"\s+", " ", query.strip()).lower()


def compute_serper_cache_key(query: str, *, locale: str = "en", page: int = 1) -> str:
    """Return SHA-256 cache key for a normalized dork query, locale, and page."""
    normalized = normalize_dork_query(query)
    raw = f"{normalized}|{locale.strip().lower()}|{page}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_serper_results(
    results: list[dict[str, Any]],
    *,
    trace_id: str | None = None,
) -> list[JobSpec]:
    """Normalize Serper `organic` search results into `JobSpec(source_tier='tier_b')`."""
    specs: list[JobSpec] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        link = str(item.get("link") or "").strip()
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("snippet") or "").strip()
        if not link or not title:
            continue

        canonical = canonicalize_url(link)
        clean_title = sanitize_text(title)
        clean_desc = sanitize_text(snippet) or clean_title
        company = "Unknown"
        for sep in (" - ", " | ", " at ", " @ "):
            if sep in clean_title:
                parts = clean_title.split(sep, 1)
                if sep in {" at ", " @ "}:
                    clean_title = parts[0].strip() or clean_title
                    company = parts[1].strip() or "Unknown"
                else:
                    clean_title = parts[0].strip() or clean_title
                    company = parts[1].strip() or "Unknown"
                break

        employer = extract_employer_entity(company, canonical)
        specs.append(
            JobSpec(
                job_id=uuid4(),
                source_tier="tier_b",
                connector="serper_dork",
                canonical_url=_ANY_URL_ADAPTER.validate_python(canonical),  # type: ignore[arg-type]
                ats_req_id=None,
                company_name=company,
                employer_entity=employer,
                role_title=clean_title,
                raw_description_sanitized=clean_desc,
                state=JobState.DISCOVERED,
                discovered_at=datetime.now(UTC),
                trace_id=trace_id or f"ingest-serper-{uuid4().hex[:12]}",
            )
        )
    return specs


class TierBSearchClient:
    """24h PostgreSQL-cached Serper client enforcing `daily_tier_b_throttled` on misses."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        budget_governor: BudgetGovernor | None = None,
        client: httpx.AsyncClient | None = None,
        health_monitor: ConnectorHealthMonitor | None = None,
        cost_per_query_usd: float = _DEFAULT_SERPER_COST_USD,
    ) -> None:
        self._settings = settings or get_settings()
        self._budget = budget_governor or BudgetGovernor(self._settings)
        self._external_client = client
        self._health = health_monitor or ConnectorHealthMonitor()
        self._cost_per_query_usd = max(0.0, cost_per_query_usd)

    async def search_raw(
        self,
        session: AsyncSession,
        query: str,
        *,
        locale: str = "en",
        page: int = 1,
        now: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Execute a 24h-cached, BudgetGovernor-gated Serper query returning raw organic items."""
        reference = now or datetime.now(UTC)
        cache_key = compute_serper_cache_key(query, locale=locale, page=page)

        cached_row = (
            await session.execute(
                select(SerperCacheRow).where(
                    SerperCacheRow.cache_key == cache_key,
                    SerperCacheRow.expires_at > reference,
                )
            )
        ).scalar_one_or_none()
        if cached_row is not None:
            organic = json.loads(cached_row.results_json)
            return ([item for item in organic if isinstance(item, dict)], True)

        try:
            spend_id = await self._budget.reserve_cloud_call(
                session,
                estimated_cost_usd=self._cost_per_query_usd,
                stage="tier_b_search",
                model_or_provider="serper",
                job_id=None,
                now=reference,
                service="serper",
                check_tier_b_throttle=True,
            )
        except BudgetExceededError as exc:
            logger.info(
                "tier_b_search_throttled",
                connector="serper_dork",
                scope=exc.scope,
                spent_usd=round(exc.spent_usd, 4),
                stage="tier_b_search",
            )
            self._last_search_status: str = "throttled"
            return ([], False)

        headers = {
            "X-API-KEY": self._settings.SERPER_API_KEY,
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {"q": query, "hl": locale, "page": page}
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    _SERPER_SEARCH_URL, json=payload, headers=headers, timeout=15.0
                )
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(_SERPER_SEARCH_URL, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="released",
                stage="tier_b_search",
                model_or_provider="serper",
                job_id=None,
                route="serper",
                service="serper",
            )
            logger.warning(
                "serper_api_error",
                connector="serper_dork",
                error=type(exc).__name__,
                stage="tier_b_search",
            )
            self._last_search_status = "http_error"
            return ([], False)

        organic_results = body.get("organic", []) if isinstance(body, dict) else []
        if not isinstance(organic_results, list):
            organic_results = []
        clean_results = [item for item in organic_results if isinstance(item, dict)]

        await self._budget.settle_reservation(
            session,
            spend_id=spend_id,
            status="settled",
            stage="tier_b_search",
            model_or_provider="serper",
            actual_cost_usd=self._cost_per_query_usd,
            job_id=None,
            route="serper",
            service="serper",
        )
        expires_at = reference + timedelta(hours=_CACHE_TTL_HOURS)
        stmt = (
            pg_insert(SerperCacheRow)
            .values(
                cache_key=cache_key,
                normalized_query=normalize_dork_query(query),
                locale=locale.strip().lower(),
                page=page,
                results_json=json.dumps(clean_results),
                created_at=reference,
                expires_at=expires_at,
            )
            .on_conflict_do_update(
                index_elements=["cache_key"],
                set_={
                    "results_json": json.dumps(clean_results),
                    "created_at": reference,
                    "expires_at": expires_at,
                },
            )
        )
        await session.execute(stmt)
        self._last_search_status = "ok"
        return (clean_results, False)

    async def search_dork(
        self,
        session: AsyncSession,
        query: str,
        *,
        locale: str = "en",
        page: int = 1,
        now: datetime | None = None,
        trace_id: str | None = None,
    ) -> list[JobSpec]:
        """Execute a Tier B dork, serving 24h cache hits even when Tier B is throttled."""
        started = time.perf_counter()
        organic, cache_hit = await self.search_raw(
            session, query, locale=locale, page=page, now=now
        )
        jobs = parse_serper_results(organic, trace_id=trace_id)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self._health.record_fetch(
            "serper_dork",
            status=(
                "cache_hit"
                if cache_hit
                else (
                    getattr(self, "_last_search_status", "ok")  # type: ignore[arg-type]
                    if getattr(self, "_last_search_status", "ok") in {"throttled", "http_error"}
                    else ("ok" if jobs else "empty")
                )
            ),
            yielded=len(jobs),
            unique_yielded=len(jobs),
            latency_ms=elapsed_ms,
        )
        return jobs
