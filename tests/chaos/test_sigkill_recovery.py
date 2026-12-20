"""Real subprocess SIGKILL chaos tests for Postgres queue and Resend outbox."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.db import AppliedLedgerRow, EmailOutboxRow, JobRow
from src.core.schemas.domain import JobState
from src.execution.imap_listener import AsyncImapListener
from src.intelligence.dedup import compute_content_hash
from src.queue.reaper import reap_expired_leases
from tests.doubles.email_double import MockImapServer, MockResendServer
from tests.doubles.mock_ats import MockAtsServer

pytestmark = pytest.mark.chaos

_WORKER_SCRIPT = """
import asyncio
import sys
from uuid import UUID
from src.core.config import Settings
from src.core.db import create_db_engine, create_session_factory
from src.execution.resend_outbox import ResendOutbox

async def main() -> None:
    db_url = sys.argv[1]
    resend_url = sys.argv[2]
    job_id = UUID(sys.argv[3])
    mode = sys.argv[4]

    engine = create_db_engine(Settings(DATABASE_URL=db_url, ENVIRONMENT="test"))
    sf = create_session_factory(engine)
    outbox = ResendOutbox(
        session_factory=sf,
        api_key="re_chaos_test",
        from_email="apply@apply.yourdomain.com",
        base_url=resend_url,
    )
    if mode == "mid_resend":
        await outbox.dispatch(
            job_id=job_id,
            recipient_email="chaos@acme.com",
            subject="Chaos Test",
            text_body="Testing SIGKILL mid-dispatch",
        )
    elif mode == "mid_db_tx":
        from src.queue.worker import claim_jobs
        from src.core.schemas.domain import JobState
        async with sf() as session, session.begin():
            claimed = await claim_jobs(
                session, states=[JobState.DISCOVERED], lease_owner="chaos-worker"
            )
            if not any(
                row.job_id == job_id
                and row.lease_owner == "chaos-worker"
                and row.lease_expires_at is not None
                for row in claimed
            ):
                raise RuntimeError(f"Expected to claim {job_id}, got {len(claimed)} rows")
            print("CLAIMED_HOLDING_TX", flush=True)
            await asyncio.sleep(30)
    elif mode == "mid_playwright_submit":
        from src.execution.ats_rpc_client import AtsRpcClient
        rpc = AtsRpcClient(settings=Settings(DATABASE_URL=db_url, ENVIRONMENT="test"), base_url=resend_url)
        await rpc.submit_application(
            sf,
            job_id=job_id,
            ats_platform="greenhouse",
            target_url=f"https://boards.greenhouse.io/acme/jobs/{job_id}",
            pdf_path="resumes/chaos.pdf",
            screening_answers={"full_name": "Ada"},
            auto_submit=False,
        )

