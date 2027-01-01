"""Authoritative 21-state machine and atomic PostgreSQL state transition helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.db import AppliedLedgerRow, JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState

logger = get_logger(__name__)

TERMINAL_STATES: frozenset[JobState] = frozenset(
    {
        JobState.GEO_REJECTED,
        JobState.CONFIRMED,
        JobState.FAILED,
        JobState.EXPIRED,
        JobState.DUPLICATE_APPLIED,
    }
)

TTL_EXPIRABLE_STATES: frozenset[JobState] = frozenset(
    {
        JobState.GEO_REVIEW,
        JobState.AWAITING_APPROVAL,
        JobState.NO_CHANNEL,
    }
)

VALID_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.DISCOVERED: frozenset(
        {
            JobState.DEDUPED,
            JobState.DUPLICATE_APPLIED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.DEDUPED: frozenset(
        {
            JobState.LIVE_VERIFIED,
            JobState.DUPLICATE_APPLIED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.LIVE_VERIFIED: frozenset(
        {
            JobState.GEO_REVIEW,
            JobState.GEO_APPROVED,
            JobState.GEO_REJECTED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.GEO_REVIEW: frozenset(
        {
            JobState.GEO_APPROVED,
            JobState.GEO_REJECTED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.GEO_APPROVED: frozenset(
        {
            JobState.TAILORED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.GEO_REJECTED: frozenset(),
    JobState.TAILORED: frozenset(
        {
            JobState.VERIFIED,
            JobState.AWAITING_APPROVAL,
            JobState.NO_CHANNEL,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.VERIFIED: frozenset(
        {
            JobState.AWAITING_APPROVAL,
            JobState.NO_CHANNEL,
            JobState.DUPLICATE_APPLIED,
            JobState.CAPTCHA_PAUSED,
            JobState.PAUSED_QUESTION,
            JobState.SUBMITTING,
            JobState.SENDING,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.AWAITING_APPROVAL: frozenset(
        {
            JobState.VERIFIED,
            JobState.SENDING,
            JobState.NO_CHANNEL,
            JobState.GEO_REJECTED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.NO_CHANNEL: frozenset(
        {
            JobState.AWAITING_APPROVAL,
            JobState.DUPLICATE_APPLIED,
            JobState.SUBMITTED,
            JobState.CONFIRMED,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.PAUSED_QUESTION: frozenset(
        {
            JobState.AWAITING_APPROVAL,
            JobState.EXPIRED,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.CAPTCHA_PAUSED: frozenset(
        {
            JobState.SUBMITTING,
            JobState.SUBMIT_UNKNOWN,
            JobState.SUBMITTED,
            JobState.CONFIRMED,
            JobState.EXPIRED,
            JobState.FAILED,
        }
    ),
    JobState.SUBMITTING: frozenset(
        {
            JobState.SUBMITTED,
            JobState.AWAITING_APPROVAL,
            JobState.DUPLICATE_APPLIED,
            JobState.PAUSED_QUESTION,
            JobState.CAPTCHA_PAUSED,
            JobState.NO_CHANNEL,
            JobState.SUBMIT_UNKNOWN,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.SUBMIT_UNKNOWN: frozenset(
        {
            JobState.SUBMITTED,
            JobState.CONFIRMED,
            JobState.FAILED,
        }
    ),
    JobState.SENDING: frozenset(
        {
            JobState.SUBMITTED,
            JobState.CONFIRMED,
            JobState.NO_CHANNEL,
            JobState.SUBMIT_UNKNOWN,
            JobState.RETRY,
            JobState.FAILED,
        }
    ),
    JobState.SUBMITTED: frozenset(
        {
            JobState.CONFIRMED,
            JobState.NO_CHANNEL,
            JobState.FAILED,
        }
    ),
    JobState.CONFIRMED: frozenset(),
    JobState.RETRY: frozenset(
        {
            JobState.DISCOVERED,
            JobState.DEDUPED,
            JobState.LIVE_VERIFIED,
            JobState.GEO_APPROVED,
            JobState.TAILORED,
            JobState.VERIFIED,
            JobState.AWAITING_APPROVAL,
            JobState.NO_CHANNEL,
            JobState.CAPTCHA_PAUSED,
            JobState.PAUSED_QUESTION,
            JobState.SUBMITTING,
            JobState.SENDING,
            JobState.SUBMIT_UNKNOWN,
            JobState.EXPIRED,
            JobState.FAILED,
        }
    ),
    JobState.FAILED: frozenset(),
    JobState.EXPIRED: frozenset(),
    JobState.DUPLICATE_APPLIED: frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when a state transition violates the 21-state machine."""

    def __init__(self, job_id: UUID, current_state: JobState, target_state: JobState) -> None:
        self.job_id = job_id
        self.current_state = current_state
        self.target_state = target_state
        super().__init__(
            f"Invalid transition for job {job_id}: {current_state.value} -> {target_state.value}"
        )


