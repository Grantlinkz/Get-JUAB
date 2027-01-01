"""Unit tests for monthly FX drift alert evaluation (never auto-mutates prices)."""

from __future__ import annotations

from src.billing.fx_drift import evaluate_fx_drift


def test_fx_drift_within_threshold_returns_none() -> None:
    # Target = round_nicely(5.00 * 0.40 * 1500, NGN) = 3000.0; active = 3200 (+6.7%)
    alert = evaluate_fx_drift(
        plan="flexible",
        currency="NGN",
        ppp_tier="tier_3",
        base_usd=5.00,
        ppp_multiplier=0.40,
        active_local_amount=3200.0,
        fx_rate=1500.0,
        threshold=0.15,
    )
    assert alert is None


def test_fx_drift_exceeding_threshold_returns_alert() -> None:
    # Target = round_nicely(5.00 * 0.40 * 2000, NGN) = 4000.0; active = 3000 (-25%)
    alert = evaluate_fx_drift(
        plan="flexible",
        currency="NGN",
        ppp_tier="tier_3",
        base_usd=5.00,
        ppp_multiplier=0.40,
        active_local_amount=3000.0,
        fx_rate=2000.0,
        threshold=0.15,
    )
    assert alert is not None
    assert alert.currency == "NGN"
    assert alert.target_local_amount == 4000.0
    assert alert.drift_pct == -0.25
    msg = alert.format_message()
    assert "FX drift: NGN flexible (tier_3)" in msg
    assert "-25.0%" in msg


def test_fx_drift_skips_usd() -> None:
    assert (
        evaluate_fx_drift(
            plan="managed",
            currency="USD",
            ppp_tier="tier_1",
            base_usd=20.00,
            ppp_multiplier=1.00,
            active_local_amount=10.00,
            fx_rate=1.0,
        )
        is None
    )
