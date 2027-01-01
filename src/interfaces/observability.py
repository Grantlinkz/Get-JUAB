"""Observability summary endpoint backed by PostgreSQL funnel, budget, and audit telemetry."""

from __future__ import annotations

import statistics

from fastapi import APIRouter, Depends, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.auth import AuthenticatedTenant, get_current_tenant
from src.core.budget import BudgetGovernor
from src.core.config import Settings
from src.core.db import JobRow, TailoringAuditRow
from src.core.metrics import refresh_jobs_state_metrics
from src.core.schemas.domain import JobState, ObservabilitySummary

router = APIRouter(prefix="/v1/observability", tags=["observability"])


async def compute_funnel_counts(
    session: AsyncSession,
    *,
    user_id: object | None = None,
) -> dict[str, int]:
    """Compute per-state counts across all 21 `JobState` values."""
    counts: dict[str, int] = {state.value: 0 for state in JobState}
    stmt = select(JobRow.state, func.count()).group_by(JobRow.state)
    if user_id is not None:
        stmt = stmt.where(JobRow.user_id == user_id)
    rows = (await session.execute(stmt)).all()
    for state_val, count in rows:
        counts[str(state_val)] = int(count)
    return counts


@router.get("/summary", response_model=ObservabilitySummary)
async def get_observability_summary(
    request: Request,
    tenant: AuthenticatedTenant = Depends(get_current_tenant),  # noqa: B008
) -> ObservabilitySummary:
    """Return pipeline funnel, Budget Governor spend, NLI/fallback rates, and connector health."""
    sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    settings: Settings = request.app.state.settings

    async with sf() as session:
        funnel_counts = await compute_funnel_counts(session, user_id=tenant.user_id)
        refresh_jobs_state_metrics(funnel_counts)

        budget_status = await BudgetGovernor(settings).get_status(session, user_id=tenant.user_id)
        confirmed_count = funnel_counts.get(JobState.CONFIRMED.value, 0)
        cost_per_confirmed = (
            round(budget_status.monthly_total_spend_usd / confirmed_count, 4)
            if confirmed_count > 0
            else None
        )

        audit_stats = (
            await session.execute(
                select(
                    func.count().label("total"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    (TailoringAuditRow.entailment_verdict != "ENTAILED")
                                    & (TailoringAuditRow.numeric_check_passed.is_(True)),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("nli_rejected"),
                    func.coalesce(
                        func.sum(
                            case(
                                (TailoringAuditRow.fallback_to_master.is_(True), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("fallbacks"),
                ).where(TailoringAuditRow.user_id == tenant.user_id)
            )
        ).one()
        total_audits = int(audit_stats.total or 0)
        nli_false_rejection_rate = (
            float(audit_stats.nli_rejected) / total_audits if total_audits > 0 else 0.0
        )
        fallback_to_master_rate = (
            float(audit_stats.fallbacks) / total_audits if total_audits > 0 else 0.0
        )

        dwell_values = [
            float(val)
            for val in (
                await session.execute(
                    select(JobRow.dwell_seconds).where(
                        JobRow.user_id == tenant.user_id,
                        JobRow.dwell_seconds.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
            if val is not None
        ]
        median_dwell = float(statistics.median(dwell_values)) if dwell_values else None

        connector_rows = (
            await session.execute(
                select(JobRow.connector, JobRow.state, func.count())
                .where(JobRow.user_id == tenant.user_id)
                .group_by(JobRow.connector, JobRow.state)
            )
        ).all()
        connector_health: dict[str, dict[str, float | int]] = {}
        for connector, state_val, count in connector_rows:
            conn_name = str(connector)
            entry = connector_health.setdefault(
                conn_name,
                {"total_leads": 0, "confirmed": 0, "submitted": 0, "failed": 0, "expired": 0},
            )
            cnt = int(count)
            entry["total_leads"] = int(entry["total_leads"]) + cnt
            if state_val == JobState.CONFIRMED.value:
                entry["confirmed"] = int(entry["confirmed"]) + cnt
            elif state_val == JobState.SUBMITTED.value:
                entry["submitted"] = int(entry["submitted"]) + cnt
            elif state_val == JobState.FAILED.value:
                entry["failed"] = int(entry["failed"]) + cnt
            elif state_val == JobState.EXPIRED.value:
                entry["expired"] = int(entry["expired"]) + cnt

        return ObservabilitySummary(
            funnel_counts=funnel_counts,
            monthly_spend_usd=round(budget_status.monthly_total_spend_usd, 4),
            daily_spend_usd=round(budget_status.daily_variable_spend_usd, 4),
            daily_tier_b_throttled=budget_status.tier_b_throttled,
            cost_per_confirmed_app_usd=cost_per_confirmed,
            nli_false_rejection_rate=round(nli_false_rejection_rate, 4),
            fallback_to_master_rate=round(fallback_to_master_rate, 4),
            median_dwell_seconds=round(median_dwell, 2) if median_dwell is not None else None,
            connector_health=connector_health,
            candidate_country=tenant.country or settings.CANDIDATE_COUNTRY,
            candidate_timezone=tenant.timezone or settings.CANDIDATE_TIMEZONE,
        )
