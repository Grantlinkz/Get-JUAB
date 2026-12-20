"""Integration tests for PostgreSQL queue, 3-layer dedup, reaper, Resend outbox, IMAP, and probes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.config import Settings
from src.core.db import (
    AppliedLedgerRow,
    BounceSuppressionRow,
    EmailOutboxRow,
    JobRow,
    check_postgres_health,
    check_wal_archiving_health,
)
from src.core.schemas.domain import JobState
from src.execution.imap_listener import AsyncImapListener
from src.execution.resend_outbox import ResendOutbox, build_idempotency_key, build_message_id
from src.intelligence.dedup import DedupCandidate, ThreeLayerDeduplicator, compute_content_hash
from src.main import create_app
from src.queue.reaper import reap_expired_leases
from src.queue.state_machine import expire_stale_leads, retry_or_fail_job, transition_job_state
from src.queue.worker import claim_jobs
from tests.doubles.email_double import MockImapServer, MockResendServer


def _make_job(
    *,
    state: JobState = JobState.DISCOVERED,
    employer_entity: str = "acme.com",
    role_title: str = "Senior Backend Engineer",
    ats_req_id: str | None = None,
    canonical_url: str | None = None,
    lease_expires_at: datetime | None = None,
    lease_owner: str | None = None,
    state_entered_at: datetime | None = None,
    discovered_at: datetime | None = None,
    embedding: list[float] | None = None,
    channel: str | None = None,
    recipient_email: str | None = None,
    approved_at: datetime | None = None,
) -> JobRow:
    jid = uuid4()
    now = datetime.now(UTC)
    desc = f"Build distributed Python services for {employer_entity} ({jid})"
    return JobRow(
        job_id=jid,
        source_tier="tier_a",
        connector="greenhouse",
        canonical_url=canonical_url or f"https://boards.greenhouse.io/acme/jobs/{jid}",
        ats_req_id=ats_req_id,
        content_hash=compute_content_hash(desc),
        company_name="Acme Corp",
        employer_entity=employer_entity,
        role_title=role_title,
        normalized_role_title=role_title.lower(),
        raw_description_sanitized=desc,
        description_embedding=embedding,
        dedup_flag="none",
        state=state.value,
        lease_expires_at=lease_expires_at,
        lease_owner=lease_owner,
        state_entered_at=state_entered_at or now,
        channel=channel,
        recipient_email=recipient_email,
        approved_at=approved_at,
        trace_id=f"trace-{jid}",
        discovered_at=discovered_at or now,
        updated_at=now,
    )


async def test_concurrent_skip_locked_claims_are_disjoint(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two concurrent workers claiming with `FOR UPDATE SKIP LOCKED` never claim the same job."""
    async with session_factory() as session, session.begin():
        for _ in range(6):
            session.add(_make_job(state=JobState.DISCOVERED))

    async def _claim(owner: str) -> list[str]:
        async with session_factory() as s, s.begin():
            rows = await claim_jobs(
                s,
                states=[JobState.DISCOVERED],
                lease_owner=owner,
                batch_size=3,
            )
            return [str(r.job_id) for r in rows]

    batch_a, batch_b = await asyncio.gather(_claim("worker-a"), _claim("worker-b"))
    assert len(batch_a) == 3
    assert len(batch_b) == 3
    assert set(batch_a).isdisjoint(set(batch_b))


