"""Three-tier PPP pricing resolver, 3-signal eligibility verification, and quota scaling."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from src.core.config import Settings

PPPTier = Literal["tier_1", "tier_2", "tier_3"]
BillingPlan = Literal["free", "flexible", "managed"]
BillingGateway = Literal["paddle", "paystack", "flutterwave"]

BASE_PRICES_USD: dict[str, float] = {
    "flexible": 5.00,
    "managed": 20.00,
}

PPP_MULTIPLIERS: dict[PPPTier, float] = {
    "tier_1": 1.00,
    "tier_2": 0.65,
    "tier_3": 0.40,
}

COUNTRY_PPP_TIER: dict[str, PPPTier] = {
    # Tier 1 — Full price (1.00)
    "US": "tier_1",
    "GB": "tier_1",
    "CA": "tier_1",
    "AU": "tier_1",
    "NZ": "tier_1",
    "DE": "tier_1",
    "FR": "tier_1",
    "NL": "tier_1",
    "IE": "tier_1",
    "SG": "tier_1",
    "AE": "tier_1",
    "JP": "tier_1",
    # Tier 2 — Mid-income (0.65, 35% off)
    "BR": "tier_2",
    "MX": "tier_2",
    "PL": "tier_2",
    "ZA": "tier_2",
    "TR": "tier_2",
    "MY": "tier_2",
    "RO": "tier_2",
    # Tier 3 — Emerging (0.40, 60% off)
    "NG": "tier_3",
    "GH": "tier_3",
    "KE": "tier_3",
    "IN": "tier_3",
    "PK": "tier_3",
    "PH": "tier_3",
    "BD": "tier_3",
    "EG": "tier_3",
}

AFRICA_LOCAL_RAIL_COUNTRIES: frozenset[str] = frozenset({"NG", "GH", "KE", "ZA"})

COUNTRY_TO_CURRENCY: dict[str, str] = {
    "NG": "NGN",
    "GH": "GHS",
    "KE": "KES",
    "ZA": "ZAR",
    "IN": "INR",
    "BR": "BRL",
    "GB": "GBP",
    "US": "USD",
    "CA": "CAD",
    "AU": "AUD",
    "DE": "EUR",
    "FR": "EUR",
    "NL": "EUR",
    "IE": "EUR",
}


def get_ppp_tier(country: str | None) -> PPPTier:
    """Resolve country ISO-2 code to PPP tier (unlisted defaults conservatively to `tier_1`)."""
    if not country:
        return "tier_1"
    return COUNTRY_PPP_TIER.get(country.strip().upper(), "tier_1")


def resolve_gateway_for_country(country: str | None) -> BillingGateway:
    """Route African local-currency rails to Paystack; global markets to Paddle MoR."""
    if country and country.strip().upper() in AFRICA_LOCAL_RAIL_COUNTRIES:
        return "paystack"
    return "paddle"


def round_nicely(amount: float, currency: str) -> float:
    """Round local currency prices cleanly for display and billing."""
    cur = currency.strip().upper()
    if cur == "NGN":
        return float(round(amount / 500.0) * 500.0)
    if cur == "INR":
        return float(round(amount / 50.0) * 50.0)
    if cur == "BRL":
        return float(round(amount / 5.0) * 5.0)
    if cur in ("KES", "GHS"):
        return float(round(amount / 10.0) * 10.0)
    return round(amount, 2)


def canonicalize_email_for_quota(email: str) -> str:
    """Canonicalize email (strip Gmail dots and `+tags`) to prevent free-tier quota abuse."""
    cleaned = email.strip().lower()
    if "@" not in cleaned:
        return cleaned
    local, domain = cleaned.split("@", 1)
    if "+" in local:
        local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


@dataclass(frozen=True, slots=True)
class VerifiedPPPDecision:
    """Result of 3-signal PPP verification (onboarding country, IP country, billing country)."""

    ppp_tier: PPPTier
    multiplier: float
    currency: str
    gateway: BillingGateway
    fell_back_to_usd: bool
    reason: str


def verify_ppp_eligibility(
    *,
    onboarding_country: str | None,
    ip_country: str | None,
    billing_country: str | None,
) -> VerifiedPPPDecision:
    """Enforce 3-signal PPP eligibility; mismatch falls back cleanly to standard USD."""
    declared_tier = get_ppp_tier(onboarding_country)
    billing_tier = get_ppp_tier(billing_country) if billing_country else None

    if declared_tier == "tier_1":
        return VerifiedPPPDecision(
            ppp_tier="tier_1",
            multiplier=PPP_MULTIPLIERS["tier_1"],
            currency="USD",
            gateway=resolve_gateway_for_country(onboarding_country),
            fell_back_to_usd=False,
            reason="standard_tier_1",
        )

    # Strongest signal: payment rail / billing country must match the discounted tier.
    if billing_tier is not None and billing_tier != declared_tier:
        return VerifiedPPPDecision(
            ppp_tier="tier_1",
            multiplier=PPP_MULTIPLIERS["tier_1"],
            currency="USD",
            gateway="paddle",
            fell_back_to_usd=True,
            reason="billing_country_mismatch",
        )

    # Reject obvious known Tier 1 IP / VPN mismatch even when billing_country matches.
    norm_ip = ip_country.strip().upper() if ip_country else ""
    if norm_ip and COUNTRY_PPP_TIER.get(norm_ip) == "tier_1":
        return VerifiedPPPDecision(
            ppp_tier="tier_1",
            multiplier=PPP_MULTIPLIERS["tier_1"],
            currency="USD",
            gateway="paddle",
            fell_back_to_usd=True,
            reason="ip_country_tier_1_mismatch",
        )

    norm_country = (billing_country or onboarding_country or "US").strip().upper()
    return VerifiedPPPDecision(
        ppp_tier=declared_tier,
        multiplier=PPP_MULTIPLIERS[declared_tier],
        currency=COUNTRY_TO_CURRENCY.get(norm_country, "USD"),
        gateway=resolve_gateway_for_country(norm_country),
        fell_back_to_usd=False,
        reason="verified_ppp_match",
    )


def compute_managed_monthly_app_quota(
    amount_paid_usd_equiv: float,
    *,
    payment_fees_usd: float = 0.40,
    infra_floor_usd: float = 1.60,
    all_in_cost_per_app_usd: float = 0.15,
) -> int:
    """Scale `Managed` monthly app quota dynamically to preserve USD unit-economics margin."""
    cost_per_app = Decimal(str(all_in_cost_per_app_usd))
    if cost_per_app <= 0:
        raise ValueError("all_in_cost_per_app_usd must be positive")
    net_budget = max(
        Decimal("0"),
        Decimal(str(amount_paid_usd_equiv))
        - Decimal(str(payment_fees_usd))
        - Decimal(str(infra_floor_usd)),
    )
    return int(net_budget // cost_per_app)


def compute_daily_playwright_limit(
    plan: BillingPlan,
    ppp_tier: PPPTier,
    settings: Settings,
) -> int:
    """Return daily `juab-playwright` execution cap based on plan, PPP tier, and RPC mode."""
    if plan == "free":
        return 0
    if settings.PLAYWRIGHT_RPC_MODE == "serverless":
        if plan == "managed":
            return settings.PLAYWRIGHT_DAILY_CAP_MANAGED
        return (
            settings.PLAYWRIGHT_DAILY_CAP_FLEX_T3
            if ppp_tier == "tier_3"
            else settings.PLAYWRIGHT_DAILY_CAP_FLEX_T12
        )
    # Local 4 GB VPS conservative caps
    if plan == "managed":
        return 12
    return 3 if ppp_tier == "tier_3" else 5
