"""Unit tests for ResendOutbox committed authorization and overlapping-attempt precedence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from src.core.db import AppliedLedgerRow, EmailOutboxRow, JobRow
from src.core.schemas.domain import JobState
from src.execution.resend_outbox import ResendOutbox


def _build_session_factory(
    job: JobRow,
    outbox_holder: list[EmailOutboxRow | None],
    added_rows: list[Any],
) -> MagicMock:
    def _exec(stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        sql = str(stmt)
        if "bounce_suppression" in sql or "applied_ledger" in sql:
            return MagicMock(scalar_one_or_none=lambda: None, scalar_one=lambda: None)
        if "email_outbox" in sql:
            ob = outbox_holder[0]
            return MagicMock(scalar_one_or_none=lambda: ob, scalar_one=lambda: ob)
        return MagicMock(scalar_one_or_none=lambda: job, scalar_one=lambda: job)

    def _add(row: Any) -> None:
        added_rows.append(row)
        if isinstance(row, EmailOutboxRow):
            outbox_holder[0] = row

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_exec)
    session.add = MagicMock(side_effect=_add)
    tx = AsyncMock()
    tx.__aenter__.return_value = session
    tx.__aexit__.return_value = None
    session.begin = MagicMock(return_value=tx)

    sf = MagicMock()
    sf.return_value.__aenter__ = AsyncMock(return_value=session)
    sf.return_value.__aexit__ = AsyncMock(return_value=None)
    return sf


@pytest.mark.asyncio
async def test_resend_outbox_requires_committed_approval_and_recipient() -> None:
    job_id = uuid4()
    job = MagicMock(
        job_id=job_id,
        state=JobState.AWAITING_APPROVAL.value,
        channel="resend_email",
        recipient_email="recruiter@acme.com",
        approved_at=None,
        lease_expires_at=None,
        lease_owner=None,
        ats_req_id=None,
        employer_entity="acme.com",
        canonical_url="https://acme.com/jobs/1",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
    )
    outbox_holder: list[EmailOutboxRow | None] = [None]
    added_rows: list[Any] = []
    sf = _build_session_factory(job, outbox_holder, added_rows)

    outbox = ResendOutbox(
        session_factory=sf,
        api_key="re_test",
        from_email="apply@apply.yourdomain.com",
    )

    with pytest.raises(ValueError, match="no committed operator approval"):
        await outbox.dispatch(
            job_id=job_id,
            recipient_email="recruiter@acme.com",
            subject="Hello",
            text_body="Body",
        )

    job.approved_at = datetime.now(UTC)
    with pytest.raises(ValueError, match="not authorized for email dispatch"):
        await outbox.dispatch(
            job_id=job_id,
            recipient_email="recruiter@acme.com",
            subject="Hello",
            text_body="Body",
        )

    job.state = JobState.SENDING.value
    with pytest.raises(ValueError, match="recipient_email does not match"):
        await outbox.dispatch(
            job_id=job_id,
            recipient_email="attacker@evil.com",
            subject="Hello",
            text_body="Body",
        )


@pytest.mark.asyncio
async def test_resend_outbox_live_lease_superseded_and_sent_precedence_over_4xx() -> None:
    job_id = uuid4()
    now = datetime.now(UTC)
    job = MagicMock(
        job_id=job_id,
        state=JobState.SENDING.value,
        channel="resend_email",
        recipient_email="recruiter@acme.com",
        approved_at=now,
        lease_expires_at=now + timedelta(seconds=60),
        lease_owner="worker-1",
        ats_req_id=None,
        employer_entity="acme.com",
        canonical_url="https://acme.com/jobs/2",
        role_title="Backend Engineer",
        description_embedding=None,
        retry_count=0,
    )
    existing = EmailOutboxRow(
        outbox_id=uuid4(),
        job_id=job_id,
        idempotency_key=f"juab-email-{job_id}",
        message_id=f"<juab-{job_id}@apply.yourdomain.com>",
        recipient_email="recruiter@acme.com",
        subject="Hello",
        payload_hash=None,
        attempt_id=uuid4(),
        status="SENDING",
        created_at=now,
        updated_at=now,
    )
    outbox_holder: list[EmailOutboxRow | None] = [existing]
    added_rows: list[Any] = []
    sf = _build_session_factory(job, outbox_holder, added_rows)

    outbox = ResendOutbox(
        session_factory=sf,
        api_key="re_test",
        from_email="apply@apply.yourdomain.com",
    )

    # 1. Overlapping call while lease is live is superseded without replacing attempt_id.
    original_attempt = existing.attempt_id
    sup_res = await outbox.dispatch(
        job_id=job_id,
        recipient_email="recruiter@acme.com",
        subject="Hello",
        text_body="Body",
    )
    assert sup_res.outcome == "superseded"
    assert existing.attempt_id == original_attempt

    # 2. If lease expired and an attempt gets 422 after another attempt already recorded SENT,
    # SENT takes precedence: job moves to SUBMITTED + AppliedLedgerRow, never FAILED/NO_CHANNEL.
    job.lease_expires_at = now - timedelta(seconds=10)
    outbox_holder[0] = None

    def _handler(_request: httpx.Request) -> httpx.Response:
        # Simulate late 2xx from overlapping first attempt having recorded SENT before this 422 commits.
        assert outbox_holder[0] is not None
        outbox_holder[0].status = "SENT"
        outbox_holder[0].resend_email_id = "re_late_success_123"
        outbox_holder[0].sent_at = datetime.now(UTC)
        return httpx.Response(422, json={"message": "Unprocessable"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        outbox_422 = ResendOutbox(
            session_factory=sf,
            api_key="re_test",
            from_email="apply@apply.yourdomain.com",
            http_client=client,
        )
        res = await outbox_422.dispatch(
            job_id=job_id,
            recipient_email="recruiter@acme.com",
            subject="Hello",
            text_body="Body",
        )

    assert res.outcome == "reconciled"
    assert res.resend_email_id == "re_late_success_123"
    assert outbox_holder[0] is not None
    assert outbox_holder[0].status == "SENT"
    assert job.state == JobState.SUBMITTED.value
    assert any(isinstance(r, AppliedLedgerRow) and r.job_id == job_id for r in added_rows)
