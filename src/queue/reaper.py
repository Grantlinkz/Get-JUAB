"""Atomic lease reaper recovering crashed workers and reconciling `SENDING` via IMAP."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import EmailOutboxRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState
from src.queue.state_machine import retry_or_fail_job, transition_job_state

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ImapMessageStatus:
    """Result of checking IMAP Sent/Inbox for a deterministic `Message-ID`."""

    outcome: Literal["not_found", "sent_or_confirmed", "confirmed_reply", "duplicate_detected"]
    match_count: int = 0


class ImapReconciler(Protocol):
    """Protocol implemented by the async IMAP listener for `SENDING` reconciliation."""

    async def check_message_id(self, message_id: str) -> ImapMessageStatus: ...


async def reap_expired_leases(
    session: AsyncSession,
    *,
    imap_reconciler: ImapReconciler | None = None,
    batch_size: int = 20,
    max_retries: int = 3,
    now: datetime | None = None,
) -> dict[str, int]:
    """Atomically claim expired leases (`FOR UPDATE SKIP LOCKED`) and recover safely."""
    reference = now or datetime.now(UTC)
    claim_sql = text(
        """
        SELECT job_id
        FROM jobs
        WHERE lease_expires_at IS NOT NULL
          AND lease_expires_at < :now
        ORDER BY lease_expires_at ASC
        FOR UPDATE SKIP LOCKED
        LIMIT :batch_size
        """
    )
    res = await session.execute(claim_sql, {"now": reference, "batch_size": batch_size})
    expired_ids: list[UUID] = list(res.scalars().all())

    counts: dict[str, int] = {
        "reaped": 0,
        "submit_unknown": 0,
        "sending_reconciled": 0,
        "retried": 0,
        "failed": 0,
    }
    if not expired_ids:
        return counts

    jobs_res = await session.execute(select(JobRow).where(JobRow.job_id.in_(expired_ids)))
    jobs = list(jobs_res.scalars().all())

    for job in jobs:
        counts["reaped"] += 1
        current_state = JobState(job.state)

        if current_state == JobState.SUBMITTING:
            await transition_job_state(
                session,
                job.job_id,
                JobState.SUBMIT_UNKNOWN,
                stage="lease_reaper",
                clear_lease=True,
            )
            counts["submit_unknown"] += 1
            continue

        if current_state == JobState.SENDING:
            outcome = await _reconcile_sending_job(
                session,
                job,
                imap_reconciler=imap_reconciler,
                max_retries=max_retries,
                now=reference,
            )
            counts[outcome] += 1
            continue

        updated = await retry_or_fail_job(
            session,
            job.job_id,
            stage="lease_reaper",
            max_retries=max_retries,
        )
        if updated.state == JobState.FAILED.value:
            counts["failed"] += 1
        else:
            counts["retried"] += 1

    return counts


async def _reconcile_sending_job(
    session: AsyncSession,
    job: JobRow,
    *,
    imap_reconciler: ImapReconciler | None,
    max_retries: int,
    now: datetime,
) -> str:
    outbox = (
        await session.execute(
            select(EmailOutboxRow)
            .where(EmailOutboxRow.job_id == job.job_id)
            .order_by(EmailOutboxRow.created_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()

    if outbox is not None and imap_reconciler is not None:
        imap_status = await imap_reconciler.check_message_id(outbox.message_id)
        if imap_status.outcome == "duplicate_detected":
            await transition_job_state(
                session,
                job.job_id,
                JobState.SUBMIT_UNKNOWN,
                stage="lease_reaper_imap",
                clear_lease=True,
            )
            logger.warning(
                "duplicate_message_id_detected",
                trace_id=job.trace_id,
                job_id=str(job.job_id),
                stage="lease_reaper_imap",
            )
            return "submit_unknown"

        if imap_status.outcome in {"sent_or_confirmed", "confirmed_reply"}:
            target_outbox = "CONFIRMED" if imap_status.outcome == "confirmed_reply" else "SENT"
            target_job = (
                JobState.CONFIRMED
                if imap_status.outcome == "confirmed_reply"
                else JobState.SUBMITTED
            )
            outbox.status = target_outbox
            outbox.sent_at = outbox.sent_at or now
            outbox.updated_at = now
            if target_job == JobState.CONFIRMED:
                await transition_job_state(
                    session,
                    job.job_id,
                    JobState.SUBMITTED,
                    stage="lease_reaper_imap",
                    clear_lease=True,
                    channel="resend_email",
                )
            await transition_job_state(
                session,
                job.job_id,
                target_job,
                stage="lease_reaper_imap",
                clear_lease=True,
                channel="resend_email",
            )
            return "sending_reconciled"

    updated = await retry_or_fail_job(
        session,
        job.job_id,
        stage="lease_reaper_sending",
        max_retries=max_retries,
    )
    if updated.state == JobState.FAILED.value:
        return "failed"
    return "retried"
