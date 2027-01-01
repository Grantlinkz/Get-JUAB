"""Hybrid regional billing REST endpoints and idempotent webhooks (Paddle/Paystack/Flutterwave)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.billing.pricing import (
    BASE_PRICES_USD,
    compute_daily_playwright_limit,
    compute_managed_monthly_app_quota,
    verify_ppp_eligibility,
)
from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.config import Settings, get_settings
from src.core.db import BillingWebhookEventRow, PricingMatrixRow, SubscriptionRow, UserRow
from src.core.rate_limit import billing_checkout_limiter
from src.core.schemas.domain import StrictModel

router = APIRouter(tags=["billing"])


class BillingPlanOption(StrictModel):
    """Server-resolved plan price option for the authenticated tenant."""

    plan: Literal["free", "flexible", "managed"]
    currency: str
    ppp_tier: Literal["tier_1", "tier_2", "tier_3"]
    gateway: Literal["paddle", "paystack", "flutterwave"] | None = None
    amount_local: float
    base_usd: float
    daily_playwright_limit: int
    monthly_app_quota: int | None = None
    fell_back_to_usd: bool = False


class CheckoutRequest(StrictModel):
    """Server-resolved checkout creation request (frontend never submits price/discount)."""

    plan: Literal["flexible", "managed"]
    billing_country: str | None = Field(default=None, min_length=2, max_length=2)


class CheckoutResponse(StrictModel):
    """Checkout session descriptor returned to `juab-web`."""

    checkout_id: str
    plan: Literal["flexible", "managed"]
    gateway: Literal["paddle", "paystack", "flutterwave"]
    currency: str
    amount_local: float
    ppp_tier: Literal["tier_1", "tier_2", "tier_3"]
    fell_back_to_usd: bool


class SubscriptionResponse(StrictModel):
    """Normalized active subscription status for the authenticated tenant."""

    plan: Literal["free", "flexible", "managed"]
    status: str
    gateway: str | None = None
    currency: str = "USD"
    daily_playwright_limit: int = 0
    monthly_app_quota: int | None = None


def verify_paystack_signature(payload: bytes, signature: str, secret_key: str) -> bool:
    """Verify Paystack `x-paystack-signature` (HMAC-SHA512 hex digest)."""
    if not (signature and secret_key):
        return False
    expected = hmac.new(secret_key.encode("utf-8"), payload, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def verify_paddle_signature(payload: bytes, signature_header: str, secret: str) -> bool:
    """Verify Paddle `Paddle-Signature` (`ts=...;h1=...` HMAC-SHA256)."""
    if not (signature_header and secret):
        return False
    parts: dict[str, str] = {}
    for item in signature_header.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k.strip()] = v.strip()
    ts = parts.get("ts", "")
    h1 = parts.get("h1", "")
    if not (ts and h1):
        return False
    signed = f"{ts}:".encode() + payload
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, h1.lower())


@router.get("/v1/billing/plans", response_model=list[BillingPlanOption])
async def list_billing_plans(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> list[BillingPlanOption]:
    """Resolve eligible PPP tier, currency, and active prices using verified signals."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    ip_country = request.headers.get("CF-IPCountry")
    decision = verify_ppp_eligibility(
        onboarding_country=tenant.country,
        ip_country=ip_country,
        billing_country=None,
    )
    options: list[BillingPlanOption] = [
        BillingPlanOption(
            plan="free",
            currency="USD",
            ppp_tier=decision.ppp_tier,
            amount_local=0.0,
            base_usd=0.0,
            daily_playwright_limit=0,
            monthly_app_quota=cfg.FREE_TIER_ANNUAL_APP_QUOTA,
            fell_back_to_usd=False,
        )
    ]

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        rows = (
            (
                await session.execute(
                    select(PricingMatrixRow).where(
                        PricingMatrixRow.is_active.is_(True),
                        PricingMatrixRow.ppp_tier == decision.ppp_tier,
                        PricingMatrixRow.currency == decision.currency,
                    )
                )
            )
            .scalars()
            .all()
        )
        by_plan = {r.plan: r for r in rows}

    for plan_name in ("flexible", "managed"):
        row = by_plan.get(plan_name)
        base_usd = BASE_PRICES_USD[plan_name]
        amount_local = (
            float(row.active_local_amount)
            if row is not None
            else round(base_usd * decision.multiplier, 2)
        )
        usd_equiv = round(base_usd * decision.multiplier, 2)
        quota = (
            compute_managed_monthly_app_quota(
                usd_equiv,
                payment_fees_usd=cfg.MANAGED_PAYMENT_FEES_USD,
                infra_floor_usd=cfg.MANAGED_INFRA_FLOOR_USD,
                all_in_cost_per_app_usd=cfg.MANAGED_ALL_IN_COST_PER_APP_USD,
            )
            if plan_name == "managed"
            else None
        )
        options.append(
            BillingPlanOption(
                plan=plan_name,
                currency=decision.currency,
                ppp_tier=decision.ppp_tier,
                gateway=decision.gateway,
                amount_local=amount_local,
                base_usd=base_usd,
                daily_playwright_limit=compute_daily_playwright_limit(
                    plan_name, decision.ppp_tier, cfg
                ),
                monthly_app_quota=quota,
                fell_back_to_usd=decision.fell_back_to_usd,
            )
        )
    return options


