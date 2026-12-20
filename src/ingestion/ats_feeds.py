"""Tier A public ATS feed pollers for Greenhouse, Lever, and Ashby."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
from pydantic import TypeAdapter

from src.core.logging import get_logger
from src.core.schemas.domain import JobSpec, JobState
from src.ingestion.health import ConnectorFetchStatus, ConnectorHealthMonitor
from src.intelligence.sanitizer import sanitize_text
from src.queue.employer import canonicalize_url, extract_employer_entity

logger = get_logger(__name__)

_ANY_URL_ADAPTER = TypeAdapter(str)


def _normalize_job_spec(
    *,
    connector: str,
    raw_url: str,
    ats_req_id: str | None,
    company_name: str,
    role_title: str,
    raw_description: str,
    discovered_at: datetime | None = None,
    trace_id: str | None = None,
) -> JobSpec | None:
    if not raw_url or not role_title:
        return None
    canonical = canonicalize_url(raw_url)
    sanitized_desc = sanitize_text(raw_description) or sanitize_text(role_title)
    clean_company = sanitize_text(company_name) or "Unknown"
    clean_title = sanitize_text(role_title) or "Software Engineer"
    employer = extract_employer_entity(clean_company, canonical)
    return JobSpec(
        job_id=uuid4(),
        source_tier="tier_a",
        connector=connector,
        canonical_url=_ANY_URL_ADAPTER.validate_python(canonical),  # type: ignore[arg-type]
        ats_req_id=str(ats_req_id).strip() if ats_req_id else None,
        company_name=clean_company,
        employer_entity=employer,
        role_title=clean_title,
        raw_description_sanitized=sanitized_desc,
        state=JobState.DISCOVERED,
        discovered_at=discovered_at or datetime.now(UTC),
        trace_id=trace_id or f"ingest-{connector}-{uuid4().hex[:12]}",
    )


def parse_greenhouse_payload(
    payload: dict[str, Any] | str,
    *,
    board_token: str,
    company_name: str | None = None,
    trace_id: str | None = None,
) -> list[JobSpec]:
    """Normalize Greenhouse JSON or XML feed payload into `JobSpec` items."""
    company = company_name or board_token
    jobs: list[JobSpec] = []

    if isinstance(payload, str):
        root = ET.fromstring(payload)  # nosec B314 - trusted ATS XML feed
        for job_el in root.findall(".//job"):
            req_id = (job_el.findtext("id") or "").strip() or None
            title = (job_el.findtext("title") or "").strip()
            url = (job_el.findtext("absolute_url") or "").strip()
            content = (job_el.findtext("content") or "").strip()
            spec = _normalize_job_spec(
                connector="greenhouse",
                raw_url=url,
                ats_req_id=req_id,
                company_name=company,
                role_title=title,
                raw_description=content,
                trace_id=trace_id,
            )
            if spec is not None:
                jobs.append(spec)
        return jobs

    raw_jobs = payload.get("jobs", [])
    if not isinstance(raw_jobs, list):
        return []
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        req_id = str(item["id"]) if item.get("id") is not None else None
        title = str(item.get("title") or "").strip()
        url = str(item.get("absolute_url") or "").strip()
        content = str(item.get("content") or "").strip()
        spec = _normalize_job_spec(
            connector="greenhouse",
            raw_url=url,
            ats_req_id=req_id,
            company_name=str(item.get("company_name") or company),
            role_title=title,
            raw_description=content,
            trace_id=trace_id,
        )
        if spec is not None:
            jobs.append(spec)
    return jobs


def parse_lever_payload(
    payload: list[dict[str, Any]],
    *,
    site: str,
    company_name: str | None = None,
    trace_id: str | None = None,
) -> list[JobSpec]:
    """Normalize Lever public postings JSON list into `JobSpec` items."""
    company = company_name or site
    jobs: list[JobSpec] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        req_id = str(item["id"]) if item.get("id") is not None else None
        title = str(item.get("text") or "").strip()
        url = str(item.get("hostedUrl") or item.get("applyUrl") or "").strip()
        desc_parts = [
            str(item.get("descriptionPlain") or item.get("description") or ""),
            str(item.get("additionalPlain") or item.get("additional") or ""),
        ]
        lists_raw = item.get("lists")
        if isinstance(lists_raw, list):
            for section in lists_raw:
                if isinstance(section, dict):
                    desc_parts.append(str(section.get("text") or ""))
                    desc_parts.append(str(section.get("content") or ""))
        spec = _normalize_job_spec(
            connector="lever",
            raw_url=url,
            ats_req_id=req_id,
            company_name=company,
            role_title=title,
            raw_description="\n".join(p for p in desc_parts if p),
            trace_id=trace_id,
        )
        if spec is not None:
            jobs.append(spec)
    return jobs


def parse_ashby_payload(
    payload: dict[str, Any],
    *,
    job_board_name: str,
    company_name: str | None = None,
    trace_id: str | None = None,
) -> list[JobSpec]:
    """Normalize Ashby public job-board JSON payload into `JobSpec` items."""
    company = company_name or job_board_name
    raw_jobs = payload.get("jobs", [])
    if not isinstance(raw_jobs, list):
        return []
    jobs: list[JobSpec] = []
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        req_id = str(item["id"]) if item.get("id") is not None else None
        title = str(item.get("title") or "").strip()
        url = str(item.get("jobUrl") or item.get("applyUrl") or "").strip()
        content = str(
            item.get("descriptionPlain")
            or item.get("descriptionHtml")
            or item.get("description")
            or ""
        ).strip()
        spec = _normalize_job_spec(
            connector="ashby",
            raw_url=url,
            ats_req_id=req_id,
            company_name=company,
            role_title=title,
            raw_description=content,
            trace_id=trace_id,
        )
        if spec is not None:
            jobs.append(spec)
    return jobs


class AtsFeedPoller:
    """Async Tier A public ATS feed poller for Greenhouse, Lever, and Ashby."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        health_monitor: ConnectorHealthMonitor | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._external_client = client
        self._health = health_monitor or ConnectorHealthMonitor()
        self._timeout = timeout_seconds

    @property
    def health_monitor(self) -> ConnectorHealthMonitor:
        return self._health

    async def _get_response(
        self,
        url: str,
        *,
        connector: str,
    ) -> httpx.Response | None:
        started = time.perf_counter()
        try:
            if self._external_client is not None:
                resp = await self._external_client.get(url, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.get(url)
            resp.raise_for_status()
            return resp
        except (httpx.HTTPError, ValueError) as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            self._health.record_fetch(connector, status="http_error", latency_ms=elapsed_ms)
            logger.warning(
                "ats_feed_http_error",
                connector=connector,
                error=type(exc).__name__,
                stage="ingestion_tier_a",
            )
            return None

    async def fetch_greenhouse(
        self,
        board_token: str,
        *,
        company_name: str | None = None,
        trace_id: str | None = None,
    ) -> list[JobSpec]:
        """Fetch and normalize jobs from Greenhouse's public boards API."""
        url = f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true"
        started = time.perf_counter()
        resp = await self._get_response(url, connector="greenhouse")
        if resp is None:
            return []
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        try:
            content_type = resp.headers.get("content-type", "").lower()
            payload: dict[str, Any] | str = resp.text if "xml" in content_type else resp.json()
            jobs = parse_greenhouse_payload(
                payload,
                board_token=board_token,
                company_name=company_name,
                trace_id=trace_id,
            )
        except Exception as exc:
            self._health.record_fetch("greenhouse", status="parse_error", latency_ms=elapsed_ms)
            logger.warning(
                "ats_feed_parse_error",
                connector="greenhouse",
                error=type(exc).__name__,
                stage="ingestion_tier_a",
            )
            return []

        status: ConnectorFetchStatus = "ok" if jobs else "empty"
        self._health.record_fetch(
            "greenhouse",
            status=status,
            yielded=len(jobs),
            unique_yielded=len(jobs),
            latency_ms=elapsed_ms,
        )
        return jobs

    async def fetch_lever(
        self,
        site: str,
        *,
        company_name: str | None = None,
        trace_id: str | None = None,
    ) -> list[JobSpec]:
        """Fetch and normalize jobs from Lever's public postings API."""
        url = f"https://api.lever.co/v0/postings/{site}?mode=json"
        started = time.perf_counter()
        resp = await self._get_response(url, connector="lever")
        if resp is None:
            return []
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        try:
            data = resp.json()
            if not isinstance(data, list):
                raise ValueError("Lever response must be a JSON list")
            jobs = parse_lever_payload(
                data,
                site=site,
                company_name=company_name,
                trace_id=trace_id,
            )
        except Exception as exc:
            self._health.record_fetch("lever", status="parse_error", latency_ms=elapsed_ms)
            logger.warning(
                "ats_feed_parse_error",
                connector="lever",
                error=type(exc).__name__,
                stage="ingestion_tier_a",
            )
            return []

        status: ConnectorFetchStatus = "ok" if jobs else "empty"
        self._health.record_fetch(
            "lever",
            status=status,
            yielded=len(jobs),
            unique_yielded=len(jobs),
            latency_ms=elapsed_ms,
        )
        return jobs

    async def fetch_ashby(
        self,
        job_board_name: str,
        *,
        company_name: str | None = None,
        trace_id: str | None = None,
    ) -> list[JobSpec]:
        """Fetch and normalize jobs from Ashby's public job-board API."""
        url = f"https://api.ashbyhq.com/posting-api/job-board/{job_board_name}"
        started = time.perf_counter()
        resp = await self._get_response(url, connector="ashby")
        if resp is None:
            return []
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        try:
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("Ashby response must be a JSON object")
            jobs = parse_ashby_payload(
                data,
                job_board_name=job_board_name,
                company_name=company_name,
                trace_id=trace_id,
            )
        except Exception as exc:
            self._health.record_fetch("ashby", status="parse_error", latency_ms=elapsed_ms)
            logger.warning(
                "ats_feed_parse_error",
                connector="ashby",
                error=type(exc).__name__,
                stage="ingestion_tier_a",
            )
            return []

        status: ConnectorFetchStatus = "ok" if jobs else "empty"
        self._health.record_fetch(
            "ashby",
            status=status,
            yielded=len(jobs),
            unique_yielded=len(jobs),
            latency_ms=elapsed_ms,
        )
        return jobs
