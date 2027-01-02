"""Transactional Resend email outbox with `Idempotency-Key` and IMAP pre-retry checks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.db import LEGACY_TENANT_UUID, BounceSuppressionRow, EmailOutboxRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState
from src.queue.reaper import ImapReconciler
from src.queue.state_machine import (
    reconcile_accepted_outbox_job,
    retry_or_fail_job,
    transition_job_state,
)

logger = get_logger(__name__)


def build_idempotency_key(job_id: UUID, *, payload_hash: str | None = None) -> str:
    """Return deterministic Resend `Idempotency-Key` for a job or replacement payload."""
    if payload_hash:
        return f"juab-email-{job_id}-{payload_hash[:12]}"
    return f"juab-email-{job_id}"


def build_message_id(
    job_id: UUID,
    domain: str = "apply.yourdomain.com",
    *,
    payload_hash: str | None = None,
) -> str:
    """Return deterministic RFC-5322 `Message-ID` for IMAP reconciliation."""
    clean_domain = domain.strip().lower() or "apply.yourdomain.com"
    if payload_hash:
        return f"<juab-{job_id}-{payload_hash[:12]}@{clean_domain}>"
    return f"<juab-{job_id}@{clean_domain}>"


def _compute_payload_hash(
    *,
    from_email: str,
    recipient_email: str,
    subject: str,
    text_body: str,
) -> str:
    canonical = json.dumps(
        {
            "from": from_email,
            "to": recipient_email,
            "subject": subject,
            "text_body": text_body,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_valid_provider_id(response: httpx.Response) -> str | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    raw_id = data.get("id")
    if not isinstance(raw_id, str):
        return None
    cleaned = raw_id.strip()
    if not cleaned or len(cleaned) > 255:
        return None
    return cleaned


@dataclass(frozen=True, slots=True)
class OutboxDispatchResult:
    """Outcome of attempting a transactional Resend email dispatch."""

    outcome: Literal[
        "sent",
        "reconciled",
        "superseded",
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
        payload_hash = _compute_payload_hash(
            from_email=self._from_email,
            recipient_email=normalized_recipient,
            subject=subject,
            text_body=text_body,
        )
        attempt_id = uuid4()

        # Phase 1: Ownership, authorization, suppression check, and durable SENDING state.
        is_retry = False
        async with self._session_factory() as session, session.begin():
            job = (
                await session.execute(
                    select(JobRow).where(JobRow.job_id == job_id).with_for_update()
                )
            ).scalar_one_or_none()
            if job is None:
                raise LookupError(f"Job {job_id} not found")

            existing_outbox = (
                await session.execute(
                    select(EmailOutboxRow)
                    .where(EmailOutboxRow.idempotency_key == idempotency_key)
                    .with_for_update()
                )
            ).scalar_one_or_none()

            replacement_authorized = (
                job.approved_at is not None
                and job.channel == "resend_email"
                and job.state
                in {
                    JobState.SENDING.value,
                    JobState.RETRY.value,
                    JobState.SUBMIT_UNKNOWN.value,
                }
                and job.recipient_email is not None
                and normalized_recipient == job.recipient_email.strip().lower()
            )
            if (
                existing_outbox is not None
                and (
                    existing_outbox.status in {"FAILED", "BOUNCED"}
                    or (
                        replacement_authorized
                        and existing_outbox.recipient_email != normalized_recipient
                    )
                )
                and (
                    existing_outbox.recipient_email != normalized_recipient
                    or existing_outbox.subject != subject
                    or (
                        existing_outbox.payload_hash is not None
                        and existing_outbox.payload_hash != payload_hash
                    )
                )
            ):
                idempotency_key = build_idempotency_key(job_id, payload_hash=payload_hash)
                message_id = build_message_id(job_id, sender_domain, payload_hash=payload_hash)
                existing_outbox = (
                    await session.execute(
                        select(EmailOutboxRow)
                        .where(EmailOutboxRow.idempotency_key == idempotency_key)
                        .with_for_update()
                    )
                ).scalar_one_or_none()

            now = datetime.now(UTC)
            if existing_outbox is not None and existing_outbox.status in {"SENT", "CONFIRMED"}:
                if (
                    existing_outbox.recipient_email != normalized_recipient
                    or existing_outbox.subject != subject
                    or (
                        existing_outbox.payload_hash is not None
                        and existing_outbox.payload_hash != payload_hash
                    )
                ):
                    raise ValueError(
                        f"Idempotency key {idempotency_key} is already bound to a different payload"
                    )
                if job.channel != "resend_email":
                    raise ValueError(
                        f"Job {job_id} channel {job.channel!r} is not authorized for resend_email"
                    )
                if (
                    job.recipient_email is None
                    or existing_outbox.recipient_email != job.recipient_email.strip().lower()
                ):
                    raise ValueError(
                        f"Job {job_id} recipient_email does not match outbox recipient_email"
                    )
                await self._reconcile_completed_replay(
                    session,
                    job,
                    existing_outbox.status,
                    outbox_recipient_email=existing_outbox.recipient_email,
                )
                return OutboxDispatchResult(
                    outcome="reconciled",
                    outbox_id=existing_outbox.outbox_id,
                    resend_email_id=existing_outbox.resend_email_id,
                )

            if job.approved_at is None:
                raise ValueError(f"Job {job_id} has no committed operator approval")
            if job.channel != "resend_email":
                raise ValueError(
                    f"Job {job_id} channel {job.channel!r} is not authorized for resend_email"
                )
            if job.state not in {
                JobState.SENDING.value,
                JobState.RETRY.value,
                JobState.SUBMIT_UNKNOWN.value,
            }:
                raise ValueError(
                    f"Job {job_id} state {job.state!r} is not authorized for email dispatch"
                )
            if (
                job.recipient_email is None
                or normalized_recipient != job.recipient_email.strip().lower()
            ):
                raise ValueError(
                    f"Job {job_id} recipient_email does not match committed recipient_email"
                )

            suppressed = (
                await session.execute(
                    select(BounceSuppressionRow.suppression_id)
                    .where(
                        BounceSuppressionRow.recipient_email == normalized_recipient,
                        or_(
                            BounceSuppressionRow.user_id == job.user_id,
                            and_(
                                BounceSuppressionRow.user_id == LEGACY_TENANT_UUID,
                                BounceSuppressionRow.source_job_id.is_(None),
                            ),
                        ),
                    )
                    .limit(1)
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

            if existing_outbox is None:
                outbox = EmailOutboxRow(
                    outbox_id=uuid4(),
                    user_id=job.user_id,
                    job_id=job_id,
                    idempotency_key=idempotency_key,
                    message_id=message_id,
                    recipient_email=normalized_recipient,
                    subject=subject,
                    payload_hash=payload_hash,
                    attempt_id=attempt_id,
                    status="SENDING",
                    created_at=now,
                    updated_at=now,
                )
                session.add(outbox)
            else:
                outbox = existing_outbox
                if (
                    outbox.recipient_email != normalized_recipient
                    or outbox.subject != subject
                    or (outbox.payload_hash is not None and outbox.payload_hash != payload_hash)
                ):
                    raise ValueError(
                        f"Idempotency key {idempotency_key} is already bound to a different payload"
                    )
                is_retry = True
                if (
                    job.state == JobState.SENDING.value
                    and job.lease_expires_at is not None
                    and job.lease_expires_at > now
                ):
                    return OutboxDispatchResult(
                        outcome="superseded",
                        outbox_id=outbox.outbox_id,
                        resend_email_id=outbox.resend_email_id,
                    )
                if outbox.payload_hash is None:
                    outbox.last_error = "ambiguous_legacy_payload_hash"
                    outbox.updated_at = now
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMIT_UNKNOWN,
                        stage="resend_outbox_legacy_unverified",
                        clear_lease=True,
                        channel="resend_email",
                    )
                    return OutboxDispatchResult(
                        outcome="submit_unknown",
                        outbox_id=outbox.outbox_id,
                        resend_email_id=outbox.resend_email_id,
                    )
                outbox.status = "SENDING"
                outbox.attempt_id = attempt_id
                outbox.updated_at = now

            job.recipient_email = normalized_recipient
            job.channel = "resend_email"
            if job.lease_expires_at is None or job.lease_expires_at <= now:
                lease_seconds = max(60, int(self._timeout_seconds * 4))
                job.lease_owner = job.lease_owner or "resend_outbox"
                job.lease_expires_at = now + timedelta(seconds=lease_seconds)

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
                    job, ob = await self._lock_job_and_outbox(session, job_id, outbox_id)
                    if job.state == JobState.SENDING.value and ob.attempt_id == attempt_id:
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
                    job, ob = await self._lock_job_and_outbox(session, job_id, outbox_id)
                    if imap_status.outcome == "confirmed_reply":
                        ob.status = "CONFIRMED"
                    elif ob.status != "CONFIRMED":
                        ob.status = "SENT"
                    ob.sent_at = ob.sent_at or now
                    ob.updated_at = now
                    if job.state == JobState.CONFIRMED.value:
                        return OutboxDispatchResult(
                            outcome="reconciled",
                            outbox_id=outbox_id,
                            resend_email_id=ob.resend_email_id,
                        )
                    if job.state == JobState.SUBMITTED.value:
                        if imap_status.outcome == "confirmed_reply":
                            await transition_job_state(
                                session,
                                job_id,
                                JobState.CONFIRMED,
                                stage="resend_outbox_imap",
                                clear_lease=True,
                                channel="resend_email",
                            )
                        return OutboxDispatchResult(
                            outcome="reconciled",
                            outbox_id=outbox_id,
                            resend_email_id=ob.resend_email_id,
                        )
                    if job.state == JobState.SENDING.value and ob.attempt_id == attempt_id:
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
                attempt_id=attempt_id,
                error_summary=type(exc).__name__,
            )

        if 200 <= response.status_code < 300:
            resend_id = _extract_valid_provider_id(response)
            async with self._session_factory() as session, session.begin():
                now = datetime.now(UTC)
                job, ob = await self._lock_job_and_outbox(session, job_id, outbox_id)
                if resend_id is None:
                    if ob.status in {"SENT", "CONFIRMED"}:
                        await self._reconcile_completed_replay(
                            session,
                            job,
                            ob.status,
                            outbox_recipient_email=ob.recipient_email,
                        )
                        return OutboxDispatchResult(
                            outcome="reconciled",
                            outbox_id=outbox_id,
                            resend_email_id=ob.resend_email_id,
                        )
                    ob.last_error = "invalid_provider_id"
                    ob.updated_at = now
                    if job.state == JobState.SENDING.value and ob.attempt_id == attempt_id:
                        await transition_job_state(
                            session,
                            job_id,
                            JobState.SUBMIT_UNKNOWN,
                            stage="resend_outbox_invalid_id",
                            clear_lease=True,
                        )
                    return OutboxDispatchResult(
                        outcome="submit_unknown",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )

                ob.resend_email_id = ob.resend_email_id or resend_id
                ob.sent_at = ob.sent_at or now
                ob.updated_at = now
                ob.last_error = None
                if ob.status not in {"CONFIRMED", "BOUNCED"}:
                    ob.status = "SENT"

                if ob.status == "BOUNCED":
                    return OutboxDispatchResult(
                        outcome="reconciled",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )

                if job.state in {JobState.CONFIRMED.value, JobState.SUBMITTED.value}:
                    return OutboxDispatchResult(
                        outcome="reconciled",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )
                if job.state == JobState.SENDING.value and ob.attempt_id == attempt_id:
                    await transition_job_state(
                        session,
                        job_id,
                        JobState.SUBMITTED,
                        stage="resend_outbox_sent",
                        clear_lease=True,
                        channel="resend_email",
                    )
                    return OutboxDispatchResult(
                        outcome="sent",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )
                if (
                    job.state
                    in {
                        JobState.FAILED.value,
                        JobState.NO_CHANNEL.value,
                        JobState.RETRY.value,
                        JobState.SUBMIT_UNKNOWN.value,
                    }
                    and job.channel == "resend_email"
                    and (job.recipient_email or "").strip().lower() == ob.recipient_email
                ):
                    await self._reconcile_completed_replay(
                        session,
                        job,
                        ob.status,
                        outbox_recipient_email=ob.recipient_email,
                    )
                    return OutboxDispatchResult(
                        outcome="reconciled",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )
                # Lease expired or superseded (e.g. channel replaced):
                # preserve provider acceptance evidence without mutating replacement state.
                return OutboxDispatchResult(
                    outcome="reconciled",
                    outbox_id=outbox_id,
                    resend_email_id=ob.resend_email_id,
                )

        if response.status_code == 429 or response.status_code >= 500:
            return await self._handle_transient_failure(
                job_id=job_id,
                outbox_id=outbox_id,
                attempt_id=attempt_id,
                error_summary=f"http_{response.status_code}",
            )

        async with self._session_factory() as session, session.begin():
            now = datetime.now(UTC)
            job, ob = await self._lock_job_and_outbox(session, job_id, outbox_id)
            if ob.status in {"SENT", "CONFIRMED"}:
                await self._reconcile_completed_replay(
                    session,
                    job,
                    ob.status,
                    outbox_recipient_email=ob.recipient_email,
                )
                return OutboxDispatchResult(
                    outcome="reconciled",
                    outbox_id=outbox_id,
                    resend_email_id=ob.resend_email_id,
                )
            if job.state == JobState.SENDING.value and ob.attempt_id == attempt_id:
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

    async def _lock_job_and_outbox(
        self,
        session: AsyncSession,
        job_id: UUID,
        outbox_id: UUID,
    ) -> tuple[JobRow, EmailOutboxRow]:
        """Acquire locks in canonical order: `jobs` first, then `email_outbox`."""
        job = (
            await session.execute(select(JobRow).where(JobRow.job_id == job_id).with_for_update())
        ).scalar_one()
        ob = (
            await session.execute(
                select(EmailOutboxRow)
                .where(EmailOutboxRow.outbox_id == outbox_id)
                .with_for_update()
            )
        ).scalar_one()
        return job, ob

    async def _reconcile_completed_replay(
        self,
        session: AsyncSession,
        job: JobRow,
        outbox_status: str,
        *,
        outbox_recipient_email: str | None = None,
    ) -> None:
        """Advance job to match terminal outbox state using only legal transitions."""
        if outbox_status == "BOUNCED":
            return
        if job.channel != "resend_email":
            return
        if (
            outbox_recipient_email is not None
            and (job.recipient_email or "").strip().lower() != outbox_recipient_email
        ):
            return
        current = JobState(job.state)
        target = JobState.CONFIRMED if outbox_status == "CONFIRMED" else JobState.SUBMITTED
        if current == JobState.CONFIRMED:
            return
        if current == JobState.SUBMITTED:
            if target == JobState.CONFIRMED:
                await transition_job_state(
                    session,
                    job.job_id,
                    JobState.CONFIRMED,
                    stage="resend_outbox_idempotent",
                    clear_lease=True,
                    channel="resend_email",
                )
            return
        if current in {JobState.NO_CHANNEL, JobState.FAILED}:
            await reconcile_accepted_outbox_job(
                session,
                job,
                target,
                stage="resend_outbox_idempotent",
            )
            return
        if current in {
            JobState.RETRY,
            JobState.VERIFIED,
            JobState.AWAITING_APPROVAL,
        }:
            await transition_job_state(
                session,
                job.job_id,
                JobState.SENDING,
                stage="resend_outbox_idempotent",
                clear_lease=False,
                channel="resend_email",
            )
            current = JobState.SENDING
        if current in {JobState.SENDING, JobState.SUBMIT_UNKNOWN}:
            await transition_job_state(
                session,
                job.job_id,
                JobState.SUBMITTED,
                stage="resend_outbox_idempotent",
                clear_lease=True,
                channel="resend_email",
            )
            if target == JobState.CONFIRMED:
                await transition_job_state(
                    session,
                    job.job_id,
                    JobState.CONFIRMED,
                    stage="resend_outbox_idempotent",
                    clear_lease=True,
                    channel="resend_email",
                )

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
        attempt_id: UUID,
        error_summary: str,
    ) -> OutboxDispatchResult:
        async with self._session_factory() as session, session.begin():
            now = datetime.now(UTC)
            job, ob = await self._lock_job_and_outbox(session, job_id, outbox_id)
            if ob.status in {"SENT", "CONFIRMED"}:
                await self._reconcile_completed_replay(
                    session,
                    job,
                    ob.status,
                    outbox_recipient_email=ob.recipient_email,
                )
                return OutboxDispatchResult(
                    outcome="reconciled",
                    outbox_id=outbox_id,
                    resend_email_id=ob.resend_email_id,
                )
            if job.state != JobState.SENDING.value or ob.attempt_id != attempt_id:
                if job.state == JobState.FAILED.value:
                    return OutboxDispatchResult(outcome="failed", outbox_id=outbox_id)
                if job.state in {JobState.SUBMITTED.value, JobState.CONFIRMED.value}:
                    return OutboxDispatchResult(
                        outcome="reconciled",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )
                if job.state == JobState.SUBMIT_UNKNOWN.value:
                    return OutboxDispatchResult(
                        outcome="submit_unknown",
                        outbox_id=outbox_id,
                        resend_email_id=ob.resend_email_id,
                    )
                return OutboxDispatchResult(
                    outcome="superseded",
                    outbox_id=outbox_id,
                    resend_email_id=ob.resend_email_id,
                )

            if ob.status not in {"SENT", "CONFIRMED"}:
                ob.last_error = error_summary
                ob.updated_at = now

            updated = await retry_or_fail_job(session, job_id, stage="resend_outbox_retry")
            if updated.state == JobState.FAILED.value:
                ob.status = "FAILED"
                return OutboxDispatchResult(outcome="failed", outbox_id=outbox_id)
        return OutboxDispatchResult(outcome="retry_scheduled", outbox_id=outbox_id)