@router.post("/v1/billing/checkout", response_model=CheckoutResponse)
async def create_checkout(
    payload: CheckoutRequest,
    request: Request,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=128),
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CheckoutResponse:
    """Create a server-resolved checkout descriptor (requires `Idempotency-Key`)."""
    del settings
    if not await billing_checkout_limiter.allow(f"checkout:{tenant.user_id}"):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded for checkout creation",
        )
    ip_country = request.headers.get("CF-IPCountry")
    decision = verify_ppp_eligibility(
        onboarding_country=tenant.country,
        ip_country=ip_country,
        billing_country=payload.billing_country,
    )
    base_usd = BASE_PRICES_USD[payload.plan]
    amount_local = round(base_usd * decision.multiplier, 2)
    checkout_id = hashlib.sha256(
        f"{tenant.user_id}:{idempotency_key}:{payload.plan}".encode()
    ).hexdigest()[:24]
    return CheckoutResponse(
        checkout_id=f"chk_{checkout_id}",
        plan=payload.plan,
        gateway=decision.gateway,
        currency=decision.currency,
        amount_local=amount_local,
        ppp_tier=decision.ppp_tier,
        fell_back_to_usd=decision.fell_back_to_usd,
    )


@router.get("/v1/billing/subscription", response_model=SubscriptionResponse)
async def get_my_subscription(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> SubscriptionResponse:
    """Return the authenticated tenant's active subscription and remaining quotas."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        sub = (
            await session.execute(
                select(SubscriptionRow)
                .where(
                    SubscriptionRow.user_id == tenant.user_id,
                    SubscriptionRow.status == "active",
                )
                .order_by(SubscriptionRow.updated_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if sub is None:
        return SubscriptionResponse(
            plan="free",
            status="active",
            currency="USD",
            daily_playwright_limit=0,
            monthly_app_quota=cfg.FREE_TIER_ANNUAL_APP_QUOTA,
        )
    return SubscriptionResponse(
        plan=sub.plan,  # type: ignore[arg-type]
        status=sub.status,
        gateway=sub.gateway,
        currency=sub.currency,
        daily_playwright_limit=sub.daily_playwright_limit,
        monthly_app_quota=sub.monthly_app_quota,
    )


async def _dedup_billing_event(
    session: AsyncSession,
    *,
    gateway: str,
    event_id: str,
    event_type: str,
) -> bool:
    """Return `True` if this webhook event is new and claimed inside the current transaction."""
    res = await session.execute(
        pg_insert(BillingWebhookEventRow)
        .values(
            event_pk=uuid4(),
            gateway=gateway,
            event_id=event_id[:128],
            event_type=event_type[:80],
        )
        .on_conflict_do_nothing(
            index_elements=[BillingWebhookEventRow.gateway, BillingWebhookEventRow.event_id]
        )
        .returning(BillingWebhookEventRow.event_pk)
    )
    return res.scalar_one_or_none() is not None


async def _upsert_subscription_and_user_plan(
    session: AsyncSession,
    *,
    gateway: str,
    gateway_subscription_id: str,
    user_id: UUID | None,
    plan: str,
    sub_status: str,
    currency: str,
    amount_paid_local: float,
    amount_paid_usd_equiv: float,
    settings: Settings,
) -> None:
    existing = (
        await session.execute(
            select(SubscriptionRow).where(
                SubscriptionRow.gateway_subscription_id == gateway_subscription_id
            )
        )
    ).scalar_one_or_none()
    quota = (
        compute_managed_monthly_app_quota(
            amount_paid_usd_equiv,
            payment_fees_usd=settings.MANAGED_PAYMENT_FEES_USD,
            infra_floor_usd=settings.MANAGED_INFRA_FLOOR_USD,
            all_in_cost_per_app_usd=settings.MANAGED_ALL_IN_COST_PER_APP_USD,
        )
        if plan == "managed"
        else None
    )
    if existing is None:
        session.add(
            SubscriptionRow(
                subscription_id=uuid4(),
                user_id=user_id,
                plan=plan,
                gateway=gateway,
                gateway_subscription_id=gateway_subscription_id,
                currency=currency,
                amount_paid_local=amount_paid_local,
                amount_paid_usd_equiv=amount_paid_usd_equiv,
                status=sub_status,
                monthly_app_quota=quota,
            )
        )
    else:
        existing.plan = plan
        existing.status = sub_status
        existing.amount_paid_local = amount_paid_local
        existing.amount_paid_usd_equiv = amount_paid_usd_equiv
        existing.monthly_app_quota = quota

    if user_id is not None:
        user = (
            await session.execute(select(UserRow).where(UserRow.user_id == user_id))
        ).scalar_one_or_none()
        if user is not None and user.status != "deleted":
            user.plan = plan if sub_status == "active" else "free"


@router.post("/v1/webhooks/paddle")
async def handle_paddle_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> dict[str, str]:
    """Signature-verified, idempotent Paddle MoR webhook handler."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    body = await request.body()
    sig = request.headers.get("Paddle-Signature", "")
    if not verify_paddle_signature(body, sig, cfg.PADDLE_WEBHOOK_SECRET):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Paddle webhook signature",
        )
    payload = json.loads(body.decode("utf-8"))
    event_id = str(payload.get("event_id") or "")
    event_type = str(payload.get("event_type") or "")
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_custom = data.get("custom_data")
    custom: dict[str, Any] = raw_custom if isinstance(raw_custom, dict) else {}
    user_id = UUID(custom["user_id"]) if custom.get("user_id") else None

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        if not await _dedup_billing_event(
            session, gateway="paddle", event_id=event_id, event_type=event_type
        ):
            await session.rollback()
            return {"status": "duplicate_ignored"}
        if event_type in (
            "subscription.activated",
            "subscription.updated",
            "subscription.canceled",
        ):
            sub_status = "canceled" if event_type == "subscription.canceled" else "active"
            await _upsert_subscription_and_user_plan(
                session,
                gateway="paddle",
                gateway_subscription_id=str(data.get("id") or event_id),
                user_id=user_id,
                plan=str(custom.get("plan") or "flexible"),
                sub_status=sub_status,
                currency=str(data.get("currency_code") or "USD")[:3].upper(),
                amount_paid_local=float(custom.get("amount_paid_local") or 5.0),
                amount_paid_usd_equiv=float(custom.get("amount_paid_usd_equiv") or 5.0),
                settings=cfg,
            )
        await session.commit()
    return {"status": "processed"}


