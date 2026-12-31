"""Core async RPC client for `juab-playwright` with `SUBMITTING` -> `SUBMIT_UNKNOWN` safety."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from pydantic import AnyHttpUrl, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.core.db import BounceSuppressionRow, JobRow
from src.core.logging import get_logger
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

    async def _post_json(self, path: str, payload: dict[str, Any]) -> httpx.Response:
        url = f"{self._base_url}{path}"
        body_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers: dict[str, str] = {"Content-Type": "application/json"}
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

    async def render_page(
        self,
        url: str,
        *,
        timeout_ms: int = 15000,
        wait_until: str = "networkidle",
        ats_platform: AtsPlatform | None = None,
    ) -> PlaywrightRenderRpcResponse:
        """Call `POST /rpc/render` on `juab-playwright`."""
        payload: dict[str, Any] = {
            "url": url,
            "timeout_ms": timeout_ms,
            "wait_until": wait_until,
        }
        if ats_platform is not None:
            payload["ats_platform"] = ats_platform
        try:
            resp = await self._post_json("/rpc/render", payload)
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
    ) -> ExtractFormRpcResponse:
        """Call `POST /rpc/extract-form` on `juab-playwright`."""
        try:
            resp = await self._post_json(
                "/rpc/extract-form",
                {"target_url": target_url, "timeout_ms": timeout_ms},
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

        # 1. Commit SUBMITTING + lease BEFORE external RPC dispatch (crash-recoverability invariant).
        outcome_recorded = False
        try:
            async with session_factory() as session, session.begin():
                job = (
                    await session.execute(
                        select(JobRow).where(JobRow.job_id == job_id).with_for_update()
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

            # 2. Dispatch RPC; route any interruption/timeout/transport error to SUBMIT_UNKNOWN.
            try:
                resp = await self._post_json(
                    "/rpc/submit",
                    {
                        "job_id": str(job_id),
                        "ats_platform": ats_platform,
                        "target_url": target_url,
                        "pdf_path": pdf_path,
                        "screening_answers": effective_answers,
                        "auto_submit": auto_submit,
                        "approved_sensitive_fields": approved_list,
                    },
                )
                resp.raise_for_status()
                rpc_result = PlaywrightSubmitRpcResponse.model_validate(resp.json())
            except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                return await self._mark_submit_unknown(
                    session_factory,
                    job_id=job_id,
                    reason=type(exc).__name__,
                    attempt_lease_owner=attempt_lease_owner,
                )
            except asyncio.CancelledError:
                await self._mark_submit_unknown(
                    session_factory,
                    job_id=job_id,
                    reason="CancelledError",
                    attempt_lease_owner=attempt_lease_owner,
                )
                raise

            # 3. Map RPC status -> JobState in PostgreSQL.
            ledger_written = False
            async with session_factory() as session, session.begin():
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
                        confirmation_screenshot_path=rpc_result.confirmation_screenshot_path,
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
                                        func.lower(BounceSuppressionRow.recipient_email)
                                        == mailto_addr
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
                            dedup_res = await ThreeLayerDeduplicator(
                                settings=self._settings
                            ).evaluate(
                                session,
                                DedupCandidate(
                                    job_id=job.job_id,
                                    canonical_url=resolved_canonical,
                                    ats_req_id=job.ats_req_id,
                                    content_hash=job.content_hash,
                                    employer_entity=extract_employer_entity(
                                        job.company_name, resolved_canonical
                                    ),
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
            confirmation_screenshot_path=rpc_result.confirmation_screenshot_path,
            redirect_url=rpc_result.redirect_url,
            ledger_written=ledger_written,
        )
