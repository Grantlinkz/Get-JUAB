"""Unit tests for arithmetically aware numeric-consistency validator."""

from __future__ import annotations

from src.intelligence.numeric_validator import validate_numeric_consistency


def test_numeric_validator_unit_conversions_and_scale_suffixes() -> None:
    src = "Processed 120000 daily events across 4 GB RAM nodes in 1.5 s."
    assert validate_numeric_consistency(src, "Processed 120k daily events.").passed is True
    assert validate_numeric_consistency(src, "Processed 100k daily events.").passed is True
    assert validate_numeric_consistency(src, "Processed 150k daily events.").passed is False
    assert validate_numeric_consistency(src, "Ran on 4096 MB RAM nodes.").passed is True
    assert validate_numeric_consistency(src, "Ran on 8192 MB RAM nodes.").passed is False
    assert validate_numeric_consistency(src, "Completed in 1500 ms.").passed is True


def test_numeric_validator_latency_polarity_rules() -> None:
    src = "Reduced p99 webhook latency by 42% from 380 ms to 220 ms."
    # Valid: same or less aggressive target
    assert (
        validate_numeric_consistency(src, "Reduced webhook latency by 42% to 220 ms.").passed
        is True
    )
    assert validate_numeric_consistency(src, "Reduced webhook latency to 250 ms.").passed is True
    # Invalid: narrower/faster latency target than source
    res_fast = validate_numeric_consistency(src, "Reduced webhook latency to 150 ms.")
    assert res_fast.passed is False
    assert res_fast.suggested_verdict == "EXAGGERATED"
    # Invalid: inflated starting latency or percentage
    assert (
        validate_numeric_consistency(src, "Reduced latency from 500 ms to 220 ms.").passed is False
    )
    assert validate_numeric_consistency(src, "Reduced latency by 95%.").passed is False


def test_numeric_validator_rejects_invented_metrics_and_ignores_tech_tokens() -> None:
    src = "Built PostgreSQL 16 services with p99 monitoring and C++20 extensions."
    assert (
        validate_numeric_consistency(
            src, "Built PostgreSQL 16 services with p99 monitoring."
        ).passed
        is True
    )
    assert (
        validate_numeric_consistency(src, "Built C++20 and PostgreSQL 16 services.").passed is True
    )
    # Invented percentage absent from source
    res_pct = validate_numeric_consistency(src, "Improved throughput by 35%.")
    assert res_pct.passed is False
    assert res_pct.suggested_verdict == "EXAGGERATED"

    src_no_nums = "Built Python REST APIs for fintech."
    res_no_nums = validate_numeric_consistency(src_no_nums, "Served 10000 users.")
    assert res_no_nums.passed is False
    assert res_no_nums.suggested_verdict == "UNSUPPORTED"


def test_numeric_validator_metric_and_bound_matching_and_billion_disambiguation() -> None:
    # Cross-metric mismatch must be rejected
    assert (
        validate_numeric_consistency("Processed 120000 daily events.", "Served 4 teams.").passed
        is False
    )
    # Source target must not be used as rewrite baseline ("from")
    assert (
        validate_numeric_consistency(
            "Reduced latency to 220 ms.", "Reduced latency from 220 ms to 220 ms."
        ).passed
        is False
    )
    # 2B must be treated as 2 billion count, not 2 bytes; 5 services must not match 5 s
    assert (
        validate_numeric_consistency(
            "Processed 2B events across 5 services in 1.5 s on 4096 MB nodes.",
            "Processed 2000000000 events across 5 services in 1500 ms on 4 GB nodes.",
        ).passed
        is True
    )
    # Equivalent metric nouns (customers <-> clients) pass numeric check for NLI adjudication
    assert (
        validate_numeric_consistency(
            "Served 100 customers.",
            "Served 100 clients.",
        ).passed
        is True
    )
