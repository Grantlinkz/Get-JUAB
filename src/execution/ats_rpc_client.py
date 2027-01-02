"""Core async RPC client for `juab-playwright` with `SUBMITTING` -> `SUBMIT_UNKNOWN` safety."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from pydantic import AnyHttpUrl, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.billing.pricing import BillingPlan, PPPTier, compute_daily_playwright_limit
from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings, get_settings
from src.core.crypto import build_keyring, decrypt_ats_session
from src.core.db import BounceSuppressionRow, JobRow, SubscriptionRow, UserAtsSessionRow
from src.core.logging import get_logger
from src.core.rate_limit import (
    check_playwright_burst_limit_pg,
    count_daily_playwright_attempts_pg,
)
from src.core.schemas.domain import JobState, StrictModel
from src.execution.screening_guard import is_sensitive_field, is_sensitive_field_approved
from src.ingestion.polite_crawlers import _validate_crawler_url
from src.intelligence.dedup import DedupCandidate, ThreeLayerDeduplicator
from src.queue.employer import (
    canonicalize_url,
    extract_employer_entity,
    infer_ats_platform,
)
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_AUTH_SESSION_PLATFORMS: frozenset[str] = frozenset(
    {"wellfound", "indeed", "myjobmag", "jobberman"}
)
_MAX_INLINE_SCREENSHOT_BYTES = 5 * 1024 * 1024
_COLD_START_HTTP_STATUSES: frozenset[int] = frozenset({502, 503})
_COLD_START_LATENCY_THRESHOLD_MS = 3000.0


class _PlaywrightRateLimitExceededError(Exception):
    """Internal signal raised inside the reservation advisory lock when daily/burst caps trip."""

    def __init__(self, *, reason: str, stage: str, defer_until: datetime) -> None:
        self.reason = reason
        self.stage = stage
        self.defer_until = defer_until
        super().__init__(reason)


def playwright_daily_cap_for_plan(plan: str, settings: Settings | None = None) -> int:
    """Return the daily Playwright submission cap for a billing plan/tier."""
    cfg = settings or get_settings()
    normalized = plan.strip().lower()
    mapping: dict[str, tuple[BillingPlan, PPPTier]] = {
        "free": ("free", "tier_1"),
        "flexible_t3": ("flexible", "tier_3"),
        "tier3": ("flexible", "tier_3"),
        "flex_t3": ("flexible", "tier_3"),
        "flexible_t1": ("flexible", "tier_1"),
        "flexible_t2": ("flexible", "tier_2"),
        "flexible": ("flexible", "tier_1"),
        "flex_t12": ("flexible", "tier_1"),
        "managed": ("managed", "tier_1"),
    }
    if normalized in mapping:
        billing_plan, ppp_tier = mapping[normalized]
        return compute_daily_playwright_limit(billing_plan, ppp_tier, cfg)
    return cfg.HITL_MAX_DAILY_INTERRUPTS


async def _resolve_tenant_daily_playwright_limit(
    session: AsyncSession,
    user_id: UUID,
    settings: Settings,
) -> int:
    """Resolve daily Playwright cap from active `SubscriptionRow` or safe mode default."""
    sub_limit = (
        await session.execute(
            select(SubscriptionRow.daily_playwright_limit)
            .where(
                SubscriptionRow.user_id == user_id,
                SubscriptionRow.status == "active",
            )
            .order_by(SubscriptionRow.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if sub_limit is not None:
        return int(sub_limit)
    if settings.AUTH_MODE == "single_tenant":
        return settings.HITL_MAX_DAILY_INTERRUPTS
    return compute_daily_playwright_limit("free", "tier_1", settings)


def _next_utc_midnight(now: datetime) -> datetime:
    utc_now = now.astimezone(UTC)
    return utc_now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


async def load_encrypted_ats_session_b64(
    session: AsyncSession,
    *,
    user_id: UUID,
    platform: str,
    keyring: dict[int, bytes],
) -> str | None:
    """Load, decrypt, and base64-encode an active `UserAtsSessionRow` for inline RPC delivery."""
    norm_platform = platform.strip().lower()
    row = (
        await session.execute(
            select(UserAtsSessionRow).where(
                UserAtsSessionRow.user_id == user_id,
                UserAtsSessionRow.platform == norm_platform,
                UserAtsSessionRow.status == "active",
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if row.expires_at is not None and row.expires_at <= datetime.now(UTC):
        row.status = "expired"
        return None
    state_dict = decrypt_ats_session(
        row.ciphertext,
        row.nonce,
        row.key_version,
        user_id=user_id,
        platform=norm_platform,
        keyring=keyring,
    )
    raw = json.dumps(state_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


async def mark_ats_session_expired(
    session: AsyncSession,
    *,
    user_id: UUID,
    platform: str,
) -> bool:
    """Mark a tenant's encrypted ATS session row as `expired` after login-wall detection."""
    norm_platform = platform.strip().lower()
    row = (
        await session.execute(
            select(UserAtsSessionRow).where(
                UserAtsSessionRow.user_id == user_id,
                UserAtsSessionRow.platform == norm_platform,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    row.status = "expired"
    row.updated_at = datetime.now(UTC)
    return True


AtsPlatform = Literal[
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
_BREAKER_TRIGGER_STATUSES: frozenset[str] = frozenset({"CAPTCHA_PAUSED", "BOT_BLOCKED"})


class AtsPlatformCircuitBreaker:
    """Per-platform circuit breaker pausing execution after consecutive blocks/expiries."""

    def __init__(self, *, threshold: int = 3, cooldown_seconds: float = 300.0) -> None:
        self._threshold = max(1, threshold)
        self._cooldown_seconds = max(0.0, cooldown_seconds)
        self._consecutive_blocks: dict[str, int] = {}
        self._tripped_at: dict[str, float] = {}
        self._probe_in_progress: set[str] = set()

    def is_tripped(self, platform: AtsPlatform) -> bool:
        """Return True if execution for `platform` is currently paused."""
        if platform in self._probe_in_progress:
            return True
        tripped_ts = self._tripped_at.get(platform)
        if tripped_ts is None:
            return False
        if (
            self._cooldown_seconds > 0.0
            and (time.monotonic() - tripped_ts) >= self._cooldown_seconds
        ):
            # Allow only the first caller after cooldown to dispatch a single recovery probe.
            self._tripped_at.pop(platform, None)
            self._consecutive_blocks[platform] = max(0, self._threshold - 1)
            self._probe_in_progress.add(platform)
            return False
        return True

    def is_probe_in_progress(self, platform: AtsPlatform) -> bool:
        """Return True if a post-cooldown recovery probe is currently in flight."""
        return platform in self._probe_in_progress

    def release_probe(self, platform: AtsPlatform) -> None:
        """Clear in-flight probe state if a probe is cancelled or fails before outcome recording."""
        self._probe_in_progress.discard(platform)

    def consecutive_blocks(self, platform: AtsPlatform) -> int:
        """Return current consecutive block count for `platform`."""
        return self._consecutive_blocks.get(platform, 0)

    def reset(self, platform: AtsPlatform) -> None:
        """Manually reset the circuit breaker for `platform` after session refresh."""
        self._consecutive_blocks.pop(platform, None)
        self._tripped_at.pop(platform, None)
        self._probe_in_progress.discard(platform)

    def record_outcome(self, platform: AtsPlatform, rpc_status: str) -> bool:
        """Record an RPC outcome; return True if this outcome newly tripped the breaker."""
        self._probe_in_progress.discard(platform)
        if rpc_status in _BREAKER_TRIGGER_STATUSES:
            count = self._consecutive_blocks.get(platform, 0) + 1
            self._consecutive_blocks[platform] = count
            if count >= self._threshold and platform not in self._tripped_at:
                self._tripped_at[platform] = time.monotonic()
                logger.warning(
                    "ats_circuit_breaker_tripped",
                    ats_platform=platform,
                    consecutive_blocks=count,
                    threshold=self._threshold,
                    stage="ats_circuit_breaker",
                )
                return True
            return False
        if rpc_status in {"SUBMITTED", "READY_TO_SUBMIT", "PAUSED_QUESTION"}:
            self._consecutive_blocks[platform] = 0
            self._tripped_at.pop(platform, None)
        return False


class PlaywrightRenderRpcResponse(StrictModel):
    """Validated response from `juab-playwright` `POST /rpc/render`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["OK", "EXPIRED_OR_404", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: AnyHttpUrl | None = None
    http_status: int | None = None
    html_sanitized: str | None = None


class ExtractedFormField(StrictModel):
    """Single visible form field returned by `POST /rpc/extract-form`."""

    model_config = ConfigDict(extra="forbid")

    field_key: str
    label: str = ""
    name: str = ""
    id: str = ""
    type: str = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list)
    is_file_upload: bool = False


class ExtractFormRpcResponse(StrictModel):
    """Validated response from `juab-playwright` `POST /rpc/extract-form`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["OK", "CAPTCHA_PAUSED", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: AnyHttpUrl | None = None
    fields: list[ExtractedFormField] = Field(default_factory=list)


class PlaywrightSubmitRpcResponse(StrictModel):
    """Validated response from `juab-playwright` `POST /rpc/submit`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "SUBMITTED",
        "SUBMIT_UNKNOWN",
        "READY_TO_SUBMIT",
        "PAUSED_QUESTION",
        "CAPTCHA_PAUSED",
        "BOT_BLOCKED",
        "NO_CHANNEL",
        "FAILED",
    ]
    missing_question: str | None = None
    handoff_url: str | None = None
    confirmation_screenshot_path: str | None = None
    confirmation_screenshot_b64: str | None = None
    confirmation_id: str | None = None
    redirect_url: str | None = None


class AtsSubmissionOutcome(StrictModel):
    """Outcome of `AtsRpcClient.submit_application` after PostgreSQL state reconciliation."""

    job_id: UUID
    rpc_status: str
    job_state: JobState
    handoff_url: str | None = None
    missing_question: str | None = None
    confirmation_id: str | None = None
    confirmation_screenshot_path: str | None = None
    redirect_url: str | None = None
    ledger_written: bool = False


class AtsRpcClient:
    """Async `httpx.AsyncClient` wrapper for `juab-playwright` `/rpc/render` and `/rpc/submit`."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        base_url: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float | None = None,
        rpc_secret: str | None = None,
        circuit_breaker: AtsPlatformCircuitBreaker | None = None,
        url_validator: Callable[[str], bool] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._base_url = (base_url or self._settings.PLAYWRIGHT_RPC_URL).rstrip("/")
        self._external_client = client
        self._timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(self._settings.PLAYWRIGHT_RPC_TIMEOUT_SECONDS)
        )
        self._rpc_secret = (
            rpc_secret if rpc_secret is not None else self._settings.PLAYWRIGHT_RPC_SECRET
        )
        self._circuit_breaker = circuit_breaker
        self._url_validator = url_validator or _validate_crawler_url

    async def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        job_id: UUID | None = None,
        trace_id: str | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        body_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if trace_id:
            headers["X-Juab-Trace-Id"] = trace_id
        if job_id is not None:
            headers["X-Juab-Job-Id"] = str(job_id)
        if self._rpc_secret:
            ts = str(int(time.time()))
            signed_msg = f"{ts}.{path}.".encode() + body_bytes
            sig = hmac.new(
                self._rpc_secret.encode("utf-8"),
                signed_msg,
                hashlib.sha256,
            ).hexdigest()
            headers["X-Juab-Timestamp"] = ts
            headers["X-Juab-Signature"] = sig
        if self._external_client is not None:
            return await self._external_client.post(
                url, content=body_bytes, headers=headers, timeout=self._timeout
            )
        async with httpx.AsyncClient(timeout=self._timeout) as local:
            return await local.post(url, content=body_bytes, headers=headers)

    async def _post_readonly_with_retry(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        job_id: UUID | None = None,
        trace_id: str | None = None,
        retry_backoff_seconds: float = 0.5,
    ) -> tuple[httpx.Response, bool, float]:
        """POST to a read-only RPC endpoint with 1 cold-start retry on HTTP 502/503."""
        started = time.monotonic()
        retried = False
        resp = await self._post_json(path, payload, job_id=job_id, trace_id=trace_id)
        if resp.status_code in _COLD_START_HTTP_STATUSES:
            retried = True
            logger.info(
                "playwright_rpc_cold_start_retry",
                path=path,
                http_status=resp.status_code,
                trace_id=trace_id,
                job_id=str(job_id) if job_id is not None else None,
                stage="playwright_rpc_readonly",
            )
            await asyncio.sleep(retry_backoff_seconds)
            resp = await self._post_json(path, payload, job_id=job_id, trace_id=trace_id)
        latency_ms = (time.monotonic() - started) * 1000.0
        cold_start_suspected = retried or latency_ms >= _COLD_START_LATENCY_THRESHOLD_MS
        logger.info(
            "playwright_rpc_readonly_completed",
            path=path,
            http_status=resp.status_code,
            latency_ms=round(latency_ms, 1),
            cold_start_suspected=cold_start_suspected,
            trace_id=trace_id,
            job_id=str(job_id) if job_id is not None else None,
            stage="playwright_rpc_readonly",
        )
        return resp, cold_start_suspected, latency_ms

    @staticmethod
    def _encode_pdf_inline(pdf_path: str) -> tuple[str, str]:
        root = Path(os.environ.get("JUAB_ARTIFACTS_DIR", "/app/artifacts")).resolve()
        raw_path = Path(pdf_path)
        target = (raw_path if raw_path.is_absolute() else (root / raw_path)).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError("pdf_path escapes configured artifacts root") from exc
        raw = target.read_bytes()
        return base64.b64encode(raw).decode("ascii"), hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _persist_inline_screenshot(job_id: UUID, screenshot_b64: str) -> str | None:
        try:
            raw = base64.b64decode(screenshot_b64, validate=True)
        except (binascii.Error, ValueError):
            return None
        if not raw or len(raw) > _MAX_INLINE_SCREENSHOT_BYTES:
            return None
        root = Path(os.environ.get("JUAB_ARTIFACTS_DIR", "/app/artifacts")).resolve()
        target = (root / "confirmations" / f"{job_id}.png").resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return str(target)

    async def render_page(
        self,
        url: str,
        *,
        timeout_ms: int = 15000,
        wait_until: str = "networkidle",
        ats_platform: AtsPlatform | None = None,
        storage_state_b64: str | None = None,
        trace_id: str | None = None,
    ) -> PlaywrightRenderRpcResponse:
        """Call `POST /rpc/render` on `juab-playwright`."""
        payload: dict[str, Any] = {
            "url": url,
            "timeout_ms": timeout_ms,
            "wait_until": wait_until,
        }
        if ats_platform is not None:
            payload["ats_platform"] = ats_platform
        if storage_state_b64 is not None:
            payload["storage_state_b64"] = storage_state_b64
        try:
            resp, _cold_start, _latency = await self._post_readonly_with_retry(
                "/rpc/render",
                payload,
                trace_id=trace_id,
            )
            resp.raise_for_status()
            return PlaywrightRenderRpcResponse.model_validate(resp.json())
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "playwright_render_rpc_error",
                error=type(exc).__name__,
                stage="playwright_render_rpc",
            )
            return PlaywrightRenderRpcResponse(status="FAILED")

    async def extract_form(
        self,
        target_url: str,
        *,
        timeout_ms: int = 15000,
        trace_id: str | None = None,
    ) -> ExtractFormRpcResponse:
        """Call `POST /rpc/extract-form` on `juab-playwright`."""
        try:
            resp, _cold_start, _latency = await self._post_readonly_with_retry(
                "/rpc/extract-form",
                {"target_url": target_url, "timeout_ms": timeout_ms},
                trace_id=trace_id,
            )
            resp.raise_for_status()
            return ExtractFormRpcResponse.model_validate(resp.json())
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "playwright_extract_form_rpc_error",
                error=type(exc).__name__,
                stage="playwright_extract_form_rpc",
            )
            return ExtractFormRpcResponse(status="FAILED")

    async def _mark_submit_unknown(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        job_id: UUID,
        reason: str,
        attempt_lease_owner: str,
    ) -> AtsSubmissionOutcome:
        async with session_factory() as session, session.begin():
            job = (
                await session.execute(
                    select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            if job is None:
                raise ValueError(f"Job {job_id} not found")
            if job.state != JobState.SUBMITTING.value or job.lease_owner != attempt_lease_owner:
                current_state = JobState(job.state)
                logger.warning(
                    "ats_rpc_interrupt_attempt_ownership_lost",
                    job_id=str(job_id),
                    current_state=current_state.value,
                    reason=reason,
                    stage="ats_rpc_submit",
                )
                return AtsSubmissionOutcome(
                    job_id=job_id,
                    rpc_status="INTERRUPTED",
                    job_state=current_state,
                )
            await transition_job_state(
                session,
                job_id,
                JobState.SUBMIT_UNKNOWN,
                stage="ats_rpc_interrupted",
                clear_lease=True,
                channel="playwright_ats",
            )
        logger.warning(
            "ats_rpc_routed_to_submit_unknown",
            job_id=str(job_id),
            reason=reason,
            stage="ats_rpc_submit",
        )
        return AtsSubmissionOutcome(
            job_id=job_id,
            rpc_status="INTERRUPTED",
            job_state=JobState.SUBMIT_UNKNOWN,
        )

    async def submit_application(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        job_id: UUID,
        ats_platform: AtsPlatform,
        target_url: str,
        pdf_path: str,
        screening_answers: dict[str, str],
        auto_submit: bool = False,
        approved_sensitive_fields: Collection[str] | None = None,
        storage_state_b64: str | None = None,
        lease_owner: str = "juab-core-ats-rpc",
        max_retries: int = 3,
    ) -> AtsSubmissionOutcome:
        """Persist `SUBMITTING`, call `POST /rpc/submit`, and reconcile PostgreSQL state."""
        approved_list = sorted(
            {f.strip() for f in (approved_sensitive_fields or ()) if f and f.strip()}
        )
        effective_answers = dict(screening_answers)
        attempt_lease_owner = f"{lease_owner}:{uuid4().hex[:12]}"

        if self._circuit_breaker is not None and self._circuit_breaker.is_tripped(ats_platform):
            logger.warning(
                "ats_circuit_breaker_skipped_dispatch",
                job_id=str(job_id),
                ats_platform=ats_platform,
                stage="ats_circuit_breaker",
            )
            defer_until = datetime.now(UTC) + timedelta(minutes=5)
            async with session_factory() as session, session.begin():
                job = (
                    await session.execute(
                        select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if job is None:
                    raise ValueError(f"Job {job_id} not found")
                if job.state == JobState.RETRY.value:
                    job.next_retry_at = defer_until
                    job.lease_owner = None
                    job.lease_expires_at = None
                    job.updated_at = datetime.now(UTC)
                    final_state = JobState.RETRY
                else:
                    updated = await transition_job_state(
                        session,
                        job_id,
                        JobState.RETRY,
                        stage="ats_circuit_breaker_paused",
                        next_retry_at=defer_until,
                        clear_lease=True,
                    )
                    final_state = JobState(updated.state)
                return AtsSubmissionOutcome(
                    job_id=job_id,
                    rpc_status="BOT_BLOCKED",
                    job_state=final_state,
                )

        # 0. In serverless mode, encode & validate PDF inside the probe-cleanup try block
        #    and BEFORE transitioning to SUBMITTING.
        is_serverless = self._settings.PLAYWRIGHT_RPC_MODE == "serverless"
        pdf_b64: str | None = None
        pdf_sha256: str | None = None
        effective_storage_state_b64: str | None = storage_state_b64

        # 1. Commit SUBMITTING + lease BEFORE external RPC dispatch (crash-recoverability invariant).
        governor = BudgetGovernor(self._settings)
        reserved_spend_id: UUID | None = None
        outcome_recorded = False
        submitting_committed = False
        try:
            if is_serverless:
                pdf_b64, pdf_sha256 = self._encode_pdf_inline(pdf_path)
            try:
                async with session_factory() as session, session.begin():
                    job = (
                        await session.execute(
                            select(JobRow)
                            .where(JobRow.job_id == job_id)
                            .with_for_update(key_share=True)
                        )
                    ).scalar_one_or_none()
                    if job is None:
                        raise ValueError(f"Job {job_id} not found")
                    if job.state == JobState.SUBMITTING.value:
                        raise ValueError(
                            f"Job {job_id} already has an active or unreconciled SUBMITTING attempt"
                        )
                    if getattr(job, "approved_at", None) is None:
                        raise ValueError(f"Job {job_id} has no committed operator approval")
                    if getattr(job, "channel", None) != "playwright_ats":
                        raise ValueError(
                            f"Job {job_id} channel {getattr(job, 'channel', None)!r} is not authorized for playwright_ats"
                        )
                    if job.state not in {
                        JobState.VERIFIED.value,
                        JobState.RETRY.value,
                        JobState.CAPTCHA_PAUSED.value,
                    }:
                        raise ValueError(
                            f"Job {job_id} state {job.state!r} is not authorized for ATS submission"
                        )
                    if str(target_url) != str(job.canonical_url):
                        raise ValueError(
                            f"Job {job_id} target_url does not match committed canonical_url"
                        )
                    committed_pdf = getattr(job, "pdf_path", None)
                    if not isinstance(committed_pdf, str) or not committed_pdf.strip():
                        raise ValueError(f"Job {job_id} has no committed pdf_path")
                    if pdf_path != committed_pdf:
                        raise ValueError(f"Job {job_id} pdf_path does not match committed pdf_path")
                    if not bool(getattr(job, "approve_sensitive_fields", False)):
                        approved_list = []
                    override = getattr(job, "screening_answers_override", None)
                    if isinstance(override, Mapping):
                        # Per-job override takes precedence over base facts answers.
                        for key, val in override.items():
                            effective_answers[str(key)] = str(val)
                    if auto_submit:
                        unapproved = [
                            key
                            for key in effective_answers
                            if is_sensitive_field(key)
                            and not is_sensitive_field_approved(key, approved_list)
                        ]
                        if unapproved:
                            raise ValueError(
                                "Unapproved sensitive screening answers cannot be auto-submitted: "
                                + ", ".join(sorted(unapproved))
                            )
                    now = datetime.now(UTC)
                    job_user_id: UUID | None = getattr(job, "user_id", None)
                    if is_serverless:
                        daily_cap: int | None = None
                        if job_user_id is not None:
                            daily_cap = await _resolve_tenant_daily_playwright_limit(
                                session, job_user_id, self._settings
                            )

                        async def _check_playwright_caps(lock_session: AsyncSession) -> None:
                            if job_user_id is None or daily_cap is None:
                                return
                            daily_used = await count_daily_playwright_attempts_pg(
                                lock_session, user_id=job_user_id, now=now
                            )
                            if daily_cap <= 0 or daily_used >= daily_cap:
                                defer_until = _next_utc_midnight(now)
                                logger.warning(
                                    "playwright_rate_limited",
                                    job_id=str(job_id),
                                    reason="daily_cap_exceeded",
                                    daily_used=daily_used,
                                    daily_cap=daily_cap,
                                    retry_after=defer_until.isoformat(),
                                    stage="ats_rpc_submit",
                                )
                                raise _PlaywrightRateLimitExceededError(
                                    reason="daily_cap_exceeded",
                                    stage="playwright_daily_cap_deferred",
                                    defer_until=defer_until,
                                )

                            burst_ok, burst_retry_after = await check_playwright_burst_limit_pg(
                                lock_session,
                                user_id=job_user_id,
                                max_submits=self._settings.PLAYWRIGHT_BURST_MAX_SUBMITS,
                                window_seconds=self._settings.PLAYWRIGHT_BURST_WINDOW_SECONDS,
                                now=now,
                            )
                            if not burst_ok:
                                defer_until = burst_retry_after or (
                                    now
                                    + timedelta(
                                        seconds=self._settings.PLAYWRIGHT_BURST_WINDOW_SECONDS
                                    )
                                )
                                logger.warning(
                                    "playwright_rate_limited",
                                    job_id=str(job_id),
                                    reason="burst_cap_exceeded",
                                    max_submits=self._settings.PLAYWRIGHT_BURST_MAX_SUBMITS,
                                    window_seconds=self._settings.PLAYWRIGHT_BURST_WINDOW_SECONDS,
                                    retry_after=defer_until.isoformat(),
                                    stage="ats_rpc_submit",
                                )
                                raise _PlaywrightRateLimitExceededError(
                                    reason="burst_cap_exceeded",
                                    stage="playwright_burst_cap_deferred",
                                    defer_until=defer_until,
                                )

                        est_cost = 60.0 * self._settings.PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD
                        try:
                            reserved_spend_id = await governor.reserve_playwright_serverless(
                                session,
                                estimated_cost_usd=est_cost,
                                job_id=job_id,
                                user_id=job_user_id,
                                now=now,
                                pre_reserve_check=_check_playwright_caps,
                            )
                        except _PlaywrightRateLimitExceededError as exc:
                            if job.state == JobState.RETRY.value:
                                job.next_retry_at = exc.defer_until
                                job.lease_owner = None
                                job.lease_expires_at = None
                                job.updated_at = now
                                final_state = JobState.RETRY
                            else:
                                updated = await transition_job_state(
                                    session,
                                    job_id,
                                    JobState.RETRY,
                                    stage=exc.stage,
                                    next_retry_at=exc.defer_until,
                                    clear_lease=True,
                                )
                                final_state = JobState(updated.state)
                            return AtsSubmissionOutcome(
                                job_id=job_id,
                                rpc_status="RATE_LIMITED",
                                job_state=final_state,
                            )
                        except BudgetExceededError as exc:
                            logger.warning(
                                "playwright_serverless_budget_throttled",
                                job_id=str(job_id),
                                scope=exc.scope,
                                spent_usd=round(exc.spent_usd, 4),
                                limit_usd=exc.limit_usd,
                                stage="ats_rpc_submit",
                            )
                            defer_until = now + timedelta(hours=1)
                            if job.state == JobState.RETRY.value:
                                job.next_retry_at = defer_until
                                job.lease_owner = None
                                job.lease_expires_at = None
                                job.updated_at = now
                                final_state = JobState.RETRY
                            else:
                                updated = await transition_job_state(
                                    session,
                                    job_id,
                                    JobState.RETRY,
                                    stage="playwright_serverless_budget_throttled",
                                    next_retry_at=defer_until,
                                    clear_lease=True,
                                )
                                final_state = JobState(updated.state)
                            return AtsSubmissionOutcome(
                                job_id=job_id,
                                rpc_status="BUDGET_THROTTLED",
                                job_state=final_state,
                            )
                    if (
                        effective_storage_state_b64 is None
                        and job_user_id is not None
                        and ats_platform in _AUTH_SESSION_PLATFORMS
                        and self._settings.BYOK_MASTER_KEY.strip()
                    ):
                        keyring = build_keyring(
                            self._settings.BYOK_MASTER_KEY,
                            self._settings.BYOK_PREVIOUS_MASTER_KEYS,
                            current_version=self._settings.BYOK_KEY_VERSION,
                        )
                        effective_storage_state_b64 = await load_encrypted_ats_session_b64(
                            session,
                            user_id=job_user_id,
                            platform=ats_platform,
                            keyring=keyring,
                        )
                    if effective_storage_state_b64 is not None and not (
                        self._base_url.lower().startswith("https://")
                        and bool(self._rpc_secret.strip())
                    ):
                        raise ValueError(
                            "Inline storage_state_b64 requires HTTPS PLAYWRIGHT_RPC_URL "
                            "and configured PLAYWRIGHT_RPC_SECRET"
                        )
                    lease_expires = now + timedelta(seconds=max(60, int(self._timeout) + 30))
                    job.lease_owner = attempt_lease_owner
                    job.lease_expires_at = lease_expires
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMITTING,
                        stage="ats_rpc_pre_dispatch",
                        clear_lease=False,
                        channel="playwright_ats",
                    )
                submitting_committed = True
            except BaseException:
                if reserved_spend_id is not None and not submitting_committed:
                    async with session_factory() as rel_session:
                        await governor.settle_reservation(
                            rel_session,
                            spend_id=reserved_spend_id,
                            status="released",
                            stage="playwright_submit",
                            model_or_provider="playwright_serverless",
                            job_id=job_id,
                            route="serverless",
                            service="playwright_serverless",
                        )
                raise

            # 2. Dispatch RPC; NEVER retry /rpc/submit — route any error/timeout to SUBMIT_UNKNOWN.
            submit_payload: dict[str, Any] = {
                "job_id": str(job_id),
                "ats_platform": ats_platform,
                "target_url": target_url,
                "screening_answers": effective_answers,
                "auto_submit": auto_submit,
                "approved_sensitive_fields": approved_list,
            }
            if is_serverless:
                assert pdf_b64 is not None and pdf_sha256 is not None
                submit_payload["pdf_bytes_b64"] = pdf_b64
                submit_payload["pdf_sha256"] = pdf_sha256
                submit_payload["return_screenshot_inline"] = True
            else:
                submit_payload["pdf_path"] = pdf_path
            if effective_storage_state_b64 is not None:
                submit_payload["storage_state_b64"] = effective_storage_state_b64

            rpc_started = time.monotonic()
            trace_id = uuid4().hex
            try:
                resp = await self._post_json(
                    "/rpc/submit",
                    submit_payload,
                    job_id=job_id,
                    trace_id=trace_id,
                )
                resp.raise_for_status()
                rpc_result = PlaywrightSubmitRpcResponse.model_validate(resp.json())
            except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                elapsed_est = (
                    max(0.0, time.monotonic() - rpc_started)
                    * self._settings.PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD
                )
                if is_serverless and reserved_spend_id is not None:
                    async with session_factory() as rec_session:
                        await governor.settle_reservation(
                            rec_session,
                            spend_id=reserved_spend_id,
                            status="needs_reconciliation",
                            stage="playwright_submit",
                            model_or_provider="playwright_serverless",
                            actual_cost_usd=elapsed_est,
                            job_id=job_id,
                            route="serverless",
                            service="playwright_serverless",
                        )
                return await self._mark_submit_unknown(
                    session_factory,
                    job_id=job_id,
                    reason=type(exc).__name__,
                    attempt_lease_owner=attempt_lease_owner,
                )
            except asyncio.CancelledError:
                elapsed_est = (
                    max(0.0, time.monotonic() - rpc_started)
                    * self._settings.PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD
                )
                if is_serverless and reserved_spend_id is not None:
                    async with session_factory() as rec_session:
                        await governor.settle_reservation(
                            rec_session,
                            spend_id=reserved_spend_id,
                            status="needs_reconciliation",
                            stage="playwright_submit",
                            model_or_provider="playwright_serverless",
                            actual_cost_usd=elapsed_est,
                            job_id=job_id,
                            route="serverless",
                            service="playwright_serverless",
                        )
                await self._mark_submit_unknown(
                    session_factory,
                    job_id=job_id,
                    reason="CancelledError",
                    attempt_lease_owner=attempt_lease_owner,
                )
                raise

            rpc_elapsed_s = max(0.0, time.monotonic() - rpc_started)
            screenshot_path_out = rpc_result.confirmation_screenshot_path
            if is_serverless and rpc_result.confirmation_screenshot_b64:
                try:
                    persisted = self._persist_inline_screenshot(
                        job_id, rpc_result.confirmation_screenshot_b64
                    )
                    if persisted is not None:
                        screenshot_path_out = persisted
                except OSError as exc:
                    logger.warning(
                        "inline_screenshot_persist_failed",
                        job_id=str(job_id),
                        error_type=type(exc).__name__,
                        stage="ats_rpc_submit",
                    )
                    screenshot_path_out = None

            # 3. Map RPC status -> JobState in PostgreSQL.
            ledger_written = False
            async with session_factory() as session, session.begin():
                if is_serverless:
                    actual_cost = (
                        rpc_elapsed_s * self._settings.PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD
                    )
                    if reserved_spend_id is not None:
                        await governor.settle_reservation(
                            session,
                            spend_id=reserved_spend_id,
                            status="settled",
                            stage="playwright_submit",
                            model_or_provider="playwright_serverless",
                            actual_cost_usd=actual_cost,
                            job_id=job_id,
                            route="serverless",
                            service="playwright_serverless",
                        )
                    else:
                        await governor.record_spend(
                            session,
                            service="playwright_serverless",
                            stage="playwright_submit",
                            model_or_provider="playwright_serverless",
                            cost_usd=actual_cost,
                            job_id=job_id,
                            route="serverless",
                        )
                job = (
                    await session.execute(
                        select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                    )
                ).scalar_one()

                if job.state != JobState.SUBMITTING.value or job.lease_owner != attempt_lease_owner:
                    current_state = JobState(job.state)
                    logger.warning(
                        "ats_rpc_attempt_ownership_lost",
                        job_id=str(job_id),
                        current_state=current_state.value,
                        rpc_status=rpc_result.status,
                        stage="ats_rpc_submit",
                    )
                    return AtsSubmissionOutcome(
                        job_id=job_id,
                        rpc_status=rpc_result.status,
                        job_state=current_state,
                        handoff_url=rpc_result.handoff_url,
                        missing_question=rpc_result.missing_question,
                        confirmation_id=rpc_result.confirmation_id,
                        confirmation_screenshot_path=screenshot_path_out,
                        ledger_written=False,
                    )

                if rpc_result.status == "SUBMITTED":
                    has_confirmation = bool(
                        rpc_result.confirmation_id and rpc_result.confirmation_id.strip()
                    )
                    if not auto_submit or not has_confirmation:
                        # Safety guard: auto_submit authorizes the attempt; require positive ATS evidence.
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.SUBMIT_UNKNOWN,
                            stage=(
                                "ats_rpc_missing_confirmation"
                                if auto_submit
                                else "ats_rpc_auto_submit_guard"
                            ),
                            clear_lease=True,
                            channel="playwright_ats",
                        )
                        final_state = JobState.SUBMIT_UNKNOWN
                    else:
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.SUBMITTED,
                            stage="ats_rpc_submitted",
                            clear_lease=True,
                            channel="playwright_ats",
                        )
                        ledger_written = True
                        final_state = JobState.SUBMITTED
                elif rpc_result.status == "SUBMIT_UNKNOWN":
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMIT_UNKNOWN,
                        stage="ats_rpc_submit_unknown",
                        clear_lease=True,
                        channel="playwright_ats",
                    )
                    final_state = JobState.SUBMIT_UNKNOWN
                elif rpc_result.status in {"READY_TO_SUBMIT", "CAPTCHA_PAUSED"}:
                    if rpc_result.handoff_url:
                        job.handoff_url = rpc_result.handoff_url
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.CAPTCHA_PAUSED,
                        stage="ats_rpc_handoff",
                        clear_lease=True,
                        channel="playwright_ats",
                    )
                    final_state = JobState.CAPTCHA_PAUSED
                elif rpc_result.status == "PAUSED_QUESTION":
                    job.missing_question = rpc_result.missing_question
                    job.approved_at = None
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.PAUSED_QUESTION,
                        stage="ats_rpc_missing_question",
                        clear_lease=True,
                        channel="playwright_ats",
                    )
                    final_state = JobState.PAUSED_QUESTION
                elif rpc_result.status == "BOT_BLOCKED":
                    updated = await retry_or_fail_job(
                        session,
                        job_id,
                        stage="ats_rpc_bot_blocked",
                        max_retries=max_retries,
                    )
                    final_state = JobState(updated.state)
                elif rpc_result.status == "NO_CHANNEL":
                    raw_redirect = (rpc_result.redirect_url or "").strip()
                    if raw_redirect.lower().startswith("mailto:"):
                        mailto_addr = raw_redirect[7:].split("?", 1)[0].strip().lower()
                        is_valid_email = bool(mailto_addr and _EMAIL_PATTERN.match(mailto_addr))
                        is_suppressed = False
                        if is_valid_email:
                            suppressed_id = (
                                await session.execute(
                                    select(BounceSuppressionRow.suppression_id).where(
                                        BounceSuppressionRow.user_id == job.user_id,
                                        func.lower(BounceSuppressionRow.recipient_email)
                                        == mailto_addr,
                                    )
                                )
                            ).scalar_one_or_none()
                            is_suppressed = suppressed_id is not None
                        if is_valid_email and not is_suppressed:
                            job.recipient_email = mailto_addr
                            job.approved_at = None
                            await transition_job_state(
                                session,
                                job_id,
                                JobState.AWAITING_APPROVAL,
                                stage="ats_rpc_mailto_reroute",
                                clear_lease=True,
                                channel="resend_email",
                            )
                            final_state = JobState.AWAITING_APPROVAL
                        else:
                            job.channel = None
                            await transition_job_state(
                                session,
                                job_id,
                                JobState.NO_CHANNEL,
                                stage="ats_rpc_mailto_suppressed",
                                clear_lease=True,
                                channel=None,
                            )
                            final_state = JobState.NO_CHANNEL
                    elif raw_redirect.lower().startswith(("http://", "https://")):
                        if not self._url_validator(raw_redirect):
                            job.channel = None
                            job.reconcile_notes = f"ssrf_blocked_redirect: {raw_redirect}"
                            await transition_job_state(
                                session,
                                job_id,
                                JobState.NO_CHANNEL,
                                stage="ats_rpc_redirect_ssrf_blocked",
                                clear_lease=True,
                                channel=None,
                            )
                            final_state = JobState.NO_CHANNEL
                        else:
                            resolved_canonical = canonicalize_url(raw_redirect)
                            target_employer_entity = extract_employer_entity(
                                job.company_name, resolved_canonical
                            )
                            dedup_res = await ThreeLayerDeduplicator(
                                settings=self._settings
                            ).evaluate(
                                session,
                                DedupCandidate(
                                    job_id=job.job_id,
                                    canonical_url=resolved_canonical,
                                    ats_req_id=job.ats_req_id,
                                    content_hash=job.content_hash,
                                    employer_entity=target_employer_entity,
                                    normalized_role_title=job.normalized_role_title,
                                    recipient_email=job.recipient_email,
                                ),
                            )
                            if dedup_res.outcome == "applied_duplicate":
                                await transition_job_state(
                                    session,
                                    job_id,
                                    JobState.DUPLICATE_APPLIED,
                                    stage="ats_rpc_redirect_duplicate",
                                    clear_lease=True,
                                )
                                final_state = JobState.DUPLICATE_APPLIED
                            else:
                                matched_platform = infer_ats_platform(resolved_canonical)
                                if matched_platform is not None:
                                    job.canonical_url = resolved_canonical
                                    job.employer_entity = target_employer_entity
                                    job.ats_platform = matched_platform
                                    job.approved_at = None
                                    await transition_job_state(
                                        session,
                                        job_id,
                                        JobState.AWAITING_APPROVAL,
                                        stage="ats_rpc_redirect_reroute",
                                        clear_lease=True,
                                        channel="playwright_ats",
                                    )
                                    final_state = JobState.AWAITING_APPROVAL
                                else:
                                    job.channel = None
                                    job.canonical_url = resolved_canonical
                                    job.employer_entity = target_employer_entity
                                    job.reconcile_notes = f"offsite_redirect: {resolved_canonical}"
                                    await transition_job_state(
                                        session,
                                        job_id,
                                        JobState.NO_CHANNEL,
                                        stage="ats_rpc_offsite_redirect",
                                        clear_lease=True,
                                        channel=None,
                                    )
                                    final_state = JobState.NO_CHANNEL
                    else:
                        job.channel = None
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.NO_CHANNEL,
                            stage="ats_rpc_offsite_redirect",
                            clear_lease=True,
                            channel=None,
                        )
                        final_state = JobState.NO_CHANNEL
                else:
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.FAILED,
                        stage="ats_rpc_failed",
                        clear_lease=True,
                        channel="playwright_ats",
                    )
                    final_state = JobState.FAILED

            if self._circuit_breaker is not None:
                self._circuit_breaker.record_outcome(ats_platform, rpc_result.status)
                outcome_recorded = True
        finally:
            if self._circuit_breaker is not None and not outcome_recorded:
                self._circuit_breaker.release_probe(ats_platform)

        logger.info(
            "ats_rpc_submit_reconciled",
            job_id=str(job_id),
            ats_platform=ats_platform,
            rpc_status=rpc_result.status,
            job_state=final_state.value,
            ledger_written=ledger_written,
            stage="ats_rpc_submit",
        )
        return AtsSubmissionOutcome(
            job_id=job_id,
            rpc_status=rpc_result.status,
            job_state=final_state,
            handoff_url=rpc_result.handoff_url,
            missing_question=rpc_result.missing_question,
            confirmation_id=rpc_result.confirmation_id,
            confirmation_screenshot_path=screenshot_path_out,
            redirect_url=rpc_result.redirect_url,
            ledger_written=ledger_written,
        )
