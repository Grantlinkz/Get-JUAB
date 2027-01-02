"""Budget Governor v1 enforcing <= $50/month, daily variable caps, and <= $0.10/app tailoring."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import SpendLedgerRow
from src.core.logging import get_logger
from src.core.metrics import LLM_SPEND_USD_TOTAL

logger = get_logger(__name__)

VARIABLE_DAILY_SERVICES: tuple[str, ...] = (
    "llm_cloud",
    "serper",
    "resend",
    "playwright_serverless",
)
TAILORING_STAGES: tuple[str, ...] = ("tailor", "tailoring", "nli_gatekeeper", "tailor_retry")


class BudgetExceededError(RuntimeError):
    """Raised when a daily, monthly, or per-application spend cap would be breached."""

    def __init__(
        self,
        *,
        scope: Literal[
            "daily_hard",
            "monthly_hard",
            "per_app",
            "tier_b_soft",
            "playwright_serverless_monthly",
        ],
        spent_usd: float,
        limit_usd: float,
        message: str | None = None,
    ) -> None:
        self.scope = scope
        self.spent_usd = spent_usd
        self.limit_usd = limit_usd
        detail = message or f"Budget cap exceeded ({scope}): ${spent_usd:.4f} >= ${limit_usd:.4f}"
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    """Point-in-time Budget Governor snapshot."""

    daily_variable_spend_usd: float
    monthly_total_spend_usd: float
    tier_b_throttled: bool
    daily_hard_exceeded: bool
    monthly_hard_exceeded: bool


def _utc_day_start(now: datetime) -> datetime:
    utc_now = now.astimezone(UTC)
    return utc_now.replace(hour=0, minute=0, second=0, microsecond=0)


def _utc_month_start(now: datetime) -> datetime:
    utc_now = now.astimezone(UTC)
    return utc_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


class BudgetGovernor:
    """Enforces calibrated spend caps and records `spend_ledger` entries."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    @property
    def effective_monthly_cap_usd(self) -> float:
        """Return active monthly cap (`BUDGET_MONTHLY_CAP_USD` in single_tenant, `PLATFORM_MONTHLY_BUDGET_CAP_USD` in clerk)."""
        if self._settings.AUTH_MODE == "clerk":
            return self._settings.PLATFORM_MONTHLY_BUDGET_CAP_USD
        return self._settings.BUDGET_MONTHLY_CAP_USD

    @staticmethod
    def _new_ledger_session(session: AsyncSession) -> AsyncSession | None:
        if not isinstance(session, AsyncSession) or session.bind is None:
            return None
        return AsyncSession(bind=session.bind, expire_on_commit=False)

    async def get_status(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
        user_id: UUID | None = None,
    ) -> BudgetStatus:
        """Compute daily variable spend and monthly total spend from `spend_ledger`."""
        current = now or datetime.now(UTC)
        day_start = _utc_day_start(current)
        month_start = _utc_month_start(current)

        daily_stmt = select(func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)).where(
            SpendLedgerRow.recorded_at >= day_start,
            SpendLedgerRow.service.in_(VARIABLE_DAILY_SERVICES),
            SpendLedgerRow.status != "released",
        )
        vps_count = func.coalesce(
            func.sum(case((SpendLedgerRow.service == "vps_fixed", 1), else_=0)),
            0,
        )
        # Apply VPS fixed-cost fallback only on the unscoped platform query, never per tenant.
        if user_id is None:
            monthly_expr = func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0) + case(
                (vps_count == 0, self._settings.BUDGET_VPS_FIXED_MONTHLY_USD),
                else_=0.0,
            )
        else:
            monthly_expr = func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)
        monthly_stmt = select(monthly_expr).where(
            SpendLedgerRow.recorded_at >= month_start,
            SpendLedgerRow.status != "released",
        )
        if user_id is not None:
            daily_stmt = daily_stmt.where(SpendLedgerRow.user_id == user_id)
            monthly_stmt = monthly_stmt.where(SpendLedgerRow.user_id == user_id)

        daily_res = await session.execute(daily_stmt)
        monthly_res = await session.execute(monthly_stmt)

        daily_variable = float(daily_res.scalar_one() or 0.0)
        monthly_total = float(monthly_res.scalar_one() or 0.0)

        return BudgetStatus(
            daily_variable_spend_usd=daily_variable,
            monthly_total_spend_usd=monthly_total,
            tier_b_throttled=daily_variable >= self._settings.BUDGET_DAILY_SOFT_USD,
            daily_hard_exceeded=daily_variable >= self._settings.BUDGET_DAILY_HARD_USD,
            monthly_hard_exceeded=monthly_total >= self.effective_monthly_cap_usd,
        )

    def _assert_caps(
        self,
        status: BudgetStatus,
        *,
        estimated_cost_usd: float,
        check_tier_b_throttle: bool = False,
    ) -> None:
        monthly_cap = self.effective_monthly_cap_usd
        if (
            status.monthly_hard_exceeded
            or (status.monthly_total_spend_usd + estimated_cost_usd) > monthly_cap
        ):
            raise BudgetExceededError(
                scope="monthly_hard",
                spent_usd=status.monthly_total_spend_usd,
                limit_usd=monthly_cap,
            )
        if (
            status.daily_hard_exceeded
            or (status.daily_variable_spend_usd + estimated_cost_usd)
            > self._settings.BUDGET_DAILY_HARD_USD
        ):
            raise BudgetExceededError(
                scope="daily_hard",
                spent_usd=status.daily_variable_spend_usd,
                limit_usd=self._settings.BUDGET_DAILY_HARD_USD,
            )
        if check_tier_b_throttle and (
            status.tier_b_throttled
            or (status.daily_variable_spend_usd + estimated_cost_usd)
            > self._settings.BUDGET_DAILY_SOFT_USD
        ):
            raise BudgetExceededError(
                scope="tier_b_soft",
                spent_usd=status.daily_variable_spend_usd,
                limit_usd=self._settings.BUDGET_DAILY_SOFT_USD,
            )

    async def check_cloud_call_allowed(
        self,
        session: AsyncSession,
        *,
        estimated_cost_usd: float = 0.0,
        now: datetime | None = None,
        check_tier_b_throttle: bool = False,
    ) -> BudgetStatus:
        """Raise `BudgetExceededError` if daily variable hard cap or monthly cap is reached."""
        status = await self.get_status(session, now=now)
        self._assert_caps(
            status,
            estimated_cost_usd=estimated_cost_usd,
            check_tier_b_throttle=check_tier_b_throttle,
        )
        return status

    async def reserve_cloud_call(
        self,
        session: AsyncSession,
        *,
        estimated_cost_usd: float,
        stage: str,
        model_or_provider: str,
        job_id: UUID | None = None,
        user_id: UUID | None = None,
        now: datetime | None = None,
        service: Literal[
            "llm_cloud", "llm_local", "serper", "resend", "vps_fixed", "playwright_serverless"
        ] = "llm_cloud",
        check_tier_b_throttle: bool = False,
    ) -> UUID | None:
        """Atomically check caps and persist a `reserved` spend row in an independent tx."""
        est_cost = max(0.0, float(estimated_cost_usd))
        ledger_session = self._new_ledger_session(session)
        if ledger_session is None:
            await self.check_cloud_call_allowed(
                session,
                estimated_cost_usd=est_cost,
                now=now,
                check_tier_b_throttle=check_tier_b_throttle,
            )
            return None

        spend_id = uuid4()
        row_kwargs: dict[str, object] = {
            "spend_id": spend_id,
            "job_id": job_id,
            "service": service,
            "stage": stage,
            "model_or_provider": model_or_provider,
            "cost_usd": est_cost,
            "status": "reserved",
            "recorded_at": now or datetime.now(UTC),
        }
        if user_id is not None:
            row_kwargs["user_id"] = user_id
        async with ledger_session, ledger_session.begin():
            await ledger_session.execute(text("SELECT pg_advisory_xact_lock(748201)"))
            status = await self.get_status(ledger_session, now=now)
            self._assert_caps(
                status,
                estimated_cost_usd=est_cost,
                check_tier_b_throttle=check_tier_b_throttle,
            )
            ledger_session.add(SpendLedgerRow(**row_kwargs))
        return spend_id

    async def settle_reservation(
        self,
        session: AsyncSession,
        *,
        spend_id: UUID | None,
        status: Literal["settled", "needs_reconciliation", "released"],
        stage: str,
        model_or_provider: str,
        actual_cost_usd: float | None = None,
        job_id: UUID | None = None,
        user_id: UUID | None = None,
        route: str = "cloud",
        service: Literal[
            "llm_cloud", "llm_local", "serper", "resend", "vps_fixed", "playwright_serverless"
        ] = "llm_cloud",
    ) -> None:
        """Settle, flag for reconciliation, or release a budget reservation independently."""
        ledger_session = self._new_ledger_session(session)
        if ledger_session is None or spend_id is None:
            if status == "settled" and actual_cost_usd is not None:
                await self.record_spend(
                    session,
                    service=service,
                    stage=stage,
                    model_or_provider=model_or_provider,
                    cost_usd=actual_cost_usd,
                    job_id=job_id,
                    user_id=user_id,
                    route=route,
                )
            return

        final_cost = 0.0
        async with ledger_session, ledger_session.begin():
            row = (
                await ledger_session.execute(
                    select(SpendLedgerRow)
                    .where(SpendLedgerRow.spend_id == spend_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return
            row.status = status
            if status == "released":
                row.cost_usd = 0.0
            elif status in {"settled", "needs_reconciliation"} and actual_cost_usd is not None:
                row.cost_usd = max(0.0, float(actual_cost_usd))
            final_cost = float(row.cost_usd)

        if status != "released":
            LLM_SPEND_USD_TOTAL.labels(route=route, stage=stage).inc(final_cost)
            logger.info(
                "spend_settled",
                job_id=str(job_id) if job_id else None,
                spend_id=str(spend_id),
                status=status,
                stage=stage,
                route=route,
                model_or_provider=model_or_provider,
                cost_usd=round(final_cost, 6),
            )

    async def get_job_tailoring_spend(self, session: AsyncSession, job_id: UUID) -> float:
        """Return total tailoring + gatekeeper spend recorded for `job_id`."""
        stmt = select(func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)).where(
            SpendLedgerRow.job_id == job_id,
            SpendLedgerRow.stage.in_(TAILORING_STAGES),
            SpendLedgerRow.status != "released",
        )
        result = await session.execute(stmt)
        return float(result.scalar_one() or 0.0)

    async def check_tailoring_app_cap(
        self,
        session: AsyncSession,
        job_id: UUID,
        *,
        estimated_cost_usd: float = 0.0,
    ) -> float:
        """Ensure per-application tailoring spend stays within `TAILORING_COST_CAP_PER_APP_USD`."""
        spent = await self.get_job_tailoring_spend(session, job_id)
        cap = self._settings.TAILORING_COST_CAP_PER_APP_USD
        if spent >= cap or (spent + estimated_cost_usd) > cap:
            raise BudgetExceededError(
                scope="per_app",
                spent_usd=spent,
                limit_usd=cap,
                message=f"Per-app tailoring cap exceeded for job {job_id}: ${spent:.4f} / ${cap:.4f}",
            )
        return spent

    async def get_playwright_serverless_monthly_spend(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
    ) -> float:
        """Return total monthly `playwright_serverless` spend from `spend_ledger`."""
        month_start = _utc_month_start(now or datetime.now(UTC))
        stmt = select(func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)).where(
            SpendLedgerRow.recorded_at >= month_start,
            SpendLedgerRow.service == "playwright_serverless",
            SpendLedgerRow.status != "released",
        )
        result = await session.execute(stmt)
        return float(result.scalar_one() or 0.0)

    async def check_playwright_serverless_allowed(
        self,
        session: AsyncSession,
        *,
        estimated_cost_usd: float = 0.0,
        now: datetime | None = None,
    ) -> float:
        """Alert at 80% and hard-throttle at 100% of `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD`."""
        current = now or datetime.now(UTC)
        pw_monthly = await self.get_playwright_serverless_monthly_spend(session, now=current)
        cap = self._settings.PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD
        projected = pw_monthly + max(0.0, float(estimated_cost_usd))
        if pw_monthly >= (0.8 * cap) and projected <= cap:
            logger.warning(
                "playwright_serverless_budget_warning",
                spent_usd=round(pw_monthly, 4),
                limit_usd=cap,
                threshold_pct=80,
                stage="budget_governor",
            )
        if pw_monthly >= cap or projected > cap:
            raise BudgetExceededError(
                scope="playwright_serverless_monthly",
                spent_usd=pw_monthly,
                limit_usd=cap,
                message=(
                    f"Playwright serverless monthly cap exceeded: ${pw_monthly:.4f} / ${cap:.4f}"
                ),
            )
        status = await self.get_status(session, now=current)
        monthly_cap = self.effective_monthly_cap_usd
        if (
            status.monthly_hard_exceeded
            or (status.monthly_total_spend_usd + max(0.0, float(estimated_cost_usd))) > monthly_cap
        ):
            raise BudgetExceededError(
                scope="monthly_hard",
                spent_usd=status.monthly_total_spend_usd,
                limit_usd=monthly_cap,
            )
        if self._settings.AUTH_MODE == "single_tenant" and (
            status.daily_hard_exceeded
            or (status.daily_variable_spend_usd + max(0.0, float(estimated_cost_usd)))
            > self._settings.BUDGET_DAILY_HARD_USD
        ):
            raise BudgetExceededError(
                scope="daily_hard",
                spent_usd=status.daily_variable_spend_usd,
                limit_usd=self._settings.BUDGET_DAILY_HARD_USD,
            )
        return pw_monthly

    async def reserve_playwright_serverless(
        self,
        session: AsyncSession,
        *,
        estimated_cost_usd: float,
        job_id: UUID | None = None,
        user_id: UUID | None = None,
        stage: str = "playwright_submit",
        model_or_provider: str = "playwright_serverless",
        now: datetime | None = None,
        pre_reserve_check: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> UUID | None:
        """Atomically reserve `playwright_serverless` spend under advisory lock `748201`."""
        current = now or datetime.now(UTC)
        est_cost = max(0.0, float(estimated_cost_usd))
        ledger_session = self._new_ledger_session(session)
        if ledger_session is None:
            if pre_reserve_check is not None:
                await pre_reserve_check(session)
            await self.check_playwright_serverless_allowed(
                session, estimated_cost_usd=est_cost, now=current
            )
            return None

        spend_id = uuid4()
        row_kwargs: dict[str, object] = {
            "spend_id": spend_id,
            "job_id": job_id,
            "service": "playwright_serverless",
            "stage": stage,
            "model_or_provider": model_or_provider,
            "cost_usd": est_cost,
            "status": "reserved",
            "recorded_at": current,
        }
        if user_id is not None:
            row_kwargs["user_id"] = user_id

        async with ledger_session, ledger_session.begin():
            await ledger_session.execute(text("SELECT pg_advisory_xact_lock(748201)"))
            if pre_reserve_check is not None:
                await pre_reserve_check(ledger_session)
            await self.check_playwright_serverless_allowed(
                ledger_session, estimated_cost_usd=est_cost, now=current
            )
            ledger_session.add(SpendLedgerRow(**row_kwargs))
        return spend_id

    async def record_spend(
        self,
        session: AsyncSession,
        *,
        service: Literal[
            "llm_cloud", "llm_local", "serper", "resend", "vps_fixed", "playwright_serverless"
        ],
        stage: str,
        model_or_provider: str,
        cost_usd: float,
        job_id: UUID | None = None,
        user_id: UUID | None = None,
        route: str | None = None,
        recorded_at: datetime | None = None,
    ) -> SpendLedgerRow:
        """Persist a `spend_ledger` entry independently of the caller's job transaction."""
        actual_cost = 0.0 if service == "llm_local" else max(0.0, float(cost_usd))
        row_kwargs: dict[str, object] = {
            "spend_id": uuid4(),
            "job_id": job_id,
            "service": service,
            "stage": stage,
            "model_or_provider": model_or_provider,
            "cost_usd": actual_cost,
            "status": "settled",
            "recorded_at": recorded_at or datetime.now(UTC),
        }
        if user_id is not None:
            row_kwargs["user_id"] = user_id
        row = SpendLedgerRow(**row_kwargs)
        ledger_session = self._new_ledger_session(session)
        if ledger_session is not None:
            async with ledger_session, ledger_session.begin():
                ledger_session.add(row)
        else:
            session.add(row)
            await session.flush()

        metric_route = route or ("local" if service == "llm_local" else service)
        LLM_SPEND_USD_TOTAL.labels(route=metric_route, stage=stage).inc(actual_cost)

        logger.info(
            "spend_recorded",
            job_id=str(job_id) if job_id else None,
            service=service,
            stage=stage,
            route=metric_route,
            model_or_provider=model_or_provider,
            cost_usd=round(actual_cost, 6),
        )
        return row
