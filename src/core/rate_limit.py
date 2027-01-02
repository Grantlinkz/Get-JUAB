"""Lightweight rate limiters and Postgres-backed Playwright burst/daily cap helpers."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import SpendLedgerRow


class SlidingWindowRateLimiter:
    """Thread/task-safe sliding-window rate limiter keyed by `(scope, identifier)`."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    @property
    def max_requests(self) -> int:
        return self._max_requests

    @property
    def window_seconds(self) -> float:
        return self._window_seconds

    async def allow(self, key: str, *, now: float | None = None) -> bool:
        """Return `True` and record hit if under limit; `False` if rate-limited."""
        current = time.monotonic() if now is None else now
        cutoff = current - self._window_seconds
        async with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self._max_requests:
                return False
            bucket.append(current)
            return True

    def reset(self) -> None:
        """Clear all buckets (primarily for tests)."""
        self._buckets.clear()


def build_playwright_submit_burst_limiter(
    settings: Settings | None = None,
) -> SlidingWindowRateLimiter:
    """Build a `SlidingWindowRateLimiter` driven by `PLAYWRIGHT_BURST_*` settings."""
    cfg = settings or get_settings()
    return SlidingWindowRateLimiter(
        max_requests=cfg.PLAYWRIGHT_BURST_MAX_SUBMITS,
        window_seconds=float(cfg.PLAYWRIGHT_BURST_WINDOW_SECONDS),
    )


async def check_playwright_burst_limit_pg(
    session: AsyncSession,
    *,
    user_id: UUID,
    max_submits: int,
    window_seconds: int,
    now: datetime | None = None,
) -> tuple[bool, datetime | None]:
    """Check per-tenant Playwright submit burst limit against `spend_ledger.recorded_at`.

    Uses the authoritative `spend_ledger` timestamp (never `JobRow.updated_at`).
    Returns `(allowed, retry_after_utc)`.
    """
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=window_seconds)
    stmt = (
        select(SpendLedgerRow.recorded_at)
        .where(
            SpendLedgerRow.user_id == user_id,
            SpendLedgerRow.service == "playwright_serverless",
            SpendLedgerRow.stage == "playwright_submit",
            SpendLedgerRow.status != "released",
            SpendLedgerRow.recorded_at >= cutoff,
        )
        .order_by(SpendLedgerRow.recorded_at.asc())
    )
    timestamps = list((await session.execute(stmt)).scalars().all())
    if len(timestamps) < max_submits:
        return True, None
    oldest = timestamps[0]
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)
    retry_after = oldest + timedelta(seconds=window_seconds)
    if retry_after <= current:
        retry_after = current + timedelta(seconds=1)
    return False, retry_after


async def count_daily_playwright_attempts_pg(
    session: AsyncSession,
    *,
    user_id: UUID,
    now: datetime | None = None,
) -> int:
    """Count today's (UTC) non-released `playwright_serverless` submit attempts for `user_id`."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = select(func.count(SpendLedgerRow.spend_id)).where(
        SpendLedgerRow.user_id == user_id,
        SpendLedgerRow.service == "playwright_serverless",
        SpendLedgerRow.stage == "playwright_submit",
        SpendLedgerRow.status != "released",
        SpendLedgerRow.recorded_at >= day_start,
    )
    return int((await session.execute(stmt)).scalar_one() or 0)


api_key_verify_limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0)
billing_checkout_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60.0)
playwright_submit_burst_limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=600.0)
