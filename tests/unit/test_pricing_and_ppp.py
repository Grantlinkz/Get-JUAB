"""Unit tests for 3-tier PPP pricing, 3-signal verification, quota scaling, and email canonicalization."""

from __future__ import annotations

import hashlib
import hmac

from src.billing.pricing import (
    canonicalize_email_for_quota,
    compute_daily_playwright_limit,
    compute_managed_monthly_app_quota,
    get_ppp_tier,
    round_nicely,
    verify_ppp_eligibility,
)
from src.core.config import Settings
from src.interfaces.billing import verify_paddle_signature, verify_paystack_signature


def test_ppp_tier_resolution_and_nice_rounding() -> None:
    assert get_ppp_tier("US") == "tier_1"
    assert get_ppp_tier("BR") == "tier_2"
    assert get_ppp_tier("NG") == "tier_3"
    assert get_ppp_tier("ZZ") == "tier_1"
    assert get_ppp_tier(None) == "tier_1"

    assert round_nicely(3240.0, "NGN") == 3000.0
    assert round_nicely(3300.0, "NGN") == 3500.0
    assert round_nicely(678.0, "INR") == 700.0
    assert round_nicely(18.2, "BRL") == 20.0


def test_three_signal_ppp_verification() -> None:
    # Genuine Nigerian signup with matching IP + local bank rail
    ok = verify_ppp_eligibility(
        onboarding_country="NG", ip_country="NG", billing_country="NG"
    )
    assert ok.ppp_tier == "tier_3"
    assert ok.multiplier == 0.40
    assert ok.currency == "NGN"
    assert ok.gateway == "paystack"
    assert not ok.fell_back_to_usd

    # Declared NG but paying with US card -> falls back cleanly to USD Paddle
    spoof_card = verify_ppp_eligibility(
        onboarding_country="NG", ip_country="NG", billing_country="US"
    )
    assert spoof_card.ppp_tier == "tier_1"
    assert spoof_card.currency == "USD"
    assert spoof_card.gateway == "paddle"
    assert spoof_card.fell_back_to_usd

    # Declared NG with US IP and no verified billing country -> USD fallback
    spoof_ip = verify_ppp_eligibility(
        onboarding_country="NG", ip_country="US", billing_country=None
    )
    assert spoof_ip.fell_back_to_usd
    assert spoof_ip.currency == "USD"


def test_managed_quota_and_playwright_caps() -> None:
    # Tier 3 ($8.00 paid): ($8.00 - $0.40 - $1.60) / $0.15 = 40 apps/mo
    assert compute_managed_monthly_app_quota(8.00) == 40
    # Tier 1 ($20.00 paid): ($20.00 - $0.40 - $1.60) / $0.15 = 120 apps/mo
    assert compute_managed_monthly_app_quota(20.00) == 120
    # Below infra floor -> 0 apps
    assert compute_managed_monthly_app_quota(1.50) == 0

    local_cfg = Settings(AUTH_MODE="single_tenant", PLAYWRIGHT_RPC_MODE="local")
    assert compute_daily_playwright_limit("free", "tier_3", local_cfg) == 0
    assert compute_daily_playwright_limit("flexible", "tier_3", local_cfg) == 3
    assert compute_daily_playwright_limit("flexible", "tier_1", local_cfg) == 5
    assert compute_daily_playwright_limit("managed", "tier_1", local_cfg) == 12

    srv_cfg = Settings(AUTH_MODE="single_tenant", PLAYWRIGHT_RPC_MODE="serverless")
    assert compute_daily_playwright_limit("free", "tier_1", srv_cfg) == 0
    assert compute_daily_playwright_limit("flexible", "tier_3", srv_cfg) == 8
    assert compute_daily_playwright_limit("flexible", "tier_2", srv_cfg) == 15
    assert compute_daily_playwright_limit("managed", "tier_3", srv_cfg) == 20


def test_email_canonicalization_for_free_quota() -> None:
    assert canonicalize_email_for_quota("Jane.Doe+juab1@gmail.com") == "janedoe@gmail.com"
    assert canonicalize_email_for_quota("j.a.n.e.doe@googlemail.com") == "janedoe@gmail.com"
    assert canonicalize_email_for_quota("Jane.Doe+test@company.io") == "jane.doe@company.io"


def test_billing_webhook_signatures() -> None:
    payload = b'{"event":"charge.success","data":{"id":"123"}}'
    secret = "sk_test_secret_value"
    paystack_sig = hmac.new(secret.encode(), payload, hashlib.sha512).hexdigest()
    assert verify_paystack_signature(payload, paystack_sig, secret)
    assert not verify_paystack_signature(payload, "deadbeef", secret)

    ts = "1800000000"
    paddle_sig = hmac.new(secret.encode(), f"{ts}:".encode() + payload, hashlib.sha256).hexdigest()
    assert verify_paddle_signature(payload, f"ts={ts};h1={paddle_sig}", secret)
    assert not verify_paddle_signature(payload, f"ts={ts};h1=bad", secret)