def is_valid_transition(current_state: JobState, target_state: JobState) -> bool:
    """Return True if `current_state -> target_state` is permitted."""
    return target_state in VALID_TRANSITIONS[current_state]


def compute_backoff_seconds(
    retry_count: int, base_seconds: int = 30, cap_seconds: int = 900
) -> int:
    """Compute bounded exponential backoff in seconds for `RETRY`."""
    delay = base_seconds * (2 ** max(retry_count, 0))
    return min(int(delay), cap_seconds)


async def transition_job_state(
    session: AsyncSession,
    job_id: UUID,
    target_state: JobState,
    *,
    stage: str = "state_machine",
    clear_lease: bool = True,
    channel: str | None = None,
    human_reject_reason: str | None = None,
    retry_count: int | None = None,
    next_retry_at: datetime | None = None,
) -> JobRow:
    """Atomically validate and transition a `jobs` row, writing `applied_ledger` on `SUBMITTED`."""
    stmt = select(JobRow).where(JobRow.job_id == job_id).with_for_update()
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        raise LookupError(f"Job {job_id} not found")

    current_state = JobState(job.state)
    if current_state == target_state:
        return job

    if not is_valid_transition(current_state, target_state):
        raise InvalidStateTransitionError(job_id, current_state, target_state)

    now = datetime.now(UTC)
    job.state = target_state.value
    job.state_entered_at = now
    job.updated_at = now

    if clear_lease:
        job.lease_expires_at = None
        job.lease_owner = None

    if channel is not None:
        job.channel = channel
    if human_reject_reason is not None:
        job.human_reject_reason = human_reject_reason
    if retry_count is not None:
        job.retry_count = retry_count
    if next_retry_at is not None or target_state != JobState.RETRY:
        job.next_retry_at = next_retry_at

    if target_state in {JobState.SUBMITTED, JobState.CONFIRMED}:
        await _ensure_applied_ledger_entry(
            session,
            job,
            applied_at=now,
            refresh_existing=(current_state == JobState.NO_CHANNEL),
        )

    await session.flush()

    logger.info(
        "job_state_transitioned",
        trace_id=job.trace_id,
        job_id=str(job.job_id),
        from_state=current_state.value,
        state=target_state.value,
        stage=stage,
    )
    return job


async def retry_or_fail_job(
    session: AsyncSession,
    job_id: UUID,
    *,
    stage: str = "retry_policy",
    max_retries: int = 3,
    base_backoff_seconds: int = 30,
) -> JobRow:
    """Transition job to `RETRY` with exponential backoff, or `FAILED` after `max_retries`."""
    stmt = select(JobRow).where(JobRow.job_id == job_id).with_for_update()
    result = await session.execute(stmt)
    job = result.scalar_one_or_none()
    if job is None:
        raise LookupError(f"Job {job_id} not found")

    current_state = JobState(job.state)
    now = datetime.now(UTC)

    if job.retry_count >= max_retries:
        if not is_valid_transition(current_state, JobState.FAILED):
            raise InvalidStateTransitionError(job_id, current_state, JobState.FAILED)
        job.state = JobState.FAILED.value
        job.state_entered_at = now
        job.updated_at = now
        job.lease_expires_at = None
        job.lease_owner = None
        job.next_retry_at = None
        await session.flush()
        logger.warning(
            "job_max_retries_exceeded",
            trace_id=job.trace_id,
            job_id=str(job.job_id),
            from_state=current_state.value,
            state=JobState.FAILED.value,
            stage=stage,
            retry_count=job.retry_count,
        )
        return job

    if current_state != JobState.RETRY and not is_valid_transition(current_state, JobState.RETRY):
        raise InvalidStateTransitionError(job_id, current_state, JobState.RETRY)

    delay = compute_backoff_seconds(job.retry_count, base_seconds=base_backoff_seconds)
    job.retry_count += 1
    job.state = JobState.RETRY.value
    job.state_entered_at = now
    job.updated_at = now
    job.lease_expires_at = None
    job.lease_owner = None
    job.next_retry_at = now + timedelta(seconds=delay)
    await session.flush()
    logger.info(
        "job_scheduled_retry",
        trace_id=job.trace_id,
        job_id=str(job.job_id),
        from_state=current_state.value,
        state=JobState.RETRY.value,
        stage=stage,
        retry_count=job.retry_count,
        backoff_seconds=delay,
    )
    return job


