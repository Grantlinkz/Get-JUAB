"""PostgreSQL `FOR UPDATE SKIP LOCKED` lease worker and `LISTEN/NOTIFY` dispatcher."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.db import JobRow
from src.core.logging import get_logger
from src.core.schemas.domain import JobState
from src.queue.state_machine import transition_job_state

logger = get_logger(__name__)

JOB_EVENTS_CHANNEL = "juab_job_events"


async def notify_job_event(session: AsyncSession, payload: str = "wake") -> None:
    """Emit an advisory `pg_notify` on `juab_job_events` inside the current transaction."""
    await session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": JOB_EVENTS_CHANNEL, "payload": payload},
    )


async def claim_jobs(
    session: AsyncSession,
    *,
    states: Sequence[JobState],
    lease_owner: str,
    lease_seconds: int = 60,
    batch_size: int = 10,
    now: datetime | None = None,
) -> list[JobRow]:
    """Atomically claim available jobs using `FOR UPDATE SKIP LOCKED` and set `lease_expires_at`."""
    reference = now or datetime.now(UTC)
    lease_expires_at = reference + timedelta(seconds=lease_seconds)
    state_values = [s.value for s in states]

    sql = text(
        """
        WITH claimable AS (
            SELECT job_id
            FROM jobs
            WHERE state = ANY(:states)
              AND (lease_expires_at IS NULL OR lease_expires_at < :now)
              AND (next_retry_at IS NULL OR next_retry_at <= :now)
            ORDER BY discovered_at ASC
            FOR UPDATE SKIP LOCKED
            LIMIT :batch_size
        )
        UPDATE jobs AS j
        SET lease_expires_at = :lease_expires_at,
            lease_owner = :lease_owner,
            updated_at = :now
        FROM claimable
        WHERE j.job_id = claimable.job_id
        RETURNING j.job_id
        """
    )
    res = await session.execute(
        sql,
        {
            "states": state_values,
            "now": reference,
            "batch_size": batch_size,
            "lease_expires_at": lease_expires_at,
            "lease_owner": lease_owner,
        },
    )
    claimed_ids: list[UUID] = list(res.scalars().all())
    if not claimed_ids:
        return []

    from sqlalchemy import select

    jobs_res = await session.execute(select(JobRow).where(JobRow.job_id.in_(claimed_ids)))
    claimed = list(jobs_res.scalars().all())
    logger.info(
        "jobs_claimed",
        count=len(claimed),
        lease_owner=lease_owner,
        stage="queue_claim",
    )
    return claimed


def _asyncpg_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)


class LeaseWorker:
    """AsyncIO worker combining `LISTEN/NOTIFY` wakeups with bounded fallback polling."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        database_url: str,
        worker_id: str,
        claim_states: Sequence[JobState],
        handler: Callable[[JobRow], Awaitable[None]],
        lease_seconds: int = 60,
        batch_size: int = 5,
        fallback_poll_seconds: float = 10.0,
    ) -> None:
        self._session_factory = session_factory
        self._database_url = database_url
        self._worker_id = worker_id
        self._claim_states = list(claim_states)
        self._handler = handler
        self._lease_seconds = lease_seconds
        self._batch_size = batch_size
        self._fallback_poll_seconds = fallback_poll_seconds
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._active_tasks: set[asyncio.Task[None]] = set()

    def stop(self) -> None:
        """Signal the worker to stop claiming new leases and drain active tasks."""
        self._stop_event.set()
        self._wake_event.set()

    async def drain(self, timeout_seconds: float = 30.0) -> None:
        """Stop claiming and wait up to `timeout_seconds` for in-flight tasks."""
        self.stop()
        if self._active_tasks:
            _, pending = await asyncio.wait(list(self._active_tasks), timeout=timeout_seconds)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def run_once(self) -> int:
        """Claim one batch of jobs and execute each handler as a tracked active task."""
        if self._stop_event.is_set():
            return 0
        self._wake_event.clear()
        async with self._session_factory() as session, session.begin():
            jobs = await claim_jobs(
                session,
                states=self._claim_states,
                lease_owner=self._worker_id,
                lease_seconds=self._lease_seconds,
                batch_size=self._batch_size,
            )
        if not jobs:
            return 0

        async def _run_job(target: JobRow) -> None:
            try:
                await self._handler(target)
            except asyncio.CancelledError:
                try:
                    async with self._session_factory() as rel_session, rel_session.begin():
                        row = (
                            await rel_session.execute(
                                select(JobRow)
                                .where(JobRow.job_id == target.job_id)
                                .with_for_update()
                            )
                        ).scalar_one_or_none()
                        if (
                            row is not None
                            and row.lease_owner == self._worker_id
                            and row.state
                            not in (
                                JobState.SUBMITTING.value,
                                JobState.SENDING.value,
                            )
                        ):
                            row.lease_owner = None
                            row.lease_expires_at = None
                            row.updated_at = datetime.now(UTC)
                except Exception as rel_exc:
                    logger.warning(
                        "lease_release_on_cancel_failed",
                        job_id=str(target.job_id),
                        error_type=type(rel_exc).__name__,
                        stage="queue_drain",
                    )
                raise

        batch_tasks: list[asyncio.Task[None]] = []
        for job in jobs:
            task: asyncio.Task[None] = asyncio.create_task(_run_job(job))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            batch_tasks.append(task)
        await asyncio.gather(*batch_tasks, return_exceptions=True)
        return len(jobs)

    async def run(self) -> None:
        """Run the `LISTEN/NOTIFY` + fallback polling loop until `stop()` is called."""
        listener_task = asyncio.create_task(self._listen_loop())
        try:
            while not self._stop_event.is_set():
                processed = await self.run_once()
                if processed > 0 and not self._stop_event.is_set():
                    continue
                if self._stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=self._fallback_poll_seconds,
                    )
                except TimeoutError:
                    continue
        finally:
            listener_task.cancel()
            await asyncio.gather(listener_task, return_exceptions=True)

    async def _listen_loop(self) -> None:
        dsn = _asyncpg_dsn(self._database_url)
        while not self._stop_event.is_set():
            conn: asyncpg.Connection | None = None
            try:
                conn = await asyncpg.connect(dsn)

                def _on_notify(*_args: Any) -> None:
                    self._wake_event.set()

                await conn.add_listener(JOB_EVENTS_CHANNEL, _on_notify)
                while not self._stop_event.is_set():
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("listen_connection_retrying", error=str(exc), stage="queue_listen")
                await asyncio.sleep(2.0)
            finally:
                if conn is not None:
                    await conn.close()


