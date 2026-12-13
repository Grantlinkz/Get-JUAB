"""LiteLLM async router with Tailscale Ollama > 3s failover and Budget Governor enforcement."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import litellm
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.budget import BudgetGovernor
from src.core.config import Settings, get_settings
from src.core.logging import get_logger

logger = get_logger(__name__)

_LOCAL_FAILOVER_EXCEPTIONS = (
    asyncio.TimeoutError,
    TimeoutError,
    httpx.TimeoutException,
    httpx.ConnectError,
    ConnectionError,
    OSError,
)


@dataclass(frozen=True, slots=True)
class LLMCallResult:
    """Structured result from `LiteLLMRouter`."""

    content: str
    model: str
    route: str
    cost_usd: float
    duration_ms: float
    used_fallback: bool = False


def _extract_content(response: Any) -> str:
    choices = getattr(response, "choices", None)
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    if message is None:
        return ""
    content = getattr(message, "content", None)
    return str(content) if content is not None else ""


def _compute_cost_usd(response: Any, model: str) -> float:
    try:
        cost = litellm.completion_cost(completion_response=response, model=model)
        if isinstance(cost, (int, float)) and cost >= 0.0:
            return float(cost)
    except Exception:
        pass
    usage = getattr(response, "usage", None)
    if usage is not None:
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        # Conservative fallback pricing ($0.60 / 1M blended) when model is absent from litellm table.
        return ((prompt_tokens + completion_tokens) / 1_000_000.0) * 0.60
    return 0.0


class LiteLLMRouter:
    """Async LLM router enforcing local-first failover and Budget Governor caps."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        budget_governor: BudgetGovernor | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._budget = budget_governor or BudgetGovernor(self._settings)

    async def call_local_first(
        self,
        session: AsyncSession,
        *,
        messages: list[dict[str, str]],
        stage: str,
        job_id: UUID | None = None,
        trace_id: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> LLMCallResult:
        """Try Tailscale Ollama with `OLLAMA_TIMEOUT_SECONDS`; failover to `CLOUD_MINI_MODEL`."""
        ollama_model = (
            self._settings.OLLAMA_MODEL
            if self._settings.OLLAMA_MODEL.startswith("ollama/")
            else f"ollama/{self._settings.OLLAMA_MODEL}"
        )
        started = time.perf_counter()
        try:
            kwargs: dict[str, Any] = {
                "model": ollama_model,
                "messages": messages,
                "api_base": self._settings.OLLAMA_TAILSCALE_URL,
                "timeout": self._settings.OLLAMA_TIMEOUT_SECONDS,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if response_format is not None:
                kwargs["response_format"] = response_format

            response = await asyncio.wait_for(
                litellm.acompletion(**kwargs),
                timeout=self._settings.OLLAMA_TIMEOUT_SECONDS,
            )
            duration_ms = (time.perf_counter() - started) * 1000.0
            await self._budget.record_spend(
                session,
                service="llm_local",
                stage=stage,
                model_or_provider=ollama_model,
                cost_usd=0.0,
                job_id=job_id,
                route="local_ollama",
            )
            logger.info(
                "llm_call_completed",
                trace_id=trace_id,
                job_id=str(job_id) if job_id else None,
                stage=stage,
                route="local_ollama",
                model=ollama_model,
                cost_usd=0.0,
                duration_ms=round(duration_ms, 2),
            )
            return LLMCallResult(
                content=_extract_content(response),
                model=ollama_model,
                route="local_ollama",
                cost_usd=0.0,
                duration_ms=duration_ms,
                used_fallback=False,
            )
        except Exception as exc:
            if (
                not isinstance(exc, _LOCAL_FAILOVER_EXCEPTIONS)
                and "timeout" not in str(exc).lower()
            ):
                raise
            logger.warning(
                "ollama_failover_to_cloud_mini",
                trace_id=trace_id,
                job_id=str(job_id) if job_id else None,
                stage=stage,
                timeout_seconds=self._settings.OLLAMA_TIMEOUT_SECONDS,
                error_type=type(exc).__name__,
            )
            return await self.call_cloud(
                session,
                model=self._settings.CLOUD_MINI_MODEL,
                messages=messages,
                stage=stage,
                job_id=job_id,
                trace_id=trace_id,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                route="cloud_mini_fallback",
                used_fallback=True,
            )

    async def call_cloud(
        self,
        session: AsyncSession,
        *,
        model: str,
        messages: list[dict[str, str]],
        stage: str,
        job_id: UUID | None = None,
        trace_id: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
        route: str = "cloud",
        used_fallback: bool = False,
        estimated_cost_usd: float = 0.0,
    ) -> LLMCallResult:
        """Execute a cloud LLM call guarded by `BudgetGovernor`."""
        await self._budget.check_cloud_call_allowed(session, estimated_cost_usd=estimated_cost_usd)

        started = time.perf_counter()
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format

        response = await litellm.acompletion(**kwargs)
        duration_ms = (time.perf_counter() - started) * 1000.0
        cost_usd = _compute_cost_usd(response, model)

        await self._budget.record_spend(
            session,
            service="llm_cloud",
            stage=stage,
            model_or_provider=model,
            cost_usd=cost_usd,
            job_id=job_id,
            route=route,
        )
        logger.info(
            "llm_call_completed",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            stage=stage,
            route=route,
            model=model,
            cost_usd=round(cost_usd, 6),
            duration_ms=round(duration_ms, 2),
        )
        return LLMCallResult(
            content=_extract_content(response),
            model=model,
            route=route,
            cost_usd=cost_usd,
            duration_ms=duration_ms,
            used_fallback=used_fallback,
        )
