"""Connector health, empty-yield alerting, and pre-filter recall telemetry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from src.core.logging import get_logger
from src.core.metrics import CONNECTOR_YIELD_TOTAL

logger = get_logger(__name__)

ConnectorFetchStatus = Literal[
    "ok",
    "empty",
    "http_error",
    "parse_error",
    "robots_blocked",
    "throttled",
    "cache_hit",
]


@dataclass
class _ConnectorStats:
    requests_total: int = 0
    errors_total: int = 0
    empty_runs_total: int = 0
    consecutive_empty_runs: int = 0
    yielded_total: int = 0
    unique_yielded_total: int = 0
    latency_ms_sum: float = 0.0
    prefilter_passed_total: int = 0
    prefilter_evaluated_total: int = 0


class ConnectorHealthMonitor:
    """Tracks per-connector latency, error rate, empty-yield alerts, and recall."""

    def __init__(self, *, empty_alert_threshold: int = 3) -> None:
        self._empty_alert_threshold = max(1, empty_alert_threshold)
        self._stats: dict[str, _ConnectorStats] = {}

    def record_fetch(
        self,
        connector: str,
        *,
        status: ConnectorFetchStatus,
        yielded: int = 0,
        unique_yielded: int = 0,
        latency_ms: float = 0.0,
        prefilter_passed: int = 0,
        prefilter_total: int = 0,
    ) -> None:
        """Record a connector poll/fetch outcome and update Prometheus counters."""
        stats = self._stats.setdefault(connector, _ConnectorStats())
        stats.requests_total += 1
        stats.latency_ms_sum += max(0.0, latency_ms)
        stats.yielded_total += max(0, yielded)
        stats.unique_yielded_total += max(0, unique_yielded)
        stats.prefilter_passed_total += max(0, prefilter_passed)
        stats.prefilter_evaluated_total += max(0, prefilter_total)

        if status in {"http_error", "parse_error", "robots_blocked"}:
            stats.errors_total += 1
            stats.consecutive_empty_runs += 1
        elif status == "empty" or (status in {"ok", "cache_hit"} and yielded == 0):
            stats.empty_runs_total += 1
            stats.consecutive_empty_runs += 1
        elif status == "throttled":
            pass
        else:
            stats.consecutive_empty_runs = 0

        CONNECTOR_YIELD_TOTAL.labels(connector=connector, status=status).inc()
        if unique_yielded > 0:
            CONNECTOR_YIELD_TOTAL.labels(connector=connector, status="unique_lead").inc(
                unique_yielded
            )

        if stats.consecutive_empty_runs >= self._empty_alert_threshold:
            logger.warning(
                "connector_consecutive_empty_yield",
                connector=connector,
                consecutive_empty_runs=stats.consecutive_empty_runs,
                status=status,
                stage="ingestion_health",
            )

    def get_connector_metrics(self, connector: str) -> dict[str, float | int]:
        """Return health & recall metrics for one connector."""
        stats = self._stats.get(connector, _ConnectorStats())
        reqs = stats.requests_total
        avg_latency = round(stats.latency_ms_sum / reqs, 3) if reqs > 0 else 0.0
        error_rate = round(stats.errors_total / reqs, 4) if reqs > 0 else 0.0
        recall = (
            round(stats.prefilter_passed_total / stats.prefilter_evaluated_total, 4)
            if stats.prefilter_evaluated_total > 0
            else 0.0
        )
        return {
            "requests_total": stats.requests_total,
            "errors_total": stats.errors_total,
            "error_rate": error_rate,
            "empty_runs_total": stats.empty_runs_total,
            "consecutive_empty_runs": stats.consecutive_empty_runs,
            "empty_yield_alert": int(stats.consecutive_empty_runs >= self._empty_alert_threshold),
            "yielded_total": stats.yielded_total,
            "unique_yielded_total": stats.unique_yielded_total,
            "avg_latency_ms": avg_latency,
            "prefilter_recall_rate": recall,
        }

    def summary(self) -> dict[str, dict[str, float | int]]:
        """Return `ObservabilitySummary.connector_health`-compatible mapping."""
        return {
            connector: self.get_connector_metrics(connector)
            for connector in sorted(self._stats.keys())
        }
