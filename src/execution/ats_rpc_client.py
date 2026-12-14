"""Core async RPC client for `juab-playwright` with `SUBMITTING` -> `SUBMIT_UNKNOWN` safety."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from pydantic import AnyHttpUrl, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.core.db import AppliedLedgerRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState, StrictModel
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)


class PlaywrightRenderRpcResponse(StrictModel):
    """Validated response from `juab-playwright` `POST /rpc/render`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["OK", "EXPIRED_OR_404", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: AnyHttpUrl | None = None
    http_status: int | None = None
    html_sanitized: str | None = None


class PlaywrightSubmitRpcResponse(StrictModel):
    """Validated response from `juab-playwright` `POST /rpc/submit`."""

    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "SUBMITTED",
        "READY_TO_SUBMIT",
        "PAUSED_QUESTION",
        "CAPTCHA_PAUSED",
        "BOT_BLOCKED",
        "FAILED",
    ]
    missing_question: str | None = None
    handoff_url: str | None = None
    confirmation_screenshot_path: str | None = None
    confirmation_id: str | None = None


class AtsSubmissionOutcome(StrictModel):
    """Outcome of `AtsRpcClient.submit_application` after PostgreSQL state reconciliation."""

    job_id: UUID
    rpc_status: str
    job_state: JobState
    handoff_url: str | None = None
    missing_question: str | None = None
    confirmation_id: str | None = None
    confirmation_screenshot_path: str | None = None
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
    ) -> None:
        self._settings = settings or get_settings()
        self._base_url = (base_url or self._settings.PLAYWRIGHT_RPC_URL).rstrip("/")
        self._external_client = client
        self._timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else float(self._settings.PLAYWRIGHT_RPC_TIMEOUT_SECONDS)
        )

    async def _post_json(self, path: str, payload: dict[str, Any]) -> httpx.Response:
        url = f"{self._base_url}{path}"
        if self._external_client is not None:
            return await self._external_client.post(url, json=payload, timeout=self._timeout)
        async with httpx.AsyncClient(timeout=self._timeout) as local:
            return await local.post(url, json=payload)

    async def render_page(
        self,
        url: str,
        *,
        timeout_ms: int = 15000,
        wait_until: str = "networkidle",
    ) -> PlaywrightRenderRpcResponse:
        """Call `POST /rpc/render` on `juab-playwright`."""
        try:
            resp = await self._post_json(
                "/rpc/render",
                {
                    "url": url,
                    "timeout_ms": timeout_ms,
                    "wait_until": wait_until,
                },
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

    async def _mark_submit_unknown(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        job_id: UUID,
        reason: str,
    ) -> AtsSubmissionOutcome:
        async with session_factory() as session, session.begin():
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
        ats_platform: Literal["greenhouse", "lever", "ashby"],
        target_url: str,
        pdf_path: str,
        screening_answers: dict[str, str],
        auto_submit: bool = False,
        lease_owner: str = "juab-core-ats-rpc",
        max_retries: int = 3,
    ) -> AtsSubmissionOutcome:
        """Persist `SUBMITTING`, call `POST /rpc/submit`, and reconcile PostgreSQL state."""
        now = datetime.now(UTC)
        lease_expires = now + timedelta(seconds=max(60, int(self._timeout) + 30))

        # 1. Commit SUBMITTING + lease BEFORE external RPC dispatch (crash-recoverability invariant).
        async with session_factory() as session, session.begin():
            job = (
                await session.execute(
                    select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            if job is None:
                raise ValueError(f"Job {job_id} not found")
            job.lease_owner = lease_owner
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
                    "screening_answers": screening_answers,
                    "auto_submit": auto_submit,
                },
            )
            resp.raise_for_status()
            rpc_result = PlaywrightSubmitRpcResponse.model_validate(resp.json())
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            return await self._mark_submit_unknown(
                session_factory,
                job_id=job_id,
                reason=type(exc).__name__,
            )
        except asyncio.CancelledError:
            await self._mark_submit_unknown(
                session_factory,
                job_id=job_id,
                reason="CancelledError",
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

            if rpc_result.status == "SUBMITTED":
                if not auto_submit:
                    # Safety guard: never accept SUBMITTED when auto_submit=False.
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMIT_UNKNOWN,
                        stage="ats_rpc_auto_submit_guard",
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
                    applied_at = datetime.now(UTC)
                    expires_at = None if job.ats_req_id else applied_at + timedelta(days=90)
                    session.add(
                        AppliedLedgerRow(
                            ledger_id=uuid4(),
                            job_id=job.job_id,
                            ats_req_id=job.ats_req_id,
                            employer_entity=job.employer_entity,
                            canonical_url=job.canonical_url,
                            role_title=job.role_title,
                            email_company_title_key=None,
                            channel="playwright_ats",
                            applied_at=applied_at,
                            expires_at=expires_at,
                            description_embedding=job.description_embedding,
                        )
                    )
                    ledger_written = True
                    final_state = JobState.SUBMITTED
            elif rpc_result.status in {"READY_TO_SUBMIT", "CAPTCHA_PAUSED"}:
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
            ledger_written=ledger_written,
        )
