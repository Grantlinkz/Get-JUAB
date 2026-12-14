"""Prometheus observability counters and histograms for Get JUAB."""

from __future__ import annotations

from prometheus_client import Counter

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
