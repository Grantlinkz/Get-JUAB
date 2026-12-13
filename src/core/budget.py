"""Budget Governor v1 enforcing <= $50/month, daily variable caps, and <= $0.10/app tailoring."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings, get_settings
from src.core.db import SpendLedgerRow
from src.core.logging import get_logger
from src.core.metrics import LLM_SPEND_USD_TOTAL

logger = get_logger(__name__)

VARIABLE_DAILY_SERVICES: tuple[str, ...] = ("llm_cloud", "serper", "resend")
TAILORING_STAGES: tuple[str, ...] = ("tailor", "tailoring", "nli_gatekeeper", "tailor_retry")


class BudgetExceededError(RuntimeError):
    """Raised when a daily, monthly, or per-application spend cap would be breached."""

    def __init__(
        self,
        *,
        scope: Literal["daily_hard", "monthly_hard", "per_app"],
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

    async def get_status(
        self,
        session: AsyncSession,
        *,
        now: datetime | None = None,
    ) -> BudgetStatus:
        """Compute daily variable spend and monthly total spend from `spend_ledger`."""
        current = now or datetime.now(UTC)
        day_start = _utc_day_start(current)
        month_start = _utc_month_start(current)

        daily_stmt = select(func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)).where(
            SpendLedgerRow.recorded_at >= day_start,
            SpendLedgerRow.service.in_(VARIABLE_DAILY_SERVICES),
        )
        monthly_stmt = select(func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)).where(
            SpendLedgerRow.recorded_at >= month_start,
        )

        daily_res = await session.execute(daily_stmt)
        monthly_res = await session.execute(monthly_stmt)

        daily_variable = float(daily_res.scalar_one() or 0.0)
        monthly_total = float(monthly_res.scalar_one() or 0.0)

        return BudgetStatus(
            daily_variable_spend_usd=daily_variable,
            monthly_total_spend_usd=monthly_total,
            tier_b_throttled=daily_variable >= self._settings.BUDGET_DAILY_SOFT_USD,
            daily_hard_exceeded=daily_variable >= self._settings.BUDGET_DAILY_HARD_USD,
            monthly_hard_exceeded=monthly_total >= self._settings.BUDGET_MONTHLY_CAP_USD,
        )

    async def check_cloud_call_allowed(
        self,
        session: AsyncSession,
        *,
        estimated_cost_usd: float = 0.0,
        now: datetime | None = None,
    ) -> BudgetStatus:
        """Raise `BudgetExceededError` if daily variable hard cap or monthly cap is reached."""
        status = await self.get_status(session, now=now)
        if (
            status.monthly_hard_exceeded
            or (status.monthly_total_spend_usd + estimated_cost_usd)
            > self._settings.BUDGET_MONTHLY_CAP_USD
        ):
            raise BudgetExceededError(
                scope="monthly_hard",
                spent_usd=status.monthly_total_spend_usd,
                limit_usd=self._settings.BUDGET_MONTHLY_CAP_USD,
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
        return status

    async def get_job_tailoring_spend(self, session: AsyncSession, job_id: UUID) -> float:
        """Return total tailoring + gatekeeper spend recorded for `job_id`."""
        stmt = select(func.coalesce(func.sum(SpendLedgerRow.cost_usd), 0.0)).where(
            SpendLedgerRow.job_id == job_id,
            SpendLedgerRow.stage.in_(TAILORING_STAGES),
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

    async def record_spend(
        self,
        session: AsyncSession,
        *,
        service: Literal["llm_cloud", "llm_local", "serper", "resend", "vps_fixed"],
        stage: str,
        model_or_provider: str,
        cost_usd: float,
        job_id: UUID | None = None,
        route: str | None = None,
        recorded_at: datetime | None = None,
    ) -> SpendLedgerRow:
        """Persist a `spend_ledger` entry and increment Prometheus spend telemetry."""
        actual_cost = 0.0 if service == "llm_local" else max(0.0, float(cost_usd))
        row = SpendLedgerRow(
            spend_id=uuid4(),
            job_id=job_id,
            service=service,
            stage=stage,
            model_or_provider=model_or_provider,
            cost_usd=actual_cost,
            recorded_at=recorded_at or datetime.now(UTC),
        )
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