asyncio.run(main())
"""


async def test_sigkill_mid_resend_dispatch_zero_duplicates_zero_drops(
    session_factory: async_sessionmaker[AsyncSession],
    test_database_url: str,
    mock_resend: MockResendServer,
    mock_imap: MockImapServer,
) -> None:
    """Kill worker mid-Resend HTTP response; reaper + IMAP recovery produces 1 send and 0 drops."""
    job_id = uuid4()
    now = datetime.now(UTC)
    desc = f"Chaos test job {job_id}"
    async with session_factory() as session, session.begin():
        session.add(
            JobRow(
                job_id=job_id,
                source_tier="tier_a",
                connector="greenhouse",
                canonical_url=f"https://boards.greenhouse.io/acme/jobs/{job_id}",
                ats_req_id=f"REQ-CHAOS-{job_id.hex[:6]}",
                content_hash=compute_content_hash(desc),
                company_name="Acme Chaos",
                employer_entity="acmechaos.com",
                role_title="Backend Engineer",
                normalized_role_title="backend engineer",
                raw_description_sanitized=desc,
                state=JobState.SENDING.value,
                channel="resend_email",
                recipient_email="chaos@acme.com",
                approved_at=now,
                lease_expires_at=now + timedelta(seconds=60),
                lease_owner="chaos-worker",
                state_entered_at=now,
                trace_id=f"trace-{job_id}",
                discovered_at=now,
                updated_at=now,
            )
        )

    # Mock Resend receives & records the email, then delays response so we can kill the worker mid-flight.
    mock_resend.state.response_delay_seconds = 3.0
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _WORKER_SCRIPT,
            test_database_url,
            mock_resend.base_url,
            str(job_id),
            "mid_resend",
        ],
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert mock_resend.state.on_request_received.wait(timeout=10.0)
        proc.kill()
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # Reset delay and age the lease so the reaper claims it.
    mock_resend.state.response_delay_seconds = 0.0
    async with session_factory() as session, session.begin():
        row = await session.get(JobRow, job_id)
        assert row is not None
        assert row.state == JobState.SENDING.value
        row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=10)

    imap_listener = AsyncImapListener(
        host="127.0.0.1",
        port=mock_imap.port,
        user="apply@apply.yourdomain.com",
        password="pw",
        use_ssl=False,
    )
    async with session_factory() as session, session.begin():
        reap_summary = await reap_expired_leases(session, imap_reconciler=imap_listener)

    assert reap_summary["sending_reconciled"] == 1
    assert len(mock_resend.state.sent_emails) == 1

    async with session_factory() as session:
        refreshed = await session.get(JobRow, job_id)
        outbox = (
            await session.execute(select(EmailOutboxRow).where(EmailOutboxRow.job_id == job_id))
        ).scalar_one()
        ledger = (
            await session.execute(select(AppliedLedgerRow).where(AppliedLedgerRow.job_id == job_id))
        ).scalar_one()

    assert refreshed is not None and refreshed.state == JobState.SUBMITTED.value
    assert outbox.status == "SENT"
    assert ledger.job_id == job_id


async def test_sigkill_mid_db_transaction_rolls_back_cleanly(
    session_factory: async_sessionmaker[AsyncSession],
    test_database_url: str,
    mock_resend: MockResendServer,
) -> None:
    """Kill worker while holding an uncommitted claim transaction; job remains claimable."""
    job_id = uuid4()
    now = datetime.now(UTC)
    desc = f"Chaos DB tx job {job_id}"
    async with session_factory() as session, session.begin():
        session.add(
            JobRow(
                job_id=job_id,
                source_tier="tier_a",
                connector="greenhouse",
                canonical_url=f"https://boards.greenhouse.io/acme/jobs/{job_id}",
                content_hash=compute_content_hash(desc),
                company_name="Acme DB Chaos",
                employer_entity="acmedbchaos.com",
                role_title="Platform Engineer",
                normalized_role_title="platform engineer",
                raw_description_sanitized=desc,
                state=JobState.DISCOVERED.value,
                state_entered_at=now,
                trace_id=f"trace-{job_id}",
                discovered_at=now,
                updated_at=now,
            )
        )

    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _WORKER_SCRIPT,
            test_database_url,
            mock_resend.base_url,
            str(job_id),
            "mid_db_tx",
        ],
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        seen_claimed = False
        for raw_line in proc.stdout:
            if raw_line.strip() == "CLAIMED_HOLDING_TX":
                seen_claimed = True
                break
        assert seen_claimed, "Worker did not emit CLAIMED_HOLDING_TX before exiting"
        proc.kill()
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # Verify the dead worker's row lock is released and another worker can claim the job.
    from src.queue.worker import claim_jobs

    claimed_row: JobRow | None = None
    pre_claim_snapshot: tuple[str, str | None, datetime | None] | None = None
    for _ in range(20):
        async with session_factory() as session, session.begin():
            pre_row = await session.get(JobRow, job_id)
            if pre_row is not None:
                pre_claim_snapshot = (pre_row.state, pre_row.lease_owner, pre_row.lease_expires_at)
                session.expunge(pre_row)
            claimed = await claim_jobs(
                session,
                states=[JobState.DISCOVERED],
                lease_owner="recovery-worker",
                batch_size=10,
            )
            for row in claimed:
                if row.job_id == job_id:
                    claimed_row = row
                    break
        if claimed_row is not None:
            break
        await asyncio.sleep(0.05)

    assert pre_claim_snapshot is not None
    assert pre_claim_snapshot == (JobState.DISCOVERED.value, None, None)
    assert claimed_row is not None
    assert claimed_row.lease_owner == "recovery-worker"


async def test_sigkill_mid_playwright_submit_routes_to_submit_unknown_zero_duplicates(
    session_factory: async_sessionmaker[AsyncSession],
    test_database_url: str,
) -> None:
    """Kill worker mid-Playwright RPC; reaper routes expired SUBMITTING lease to SUBMIT_UNKNOWN."""
    mock_ats = MockAtsServer()
    mock_ats.start()
    try:
        job_id = uuid4()
        now = datetime.now(UTC)
        desc = f"Chaos Playwright job {job_id}"
        async with session_factory() as session, session.begin():
            session.add(
                JobRow(
                    job_id=job_id,
                    source_tier="tier_a",
                    connector="greenhouse",
                    canonical_url=f"https://boards.greenhouse.io/acme/jobs/{job_id}",
                    ats_req_id=f"REQ-PW-{job_id.hex[:6]}",
                    content_hash=compute_content_hash(desc),
                    company_name="Acme Chaos PW",
                    employer_entity="acmechaospw.com",
                    role_title="Backend Engineer",
                    normalized_role_title="backend engineer",
                    raw_description_sanitized=desc,
                    state=JobState.VERIFIED.value,
                    channel="playwright_ats",
                    approved_at=now,
                    pdf_path="resumes/chaos.pdf",
                    lease_expires_at=now + timedelta(seconds=60),
                    lease_owner="chaos-worker",
                    state_entered_at=now,
                    trace_id=f"trace-{job_id}",
                    discovered_at=now,
                    updated_at=now,
                )
            )

        mock_ats.state.response_delay_seconds = 3.0
        repo_root = Path(__file__).resolve().parents[2]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(repo_root)

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _WORKER_SCRIPT,
                test_database_url,
                mock_ats.base_url,
                str(job_id),
                "mid_playwright_submit",
            ],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert mock_ats.state.on_request_received.wait(timeout=10.0)
            proc.kill()
            proc.wait(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

        async with session_factory() as session, session.begin():
            job_mid = await session.get(JobRow, job_id)
            assert job_mid is not None
            assert job_mid.state == JobState.SUBMITTING.value

        async with session_factory() as session, session.begin():
            counts = await reap_expired_leases(
                session,
                now=datetime.now(UTC) + timedelta(minutes=10),
            )
        assert counts["submit_unknown"] >= 1

        async with session_factory() as session:
            job_after = await session.get(JobRow, job_id)
            ledger_rows = (
                (
                    await session.execute(
                        select(AppliedLedgerRow).where(AppliedLedgerRow.job_id == job_id)
                    )
                )
                .scalars()
                .all()
            )
        assert job_after is not None
        assert job_after.state == JobState.SUBMIT_UNKNOWN.value
        assert job_after.lease_expires_at is None
        assert len(ledger_rows) == 0
    finally:
        mock_ats.stop()
