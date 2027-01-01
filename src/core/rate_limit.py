"""Lightweight in-memory async sliding-window rate limiter for sensitive endpoints."""

from __future__ import annotations

import asyncio
import time
from collections import deque


class SlidingWindowRateLimiter:
    """Thread/task-safe sliding-window rate limiter keyed by `(scope, identifier)`."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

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


api_key_verify_limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0)
billing_checkout_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60.0)
playwright_submit_burst_limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=600.0)