@router.post("/v1/webhooks/paystack")
async def handle_paystack_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> dict[str, str]:
    """HMAC-SHA512 verified, idempotent Paystack webhook handler."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    body = await request.body()
    sig = request.headers.get("x-paystack-signature", "")
    if not verify_paystack_signature(body, sig, cfg.PAYSTACK_SECRET_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Paystack webhook signature",
        )
    payload = json.loads(body.decode("utf-8"))
    event_type = str(payload.get("event") or "")
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    event_id = str(data.get("id") or data.get("reference") or "")
    raw_meta = data.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    user_id = UUID(meta["user_id"]) if meta.get("user_id") else None

    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        if not await _dedup_billing_event(
            session, gateway="paystack", event_id=event_id, event_type=event_type
        ):
            await session.rollback()
            return {"status": "duplicate_ignored"}
        if event_type in ("charge.success", "subscription.create", "subscription.disable"):
            sub_status = "canceled" if event_type == "subscription.disable" else "active"
            amount_local = float(data.get("amount") or 0) / 100.0
            await _upsert_subscription_and_user_plan(
                session,
                gateway="paystack",
                gateway_subscription_id=str(
                    data.get("subscription_code") or data.get("reference") or event_id
                ),
                user_id=user_id,
                plan=str(meta.get("plan") or "flexible"),
                sub_status=sub_status,
                currency=str(data.get("currency") or "NGN")[:3].upper(),
                amount_paid_local=amount_local,
                amount_paid_usd_equiv=float(meta.get("amount_paid_usd_equiv") or 2.0),
                settings=cfg,
            )
        await session.commit()
    return {"status": "processed"}


@router.post("/v1/webhooks/flutterwave")
async def handle_flutterwave_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> dict[str, str]:
    """`verif-hash` verified, idempotent Flutterwave webhook handler."""
    cfg: Settings = getattr(request.app.state, "settings", settings)
    verif_hash = request.headers.get("verif-hash", "")
    if not (
        cfg.FLUTTERWAVE_VERIF_HASH and hmac.compare_digest(verif_hash, cfg.FLUTTERWAVE_VERIF_HASH)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Flutterwave verif-hash",
        )
    payload = await request.json()
    event_type = str(payload.get("event") or "")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    event_id = str(data.get("id") or data.get("tx_ref") or "")
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with sf() as session:
        if not await _dedup_billing_event(
            session, gateway="flutterwave", event_id=event_id, event_type=event_type
        ):
            await session.rollback()
            return {"status": "duplicate_ignored"}
        await session.commit()
    return {"status": "processed"}
