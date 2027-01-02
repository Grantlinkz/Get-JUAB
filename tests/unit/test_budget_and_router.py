"""Unit tests for BudgetGovernor, LiteLLMRouter failover, and ADR-002 config."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from src.core.budget import BudgetExceededError, BudgetGovernor
from src.core.config import Settings
from src.core.llm_router import LiteLLMRouter


def _mock_session_with_scalars(values: list[float]) -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    results = []
    for v in values:
        res = MagicMock()
        res.scalar_one.return_value = v
        results.append(res)
    session.execute = AsyncMock(side_effect=results)
    return session


def test_adr002_cross_family_model_validation() -> None:
    with pytest.raises(ValueError, match="ADR-002"):
        Settings(
            TAILOR_MODEL="openai/gpt-4o-mini",
            NLI_JUDGE_MODEL="openai/gpt-4o",
            _env_file=None,
        )
    valid = Settings(
        TAILOR_MODEL="openai/gpt-4o-mini",
        NLI_JUDGE_MODEL="anthropic/claude-3-5-haiku-latest",
        _env_file=None,
    )
    assert valid.TAILOR_MODEL == "openai/gpt-4o-mini"


@pytest.mark.asyncio
async def test_budget_governor_soft_hard_and_per_app_caps() -> None:
    settings = Settings(AUTH_MODE="single_tenant", _env_file=None)
    gov = BudgetGovernor(settings)

    # Daily variable >= 1.10 triggers tier_b_throttled, < 1.60 allows cloud calls
    session_soft = _mock_session_with_scalars([1.15, 18.15])
    status = await gov.get_status(session_soft, now=datetime(2026, 12, 13, 12, 0, tzinfo=UTC))
    assert status.tier_b_throttled is True
    assert status.daily_hard_exceeded is False
    assert status.monthly_hard_exceeded is False

    # Daily variable >= 1.60 raises BudgetExceededError(scope="daily_hard")
    session_daily_hard = _mock_session_with_scalars([1.65, 20.0])
    with pytest.raises(BudgetExceededError) as exc_daily:
        await gov.check_cloud_call_allowed(session_daily_hard)
    assert exc_daily.value.scope == "daily_hard"

    # Monthly total >= 49.00 in single_tenant mode raises BudgetExceededError(scope="monthly_hard")
    session_monthly_hard = _mock_session_with_scalars([0.50, 49.00])
    with pytest.raises(BudgetExceededError) as exc_monthly:
        await gov.check_cloud_call_allowed(session_monthly_hard)
    assert exc_monthly.value.scope == "monthly_hard"

    # Clerk mode uses PLATFORM_MONTHLY_BUDGET_CAP_USD (default $50.00)
    clerk_gov = BudgetGovernor(
        Settings(AUTH_MODE="clerk", PLATFORM_MONTHLY_BUDGET_CAP_USD=50.0, _env_file=None)
    )
    clerk_below_cap = _mock_session_with_scalars([0.50, 49.00])
    clerk_status = await clerk_gov.check_cloud_call_allowed(clerk_below_cap)
    assert clerk_status.monthly_hard_exceeded is False

    clerk_at_cap = _mock_session_with_scalars([0.50, 50.00])
    with pytest.raises(BudgetExceededError) as exc_clerk_monthly:
        await clerk_gov.check_cloud_call_allowed(clerk_at_cap)
    assert exc_clerk_monthly.value.scope == "monthly_hard"

    # Per-app tailoring cap >= 0.10 raises BudgetExceededError(scope="per_app")
    session_app = _mock_session_with_scalars([0.10])
    with pytest.raises(BudgetExceededError) as exc_app:
        await gov.check_tailoring_app_cap(session_app, uuid4())
    assert exc_app.value.scope == "per_app"


@pytest.mark.asyncio
async def test_litellm_router_cloud_direct_and_local_strict_no_fallback() -> None:
    """`cloud` mode skips Ollama (`cloud_direct`); `local` mode raises without cloud fallback."""
    cloud_settings = Settings(LLM_ROUTE_MODE="cloud", _env_file=None)
    cloud_router = LiteLLMRouter(
        settings=cloud_settings, budget_governor=BudgetGovernor(cloud_settings)
    )
    session_cloud = _mock_session_with_scalars([0.1, 10.0])

    cloud_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
    )
    called_models: list[str] = []

    async def fake_acompletion(**kwargs: object) -> object:
        model = str(kwargs.get("model", ""))
        called_models.append(model)
        if model.startswith("ollama/"):
            await asyncio.sleep(0.2)
        return cloud_resp

    with (
        patch("src.core.llm_router.litellm.acompletion", side_effect=fake_acompletion),
        patch("src.core.llm_router.litellm.completion_cost", return_value=0.0005),
    ):
        res = await cloud_router.call_local_first(
            session_cloud,
            messages=[{"role": "user", "content": "triage"}],
            stage="triage",
            trace_id="trace-1",
        )

    assert res.used_fallback is False
    assert res.model == cloud_settings.CLOUD_MINI_MODEL
    assert res.route == "cloud_direct"
    assert res.cost_usd == 0.0005
    assert called_models == [cloud_settings.CLOUD_MINI_MODEL]

    local_settings = Settings(
        LLM_ROUTE_MODE="local",
        OLLAMA_TIMEOUT_SECONDS=0.05,
        _env_file=None,
    )
    local_router = LiteLLMRouter(
        settings=local_settings, budget_governor=BudgetGovernor(local_settings)
    )
    session_local = _mock_session_with_scalars([0.1, 10.0])
    called_models.clear()

    with (
        patch("src.core.llm_router.litellm.acompletion", side_effect=fake_acompletion),
        pytest.raises((asyncio.TimeoutError, TimeoutError)),
    ):
        await local_router.call_local_first(
            session_local,
            messages=[{"role": "user", "content": "triage"}],
            stage="triage",
            trace_id="trace-2",
        )

    assert called_models == [f"ollama/{local_settings.OLLAMA_MODEL}"]