class DrainCoordinator:
    """Coordinates graceful 30s SIGTERM drain and marks uncompleted `SUBMITTING` jobs `SUBMIT_UNKNOWN`."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        workers: Sequence[LeaseWorker] = (),
        timeout_seconds: float = 30.0,
        on_drain_start: Callable[[], None] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._workers = list(workers)
        self._timeout_seconds = timeout_seconds
        self._on_drain_start = on_drain_start
        self._draining = False

    def register_worker(self, worker: LeaseWorker) -> None:
        """Register a `LeaseWorker` to be stopped and drained on shutdown."""
        self._workers.append(worker)

    async def drain(self) -> int:
        """Execute 4-step graceful drain and return count of jobs marked `SUBMIT_UNKNOWN`."""
        self._draining = True
        if self._on_drain_start is not None:
            self._on_drain_start()

        for worker in self._workers:
            worker.stop()

        deadline = time.monotonic() + self._timeout_seconds
        for worker in self._workers:
            remaining = max(0.1, deadline - time.monotonic())
            await worker.drain(timeout_seconds=remaining)

        marked_unknown = 0
        async with self._session_factory() as session, session.begin():
            submitting_ids = list(
                (
                    await session.execute(
                        select(JobRow.job_id).where(JobRow.state == JobState.SUBMITTING.value)
                    )
                )
                .scalars()
                .all()
            )
            for job_id in submitting_ids:
                await transition_job_state(
                    session,
                    job_id,
                    JobState.SUBMIT_UNKNOWN,
                    stage="sigterm_drain",
                    clear_lease=True,
                )
                marked_unknown += 1

        if marked_unknown:
            logger.warning(
                "sigterm_drain_marked_submit_unknown",
                count=marked_unknown,
                stage="sigterm_drain",
            )
        return marked_unknown
