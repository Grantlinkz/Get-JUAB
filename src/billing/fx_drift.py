"""Monthly FX drift monitor emitting operator alerts via Telegram and email at >= 15% drift."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.billing.pricing import round_nicely
from src.core.config import Settings
from src.core.db import PricingMatrixRow
from src.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class FxDriftAlert:
    """Detected pricing drift exceeding the configured threshold (never auto-mutates prices)."""

    plan: str
    currency: str
    ppp_tier: str
    active_local_amount: float
    target_local_amount: float
    drift_pct: float
    fx_rate: float

    def format_message(self) -> str:
        pct = self.drift_pct * 100.0
        return (
            f"FX drift: {self.currency} {self.plan} ({self.ppp_tier}) is "
            f"{self.active_local_amount:,.2f} vs target {self.target_local_amount:,.2f} "
            f"({pct:+.1f}%). Review and approve a new pricing_matrix row for new signups."
        )


def evaluate_fx_drift(
    *,
    plan: str,
    currency: str,
    ppp_tier: str,
    base_usd: float,
    ppp_multiplier: float,
    active_local_amount: float,
    fx_rate: float,
    threshold: float = 0.15,
) -> FxDriftAlert | None:
    """Return an `FxDriftAlert` if `abs(drift_pct) >= threshold`, else `None`."""
    cur = currency.strip().upper()
    if cur == "USD" or fx_rate <= 0:
        return None
    target_local = round_nicely(base_usd * ppp_multiplier * fx_rate, cur)
    if target_local <= 0:
        return None
    drift_pct = (active_local_amount - target_local) / target_local
    if abs(drift_pct) < threshold:
        return None
    return FxDriftAlert(
        plan=plan,
        currency=cur,
        ppp_tier=ppp_tier,
        active_local_amount=active_local_amount,
        target_local_amount=target_local,
        drift_pct=drift_pct,
        fx_rate=fx_rate,
    )


async def fetch_usd_fx_rates(api_url: str, *, timeout: float = 10.0) -> dict[str, float]:
    """Fetch live USD-base FX rates from `open.er-api.com` or compatible endpoint."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(api_url)
        resp.raise_for_status()
        body = resp.json()
    rates = body.get("rates") if isinstance(body, dict) else None
    if not isinstance(rates, dict):
        raise ValueError("Invalid FX rates response: missing rates object")
    parsed = {
        str(k).upper(): float(v)
        for k, v in rates.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
    }
    if not parsed:
        raise ValueError("Invalid FX rates response: no positive numeric rates found")
    return parsed


async def run_monthly_fx_drift_check(
    session: AsyncSession,
    settings: Settings,
    *,
    rates: dict[str, float] | None = None,
    send_telegram: Callable[[str], Awaitable[None]] | None = None,
    send_email: Callable[[str, str], Awaitable[None]] | None = None,
    delivered_keys: set[str] | None = None,
) -> list[FxDriftAlert]:
    """Inspect active `pricing_matrix` rows and alert operator via BOTH Telegram and email."""
    fx_rates = rates if rates is not None else await fetch_usd_fx_rates(settings.FX_RATES_API_URL)
    rows = (
        (
            await session.execute(
                select(PricingMatrixRow).where(PricingMatrixRow.is_active.is_(True))
            )
        )
        .scalars()
        .all()
    )

    alerts: list[FxDriftAlert] = []
    delivery_errors: list[str] = []
    sent_tracker = delivered_keys if delivered_keys is not None else set()
    for row in rows:
        cur = str(row.currency).strip().upper()
        rate = fx_rates.get(cur)
        if rate is None:
            continue
        alert = evaluate_fx_drift(
            plan=row.plan,
            currency=cur,
            ppp_tier=row.ppp_tier,
            base_usd=float(row.base_usd),
            ppp_multiplier=float(row.ppp_multiplier),
            active_local_amount=float(row.active_local_amount),
            fx_rate=rate,
            threshold=settings.FX_DRIFT_THRESHOLD,
        )
        if alert is None:
            continue
        alerts.append(alert)
        message = alert.format_message()
        logger.warning(
            "fx_drift_threshold_exceeded",
            plan=alert.plan,
            currency=alert.currency,
            ppp_tier=alert.ppp_tier,
            drift_pct=round(alert.drift_pct, 4),
            stage="fx_drift",
        )
        tg_key = f"telegram:{row.price_id}:{alert.currency}:{alert.plan}:{alert.ppp_tier}"
        if send_telegram is not None and tg_key not in sent_tracker:
            try:
                await send_telegram(message)
                sent_tracker.add(tg_key)
            except Exception as exc:
                logger.error(
                    "fx_drift_telegram_failed",
                    currency=alert.currency,
                    plan=alert.plan,
                    error_type=type(exc).__name__,
                    stage="fx_drift",
                )
                delivery_errors.append(
                    f"telegram:{alert.currency}:{alert.plan}:{type(exc).__name__}"
                )
        email_key = f"email:{row.price_id}:{alert.currency}:{alert.plan}:{alert.ppp_tier}"
        if (
            send_email is not None
            and settings.OPERATOR_ALERT_EMAIL.strip()
            and email_key not in sent_tracker
        ):
            try:
                await send_email(
                    f"[Get JUAB] FX Drift Alert: {alert.currency} {alert.plan}",
                    message,
                )
                sent_tracker.add(email_key)
            except Exception as exc:
                logger.error(
                    "fx_drift_email_failed",
                    currency=alert.currency,
                    plan=alert.plan,
                    error_type=type(exc).__name__,
                    stage="fx_drift",
                )
                delivery_errors.append(f"email:{alert.currency}:{alert.plan}:{type(exc).__name__}")
    if delivery_errors:
        raise RuntimeError(f"FX drift alert delivery failed: {', '.join(delivery_errors)}")
    return alerts