async def test_reaper_recovers_expired_submitting_sending_and_other_leases(
    session_factory: async_sessionmaker[AsyncSession],
    mock_resend: MockResendServer,
    mock_imap: MockImapServer,
) -> None:
    """Reaper routes `SUBMITTING` -> `SUBMIT_UNKNOWN`, reconciles `SENDING` via IMAP, and retries others."""
    expired_at = datetime.now(UTC) - timedelta(seconds=120)
    submitting_job = _make_job(
        state=JobState.SUBMITTING,
        lease_expires_at=expired_at,
        lease_owner="crashed-pw",
        channel="playwright_ats",
    )
    sending_job = _make_job(
        state=JobState.SENDING,
        lease_expires_at=expired_at,
        lease_owner="crashed-email",
        channel="resend_email",
    )
    tailoring_job = _make_job(
        state=JobState.GEO_APPROVED,
        lease_expires_at=expired_at,
        lease_owner="crashed-tailor",
    )

    msg_id = build_message_id(sending_job.job_id, "apply.yourdomain.com")
    # Simulate Resend having delivered the email before worker crashed!
    mock_resend.state.sent_emails.append({"id": "re_1", "message_id": msg_id})

    async with session_factory() as session, session.begin():
        session.add_all([submitting_job, sending_job, tailoring_job])
        await session.flush()
        session.add(
            EmailOutboxRow(
                outbox_id=uuid4(),
                job_id=sending_job.job_id,
                idempotency_key=build_idempotency_key(sending_job.job_id),
                message_id=msg_id,
                recipient_email="hiring@acme.com",
                subject="Backend Role",
                status="SENDING",
            )
        )

    imap_listener = AsyncImapListener(
        host="127.0.0.1",
        port=mock_imap.port,
        user="apply@apply.yourdomain.com",
        password="pw",
        use_ssl=False,
    )

    async with session_factory() as session, session.begin():
        summary = await reap_expired_leases(session, imap_reconciler=imap_listener)

    assert summary["reaped"] == 3
    assert summary["submit_unknown"] == 1
    assert summary["sending_reconciled"] == 1
    assert summary["retried"] == 1

    async with session_factory() as session:
        j_sub = await session.get(JobRow, submitting_job.job_id)
        j_snd = await session.get(JobRow, sending_job.job_id)
        j_tlr = await session.get(JobRow, tailoring_job.job_id)
        ledger = (
            await session.execute(
                select(AppliedLedgerRow).where(AppliedLedgerRow.job_id == sending_job.job_id)
            )
        ).scalar_one_or_none()

    assert j_sub is not None and j_sub.state == JobState.SUBMIT_UNKNOWN.value
    assert j_snd is not None and j_snd.state == JobState.SUBMITTED.value
    assert j_tlr is not None and j_tlr.state == JobState.RETRY.value and j_tlr.retry_count == 1
    assert ledger is not None and ledger.expires_at is not None


