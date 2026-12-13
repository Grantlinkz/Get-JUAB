"""Transactional Resend email outbox with `Idempotency-Key` and IMAP pre-retry checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.db import BounceSuppressionRow, EmailOutboxRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState
from src.queue.reaper import ImapReconciler
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)


def build_idempotency_key(job_id: UUID) -> str:
    """Return deterministic Resend `Idempotency-Key` for a job."""
    return f"juab-email-{job_id}"


def build_message_id(job_id: UUID, domain: str = "apply.yourdomain.com") -> str:
    """Return deterministic RFC-5322 `Message-ID` for IMAP reconciliation."""
    clean_domain = domain.strip().lower() or "apply.yourdomain.com"
    return f"<juab-{job_id}@{clean_domain}>"


@dataclass(frozen=True, slots=True)
class OutboxDispatchResult:
    """Outcome of attempting a transactional Resend email dispatch."""

    outcome: Literal[
        "sent",
        "reconciled",
        "suppressed",
        "retry_scheduled",
        "submit_unknown",
        "failed",
    ]
    outbox_id: UUID | None = None
    resend_email_id: str | None = None


class ResendOutbox:
    """Crash-recoverable Resend email dispatcher backed by `email_outbox`."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        api_key: str,
        from_email: str,
        base_url: str = "https://api.resend.com",
        http_client: httpx.AsyncClient | None = None,
        imap_reconciler: ImapReconciler | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._session_factory = session_factory
        self._api_key = api_key
        self._from_email = from_email
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client
        self._imap_reconciler = imap_reconciler
        self._timeout_seconds = timeout_seconds

    async def dispatch(
        self,
        *,
        job_id: UUID,
        recipient_email: str,
        subject: str,
        text_body: str,
    ) -> OutboxDispatchResult:
        """Write `SENDING` + `email_outbox` before calling Resend, checking IMAP on retries."""
        normalized_recipient = recipient_email.strip().lower()
        sender_domain = (
            self._from_email.split("@")[-1] if "@" in self._from_email else "apply.yourdomain.com"
        )
        idempotency_key = build_idempotency_key(job_id)
        message_id = build_message_id(job_id, sender_domain)

        # Phase 1: Suppression check & durable SENDING state before any external HTTP call.
        is_retry = False
        async with self._session_factory() as session, session.begin():
            suppressed = (
                await session.execute(
                    select(BounceSuppressionRow.suppression_id).where(
                        BounceSuppressionRow.recipient_email == normalized_recipient
                    )
                )
            ).scalar_one_or_none()
            if suppressed is not None:
                await transition_job_state(
                    session,
                    job_id,
                    JobState.NO_CHANNEL,
                    stage="resend_outbox_suppressed",
                    clear_lease=True,
                )
                logger.info(
                    "recipient_suppressed_routed_to_no_channel",
                    job_id=str(job_id),
                    stage="resend_outbox",
                )
                return OutboxDispatchResult(outcome="suppressed")

            job = (
                await session.execute(
                    select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            if job is None:
                raise LookupError(f"Job {job_id} not found")
            job.recipient_email = normalized_recipient
            job.channel = "resend_email"

            existing_outbox = (
                await session.execute(
                    select(EmailOutboxRow)
                    .where(EmailOutboxRow.idempotency_key == idempotency_key)
                    .with_for_update()
                )
            ).scalar_one_or_none()

            now = datetime.now(UTC)
            if existing_outbox is None:
                outbox = EmailOutboxRow(
                    outbox_id=uuid4(),
                    job_id=job_id,
                    idempotency_key=idempotency_key,
                    message_id=message_id,
                    recipient_email=normalized_recipient,
                    subject=subject,
                    status="SENDING",
                    created_at=now,
                    updated_at=now,
                )
                session.add(outbox)
            else:
                outbox = existing_outbox
                is_retry = True
                if outbox.status in {"SENT", "CONFIRMED"}:
                    target = (
                        JobState.CONFIRMED if outbox.status == "CONFIRMED" else JobState.SUBMITTED
                    )
                    if target == JobState.CONFIRMED and job.state != JobState.SUBMITTED.value:
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.SUBMITTED,
                            stage="resend_outbox_idempotent",
                            channel="resend_email",
                        )
                    await transition_job_state(
                        session,
                        job_id,
                        target,
                        stage="resend_outbox_idempotent",
                        channel="resend_email",
                    )
                    return OutboxDispatchResult(
                        outcome="reconciled",
                        outbox_id=outbox.outbox_id,
                        resend_email_id=outbox.resend_email_id,
                    )
                outbox.status = "SENDING"
                outbox.updated_at = now

            await transition_job_state(
                session,
                job_id,
                JobState.SENDING,
                stage="resend_outbox_prepare",
                clear_lease=False,
                channel="resend_email",
            )
            outbox_id = outbox.outbox_id
            effective_message_id = outbox.message_id

        # Phase 2: On retry, check IMAP before resending to prevent duplicate emails.
        if is_retry and self._imap_reconciler is not None:
            imap_status = await self._imap_reconciler.check_message_id(effective_message_id)
            if imap_status.outcome == "duplicate_detected":
                async with self._session_factory() as session, session.begin():
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMIT_UNKNOWN,
                        stage="resend_outbox_imap",
                        clear_lease=True,
                    )
                return OutboxDispatchResult(outcome="submit_unknown", outbox_id=outbox_id)

            if imap_status.outcome in {"sent_or_confirmed", "confirmed_reply"}:
                async with self._session_factory() as session, session.begin():
                    now = datetime.now(UTC)
                    ob = (
                        await session.execute(
                            select(EmailOutboxRow)
                            .where(EmailOutboxRow.outbox_id == outbox_id)
                            .with_for_update()
                        )
                    ).scalar_one()
                    ob.status = "CONFIRMED" if imap_status.outcome == "confirmed_reply" else "SENT"
                    ob.sent_at = ob.sent_at or now
                    ob.updated_at = now
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMITTED,
                        stage="resend_outbox_imap",
                        clear_lease=True,
                        channel="resend_email",
                    )
                    if imap_status.outcome == "confirmed_reply":
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.CONFIRMED,
                            stage="resend_outbox_imap",
                            clear_lease=True,
                            channel="resend_email",
                        )
                return OutboxDispatchResult(outcome="reconciled", outbox_id=outbox_id)

        # Phase 3: External Resend HTTP call with Idempotency-Key.
        payload = {
            "from": self._from_email,
            "to": [normalized_recipient],
            "subject": subject,
            "text": text_body,
            "headers": {"Message-ID": effective_message_id},
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Idempotency-Key": idempotency_key,
            "Content-Type": "application/json",
        }

        try:
            response = await self._post_email(payload=payload, headers=headers)
        except httpx.HTTPError as exc:
            return await self._handle_transient_failure(
                job_id=job_id,
                outbox_id=outbox_id,
                error_summary=type(exc).__name__,
            )

        if 200 <= response.status_code < 300:
            data = response.json()
            resend_id = str(data.get("id", "")) or None
            async with self._session_factory() as session, session.begin():
                now = datetime.now(UTC)
                ob = (
                    await session.execute(
                        select(EmailOutboxRow)
                        .where(EmailOutboxRow.outbox_id == outbox_id)
                        .with_for_update()
                    )
                ).scalar_one()
                ob.status = "SENT"
                ob.resend_email_id = resend_id
                ob.sent_at = now
                ob.updated_at = now
                ob.last_error = None
                await transition_job_state(
                    session,
                    job_id,
                    JobState.SUBMITTED,
                    stage="resend_outbox_sent",
                    clear_lease=True,
                    channel="resend_email",
                )
            return OutboxDispatchResult(
                outcome="sent", outbox_id=outbox_id, resend_email_id=resend_id
            )

        if response.status_code == 429 or response.status_code >= 500:
            return await self._handle_transient_failure(
                job_id=job_id,
                outbox_id=outbox_id,
                error_summary=f"http_{response.status_code}",
            )

        async with self._session_factory() as session, session.begin():
            now = datetime.now(UTC)
            ob = (
                await session.execute(
                    select(EmailOutboxRow)
                    .where(EmailOutboxRow.outbox_id == outbox_id)
                    .with_for_update()
                )
            ).scalar_one()
            ob.status = "FAILED"
            ob.last_error = f"http_{response.status_code}"
            ob.updated_at = now
            await transition_job_state(
                session,
                job_id,
                JobState.NO_CHANNEL,
                stage="resend_outbox_permanent_error",
                clear_lease=True,
            )
        return OutboxDispatchResult(outcome="failed", outbox_id=outbox_id)

    async def _post_email(
        self,
        *,
        payload: Mapping[str, Any],
        headers: dict[str, str],
    ) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.post(
                f"{self._base_url}/emails",
                json=payload,
                headers=headers,
                timeout=self._timeout_seconds,
            )
        async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
            return await client.post(
                f"{self._base_url}/emails",
                json=payload,
                headers=headers,
            )

    async def _handle_transient_failure(
        self,
        *,
        job_id: UUID,
        outbox_id: UUID,
        error_summary: str,
    ) -> OutboxDispatchResult:
        async with self._session_factory() as session, session.begin():
            now = datetime.now(UTC)
            ob = (
                await session.execute(
                    select(EmailOutboxRow)
                    .where(EmailOutboxRow.outbox_id == outbox_id)
                    .with_for_update()
                )
            ).scalar_one()
            ob.last_error = error_summary
            ob.updated_at = now
            updated = await retry_or_fail_job(session, job_id, stage="resend_outbox_retry")
            if updated.state == JobState.FAILED.value:
                ob.status = "FAILED"
                return OutboxDispatchResult(outcome="failed", outbox_id=outbox_id)
        return OutboxDispatchResult(outcome="retry_scheduled", outbox_id=outbox_id)
