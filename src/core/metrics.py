"""Prometheus observability counters, gauges, and histograms for Get JUAB."""

from __future__ import annotations

from collections.abc import Mapping

from prometheus_client import Counter, Gauge, Histogram

from src.core.schemas.domain import JobState

JOBS_STATE_TOTAL = Gauge(
    "juab_jobs_state_total",
    "Pipeline funnel counts across all 21 states.",
    labelnames=("state",),
)

HUMAN_REVIEW_DWELL_SECONDS = Histogram(
    "juab_human_review_dwell_seconds",
    "Human-in-the-loop review latency in seconds (flags < 10s rubber-stamping).",
    buckets=(1.0, 3.0, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0, 600.0),
)

LLM_SPEND_USD_TOTAL = Counter(
    "juab_llm_spend_usd_total",
    "Total LLM and external service spend in USD partitioned by route and stage.",
    labelnames=("route", "stage"),
)

NLI_GATEKEEPER_OUTCOMES_TOTAL = Counter(
    "juab_nli_gatekeeper_outcomes_total",
    "Dual Gatekeeper outcomes partitioned by verdict.",
    labelnames=("verdict",),
)

GEO_GATE_OUTCOMES_TOTAL = Counter(
    "juab_geo_gate_outcomes_total",
    "Calibrated Geo-Gate routing outcomes partitioned by verdict.",
    labelnames=("verdict",),
)

CONNECTOR_YIELD_TOTAL = Counter(
    "juab_connector_yield_total",
    "Tier A/B connector health, errors, and unique-lead yield.",
    labelnames=("connector", "status"),
)

CHANNEL_RESOLVER_OUTCOMES_TOTAL = Counter(
    "juab_channel_resolver_outcomes_total",
    "Pre-NO_CHANNEL ChannelResolver resolution outcomes.",
    labelnames=("outcome",),
)


def refresh_jobs_state_metrics(counts: Mapping[str, int]) -> None:
    """Update `juab_jobs_state_total{state}` across all 21 states."""
    for state in JobState:
        JOBS_STATE_TOTAL.labels(state=state.value).set(float(counts.get(state.value, 0)))