async def expire_stale_leads(
    session: AsyncSession,
    *,
    ttl_days: int = 7,
    now: datetime | None = None,
) -> int:
    """Expire stale `GEO_REVIEW`, `AWAITING_APPROVAL`, and `NO_CHANNEL` leads after `ttl_days`."""
    reference = now or datetime.now(UTC)
    cutoff = reference - timedelta(days=ttl_days)
    expirable = [s.value for s in TTL_EXPIRABLE_STATES]
    stmt = (
        update(JobRow)
        .where(
            JobRow.state.in_(expirable),
            JobRow.state_entered_at < cutoff,
        )
        .values(
            state=JobState.EXPIRED.value,
            state_entered_at=reference,
            updated_at=reference,
            lease_expires_at=None,
            lease_owner=None,
        )
        .returning(JobRow.job_id)
    )
    res = await session.execute(stmt)
    expired_ids = list(res.scalars().all())
    if expired_ids:
        logger.info(
            "stale_leads_expired",
            count=len(expired_ids),
            ttl_days=ttl_days,
            stage="ttl_expiry",
        )
    return len(expired_ids)


async def _ensure_applied_ledger_entry(
    session: AsyncSession,
    job: JobRow,
    *,
    applied_at: datetime,
    refresh_existing: bool = False,
) -> AppliedLedgerRow:
    """Insert or refresh an `applied_ledger` record when a job reaches `SUBMITTED`."""
    existing = await session.execute(
        select(AppliedLedgerRow).where(AppliedLedgerRow.job_id == job.job_id)
    )
    found = existing.scalar_one_or_none()
    if found is not None:
        has_ats_req_id = bool(found.ats_req_id and found.ats_req_id.strip())
        if refresh_existing and not has_ats_req_id:
            found.applied_at = applied_at
            found.expires_at = applied_at + timedelta(days=90)
            if job.channel:
                found.channel = job.channel
        return found

    effective_channel = job.channel or "playwright_ats"
    ats_req_id = job.ats_req_id.strip() if job.ats_req_id and job.ats_req_id.strip() else None
    expires_at = None if ats_req_id is not None else applied_at + timedelta(days=90)

    email_key: str | None = None
    if effective_channel == "resend_email" and job.recipient_email:
        email_key = (
            f"{job.recipient_email.strip().lower()}|"
            f"{job.employer_entity}|"
            f"{job.normalized_role_title}"
        )

    entry = AppliedLedgerRow(
        ledger_id=uuid4(),
        job_id=job.job_id,
        ats_req_id=ats_req_id,
        employer_entity=job.employer_entity,
        canonical_url=job.canonical_url,
        role_title=job.role_title,
        email_company_title_key=email_key,
        channel=effective_channel,
        applied_at=applied_at,
        expires_at=expires_at,
        description_embedding=job.description_embedding,
        description_embedding_768=job.description_embedding_768,
    )
    session.add(entry)
    return entry


async def reconcile_accepted_outbox_job(
    session: AsyncSession,
    job: JobRow,
    target_state: JobState,
    *,
    stage: str = "resend_outbox_reconcile",
) -> JobRow:
    """Reconcile a job backed by accepted `email_outbox` evidence to `SUBMITTED`/`CONFIRMED`."""
    if target_state not in {JobState.SUBMITTED, JobState.CONFIRMED}:
        raise ValueError(
            f"Outbox acceptance reconciliation only targets SUBMITTED/CONFIRMED, got {target_state}"
        )

    current_state = JobState(job.state)
    if current_state == JobState.CONFIRMED:
        return job
    if current_state == JobState.SUBMITTED and target_state == JobState.SUBMITTED:
        await _ensure_applied_ledger_entry(session, job, applied_at=datetime.now(UTC))
        return job

    now = datetime.now(UTC)
    job.state = target_state.value
    job.state_entered_at = now
    job.updated_at = now
    job.lease_expires_at = None
    job.lease_owner = None
    job.next_retry_at = None
    job.channel = "resend_email"

    await _ensure_applied_ledger_entry(session, job, applied_at=now)
    await session.flush()

    logger.info(
        "job_outbox_acceptance_reconciled",
        trace_id=job.trace_id,
        job_id=str(job.job_id),
        from_state=current_state.value,
        state=target_state.value,
        stage=stage,
    )
    return job