async def test_three_layer_dedup_and_ttl_expiry(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies 14d discovery dedup, borderline flagging, 90d/indefinite ledger, and 7d TTL."""
    emb_base = [1.0] + [0.0] * 1535
    emb_borderline = [0.84, 0.542586] + [0.0] * 1534  # cosine ~ 0.84 (0.80..0.88)

    job1 = _make_job(
        state=JobState.AWAITING_APPROVAL,
        ats_req_id="REQ-999",
        employer_entity="stripe.com",
        embedding=emb_base,
        state_entered_at=datetime.now(UTC) - timedelta(days=8),
    )
    job2_borderline = _make_job(
        state=JobState.DISCOVERED,
        employer_entity="stripe.com",
        embedding=emb_borderline,
    )

    async with session_factory() as session, session.begin():
        session.add_all([job1, job2_borderline])

    dedup = ThreeLayerDeduplicator()
    async with session_factory() as session:
        res_borderline = await dedup.evaluate(
            session,
            DedupCandidate(
                job_id=job2_borderline.job_id,
                canonical_url=job2_borderline.canonical_url,
                ats_req_id=None,
                content_hash=job2_borderline.content_hash,
                employer_entity="stripe.com",
                normalized_role_title=job2_borderline.normalized_role_title,
                description_embedding=emb_borderline,
            ),
        )
    assert res_borderline.outcome == "unique"
    assert res_borderline.dedup_flag == "borderline_match"

    # Transition job1 -> SENDING -> SUBMITTED (writes applied_ledger with indefinite expiry for ats_req_id)
    async with session_factory() as session, session.begin():
        await transition_job_state(session, job1.job_id, JobState.SENDING)
        await transition_job_state(
            session, job1.job_id, JobState.SUBMITTED, channel="playwright_ats"
        )

    async with session_factory() as session:
        res_applied = await dedup.evaluate(
            session,
            DedupCandidate(
                job_id=uuid4(),
                canonical_url="https://other-repost.example.com/1",
                ats_req_id="REQ-999",
                content_hash="different",
                employer_entity="other.com",
                normalized_role_title="different role",
            ),
        )
    assert res_applied.outcome == "applied_duplicate"
    assert res_applied.reason == "applied_ledger_ats_req_id"

    # Test 7d TTL expiry on stale NO_CHANNEL lead
    stale_job = _make_job(
        state=JobState.NO_CHANNEL,
        state_entered_at=datetime.now(UTC) - timedelta(days=8),
    )
    async with session_factory() as session, session.begin():
        session.add(stale_job)
    async with session_factory() as session, session.begin():
        expired = await expire_stale_leads(session, ttl_days=7)
    assert expired == 1


async def test_resend_outbox_imap_and_webhook_lifecycle(
    session_factory: async_sessionmaker[AsyncSession],
    mock_resend: MockResendServer,
    mock_imap: MockImapServer,
) -> None:
    """Tests Resend outbox send, IMAP reply confirmation, bounce suppression, and /ready probe."""
    job = _make_job(
        state=JobState.SENDING,
        channel="resend_email",
        recipient_email="recruiter@acme.com",
        approved_at=datetime.now(UTC),
    )
    async with session_factory() as session, session.begin():
        session.add(job)

    imap_listener = AsyncImapListener(
        host="127.0.0.1",
        port=mock_imap.port,
        user="apply@apply.yourdomain.com",
        password="pw",
        use_ssl=False,
    )
    outbox = ResendOutbox(
        session_factory=session_factory,
        api_key="re_test_123",
        from_email="apply@apply.yourdomain.com",
        base_url=mock_resend.base_url,
        imap_reconciler=imap_listener,
    )

    result = await outbox.dispatch(
        job_id=job.job_id,
        recipient_email="recruiter@acme.com",
        subject="Application: Senior Backend Engineer",
        text_body="Attached resume.",
    )
    assert result.outcome == "sent"
    assert result.resend_email_id is not None

    # Simulate recruiter reply in IMAP INBOX -> poll_confirmations promotes to CONFIRMED
    msg_id = build_message_id(job.job_id, "apply.yourdomain.com")
    mock_resend.state.inbox_replies.append({"in_reply_to": msg_id})

    async with session_factory() as session, session.begin():
        confirmed = await imap_listener.poll_confirmations(session)
    assert confirmed == 1

    async with session_factory() as session:
        refreshed = await session.get(JobRow, job.job_id)
    assert refreshed is not None and refreshed.state == JobState.CONFIRMED.value

    # Test signed Resend bounce webhook + health/ready endpoints
    raw_secret = b"webhook_secret_key_for_tests_32b"
    secret = f"whsec_{base64.b64encode(raw_secret).decode('ascii')}"
    settings = Settings(
        DATABASE_URL=str(session_factory.kw["bind"].url.render_as_string(hide_password=False)),
        RESEND_WEBHOOK_SECRET=secret,
        ENVIRONMENT="test",
    )
    app = create_app(settings=settings, session_factory=session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/healthz")).status_code == 200
        ready_resp = await client.get("/ready")
        assert ready_resp.status_code == 200
        assert ready_resp.json()["postgres_ok"] is True

        bounce_payload = json.dumps(
            {
                "type": "email.bounced",
                "data": {
                    "email_id": result.resend_email_id,
                    "to": ["bounced@acme.com"],
                    "bounce": {"type": "hard_bounce", "message": "550 User unknown"},
                },
            }
        ).encode("utf-8")
        now_ts = str(int(time.time()))
        sig_b64 = base64.b64encode(
            hmac.new(
                raw_secret,
                f"svix_1.{now_ts}.{bounce_payload.decode('utf-8')}".encode(),
                hashlib.sha256,
            ).digest()
        ).decode("ascii")

        wh_resp = await client.post(
            "/v1/webhooks/resend",
            content=bounce_payload,
            headers={
                "svix-id": "svix_1",
                "svix-timestamp": now_ts,
                "svix-signature": f"v1,{sig_b64}",
                "Content-Type": "application/json",
            },
        )
        assert wh_resp.status_code == 200
        assert wh_resp.json() == {"received": True}

    # Verify bounced@acme.com is suppressed on subsequent dispatch
    suppressed_job = _make_job(
        state=JobState.SENDING,
        channel="resend_email",
        recipient_email="bounced@acme.com",
        approved_at=datetime.now(UTC),
        employer_entity="other.com",
    )
    async with session_factory() as session, session.begin():
        session.add(suppressed_job)

    sup_res = await outbox.dispatch(
        job_id=suppressed_job.job_id,
        recipient_email="bounced@acme.com",
        subject="Test",
        text_body="Test",
    )
    assert sup_res.outcome == "suppressed"

    async with session_factory() as session:
        sup_row = (
            await session.execute(
                select(BounceSuppressionRow).where(
                    BounceSuppressionRow.recipient_email == "bounced@acme.com"
                )
            )
        ).scalar_one_or_none()
        pg_ok = await check_postgres_health(session_factory)
        wal_status = await check_wal_archiving_health(session_factory, allow_disabled=True)
    assert sup_row is not None
    assert pg_ok is True
    assert wal_status.ok is True


async def test_retry_or_fail_escalates_after_max_retries(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Jobs transition to FAILED after 3 retries."""
    job = _make_job(state=JobState.DISCOVERED)
    async with session_factory() as session, session.begin():
        session.add(job)

    for expected_count in (1, 2, 3):
        async with session_factory() as session, session.begin():
            row = await retry_or_fail_job(session, job.job_id, max_retries=3)
            assert row.state == JobState.RETRY.value
            assert row.retry_count == expected_count

    async with session_factory() as session, session.begin():
        row = await retry_or_fail_job(session, job.job_id, max_retries=3)
        assert row.state == JobState.FAILED.value
