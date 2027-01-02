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
from src.core.config import Settings, extract_model_family, get_settings
from src.core.logging import get_logger

logger = get_logger(__name__)

_LOCAL_FAILOVER_EXCEPTIONS = (
    asyncio.TimeoutError,
    TimeoutError,
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.HTTPError,
    ConnectionError,
    OSError,
)


def is_local_transport_error(exc: BaseException) -> bool:
    """Return True if `exc` indicates local Ollama is unreachable or timed out."""
    if isinstance(exc, _LOCAL_FAILOVER_EXCEPTIONS):
        return True
    litellm_timeout = getattr(litellm, "Timeout", None)
    litellm_conn = getattr(litellm, "APIConnectionError", None)
    litellm_service = getattr(litellm, "ServiceUnavailableError", None)
    extra_types = tuple(
        t for t in (litellm_timeout, litellm_conn, litellm_service) if isinstance(t, type)
    )
    if extra_types and isinstance(exc, extra_types):
        return True
    msg = str(exc).lower()
    return "timeout" in msg or "timed out" in msg or "connection" in msg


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


def _lookup_model_token_rates(model: str) -> tuple[float, float]:
    """Return `(input_cost_per_token, output_cost_per_token)` or raise `ValueError` if unknown."""
    candidates = [model]
    if "/" in model:
        candidates.append(model.split("/", 1)[1])

    for candidate in candidates:
        try:
            info = litellm.get_model_info(candidate)
        except Exception:
            info = None
        if isinstance(info, dict):
            in_rate = info.get("input_cost_per_token")
            out_rate = info.get("output_cost_per_token")
            if (
                isinstance(in_rate, (int, float))
                and isinstance(out_rate, (int, float))
                and in_rate >= 0.0
                and out_rate >= 0.0
            ):
                return float(in_rate), float(out_rate)
        mc_entry = litellm.model_cost.get(candidate)
        if isinstance(mc_entry, dict):
            in_rate = mc_entry.get("input_cost_per_token")
            out_rate = mc_entry.get("output_cost_per_token")
            if (
                isinstance(in_rate, (int, float))
                and isinstance(out_rate, (int, float))
                and in_rate >= 0.0
                and out_rate >= 0.0
            ):
                return float(in_rate), float(out_rate)

    raise ValueError(f"Unknown pricing for cloud model '{model}'")


def estimate_cloud_cost_usd(
    *,
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int,
) -> float:
    """Compute a conservative upper-bound USD cost from input, output limit, and model rates."""
    in_rate, out_rate = _lookup_model_token_rates(model)
    total_chars = sum(len(str(m.get("content", ""))) for m in messages)
    est_input_tokens = max(1, (total_chars // 3) + 64 * max(1, len(messages)))
    est_output_tokens = max(0, int(max_tokens))
    return (est_input_tokens * in_rate) + (est_output_tokens * out_rate)


def _compute_settled_cost_usd(response: Any, model: str) -> float | None:
    """Return exact LiteLLM completion cost, or `None` when settlement data is missing."""
    try:
        cost = litellm.completion_cost(completion_response=response, model=model)
        if isinstance(cost, (int, float)) and cost >= 0.0:
            return float(cost)
    except Exception:
        return None
    return None


class MissingProviderKeyError(RuntimeError):
    """Raised when a `flexible` BYOK tenant lacks the required vendor API key."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(f"Missing BYOK API key for provider '{provider}'")


def _resolve_cloud_api_key(
    settings: Settings,
    model: str,
    *,
    tenant_keys: dict[str, str] | None = None,
    plan: str | None = None,
) -> str | None:
    """Resolve provider API key with plan-aware BYOK precedence (no silent platform fallback)."""
    family = extract_model_family(model)
    provider = "gemini" if family in ("gemini", "google") else family
    if tenant_keys is not None and provider in tenant_keys and tenant_keys[provider].strip():
        return tenant_keys[provider].strip()
    if plan == "flexible" and not settings.ALLOW_PLATFORM_KEY_FALLBACK:
        raise MissingProviderKeyError(provider)
    if family == "openai":
        return settings.OPENAI_API_KEY.strip() or None
    if family == "anthropic":
        return settings.ANTHROPIC_API_KEY.strip() or None
    if family in ("gemini", "google"):
        return settings.GEMINI_API_KEY.strip() or None
    return None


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
        local_model: str | None = None,
        fallback_model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> LLMCallResult:
        """Route strictly via `LLM_ROUTE_MODE` (`cloud` direct or `local` Ollama with no fallback)."""
        effective_fallback = fallback_model or self._settings.CLOUD_MINI_MODEL
        if self._settings.LLM_ROUTE_MODE == "cloud":
            return await self.call_cloud(
                session,
                model=effective_fallback,
                messages=messages,
                stage=stage,
                job_id=job_id,
                trace_id=trace_id,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                route="cloud_direct",
                used_fallback=False,
            )

        raw_local = (local_model or self._settings.OLLAMA_MODEL).strip()
        ollama_model = raw_local if raw_local.startswith("ollama/") else f"ollama/{raw_local}"
        effective_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else self._settings.OLLAMA_TIMEOUT_SECONDS
        )
        return await self._call_ollama(
            session,
            ollama_model=ollama_model,
            messages=messages,
            stage=stage,
            job_id=job_id,
            trace_id=trace_id,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            timeout_seconds=effective_timeout,
        )

    async def _call_ollama(
        self,
        session: AsyncSession,
        *,
        ollama_model: str,
        messages: list[dict[str, str]],
        stage: str,
        job_id: UUID | None = None,
        trace_id: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
        timeout_seconds: float,
    ) -> LLMCallResult:
        """Execute a local Ollama completion at $0.00 cost with no cloud fallback."""
        started = time.perf_counter()
        kwargs: dict[str, Any] = {
            "model": ollama_model,
            "messages": messages,
            "api_base": self._settings.OLLAMA_TAILSCALE_URL,
            "timeout": timeout_seconds,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format

        response = await asyncio.wait_for(
            litellm.acompletion(**kwargs),
            timeout=timeout_seconds,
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
        """Execute a cloud LLM call guarded by `BudgetGovernor` (or local `ollama/` model)."""
        if model.strip().lower().startswith("ollama/"):
            return await self._call_ollama(
                session,
                ollama_model=model.strip(),
                messages=messages,
                stage=stage,
                job_id=job_id,
                trace_id=trace_id,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format=response_format,
                timeout_seconds=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS,
            )

        computed_estimate = estimate_cloud_cost_usd(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
        )
        effective_estimate = max(float(estimated_cost_usd), computed_estimate)
        spend_id = await self._budget.reserve_cloud_call(
            session,
            estimated_cost_usd=effective_estimate,
            stage=stage,
            model_or_provider=model,
            job_id=job_id,
        )

        started = time.perf_counter()
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format
        api_key = _resolve_cloud_api_key(self._settings, model)
        if api_key is not None:
            kwargs["api_key"] = api_key

        try:
            response = await litellm.acompletion(**kwargs)
        except Exception:
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="released",
                stage=stage,
                model_or_provider=model,
                job_id=job_id,
                route=route,
            )
            raise

        duration_ms = (time.perf_counter() - started) * 1000.0
        settled_cost = _compute_settled_cost_usd(response, model)
        if settled_cost is None:
            logger.warning(
                "cloud_spend_needs_reconciliation",
                trace_id=trace_id,
                job_id=str(job_id) if job_id else None,
                stage=stage,
                model=model,
                reserved_usd=round(effective_estimate, 6),
            )
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="needs_reconciliation",
                stage=stage,
                model_or_provider=model,
                job_id=job_id,
                route=route,
            )
            reported_cost = effective_estimate
        else:
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="settled",
                actual_cost_usd=settled_cost,
                stage=stage,
                model_or_provider=model,
                job_id=job_id,
                route=route,
            )
            reported_cost = settled_cost

        logger.info(
            "llm_call_completed",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            stage=stage,
            route=route,
            model=model,
            cost_usd=round(reported_cost, 6),
            duration_ms=round(duration_ms, 2),
        )
        return LLMCallResult(
            content=_extract_content(response),
            model=model,
            route=route,
            cost_usd=reported_cost,
            duration_ms=duration_ms,
            used_fallback=used_fallback,
        )

    async def embed_cloud(
        self,
        session: AsyncSession,
        *,
        texts: list[str],
        model: str | None = None,
        stage: str = "prefilter_embedding",
        job_id: UUID | None = None,
        trace_id: str | None = None,
        estimated_cost_usd: float = 0.0,
    ) -> list[list[float]]:
        """Compute embeddings via LiteLLM, routing to local Ollama or cloud per `LLM_ROUTE_MODE`."""
        if not texts:
            return []

        is_local_route = (model is None and self._settings.LLM_ROUTE_MODE == "local") or (
            model is not None and model.strip().lower().startswith("ollama/")
        )
        if is_local_route:
            raw_embed = (model or self._settings.OLLAMA_EMBEDDING_MODEL).strip()
            ollama_embed_model = (
                raw_embed if raw_embed.startswith("ollama/") else f"ollama/{raw_embed}"
            )
            started = time.perf_counter()
            response = await asyncio.wait_for(
                litellm.aembedding(
                    model=ollama_embed_model,
                    input=texts,
                    api_base=self._settings.OLLAMA_TAILSCALE_URL,
                    timeout=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS,
                ),
                timeout=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS,
            )
            duration_ms = (time.perf_counter() - started) * 1000.0
            vectors = self._parse_embedding_vectors(response, expected_count=len(texts))
            await self._budget.record_spend(
                session,
                service="llm_local",
                stage=stage,
                model_or_provider=ollama_embed_model,
                cost_usd=0.0,
                job_id=job_id,
                route="local_ollama",
            )
            logger.info(
                "embedding_call_completed",
                trace_id=trace_id,
                job_id=str(job_id) if job_id else None,
                stage=stage,
                route="local_ollama",
                model=ollama_embed_model,
                count=len(vectors),
                cost_usd=0.0,
                duration_ms=round(duration_ms, 2),
            )
            return vectors

        embed_model = model or self._settings.EMBEDDING_MODEL
        in_rate, _ = _lookup_model_token_rates(embed_model)
        total_chars = sum(len(t) for t in texts)
        est_input_tokens = max(1, (total_chars // 3) + 16 * len(texts))
        computed_estimate = est_input_tokens * in_rate
        effective_estimate = max(float(estimated_cost_usd), computed_estimate)

        spend_id = await self._budget.reserve_cloud_call(
            session,
            estimated_cost_usd=effective_estimate,
            stage=stage,
            model_or_provider=embed_model,
            job_id=job_id,
        )

        started = time.perf_counter()
        embed_kwargs: dict[str, Any] = {"model": embed_model, "input": texts}
        api_key = _resolve_cloud_api_key(self._settings, embed_model)
        if api_key is not None:
            embed_kwargs["api_key"] = api_key
        try:
            response = await litellm.aembedding(**embed_kwargs)
        except Exception:
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="released",
                stage=stage,
                model_or_provider=embed_model,
                job_id=job_id,
                route="llm_cloud",
            )
            raise

        duration_ms = (time.perf_counter() - started) * 1000.0
        settled_cost = _compute_settled_cost_usd(response, embed_model)
        if settled_cost is None:
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="needs_reconciliation",
                stage=stage,
                model_or_provider=embed_model,
                job_id=job_id,
                route="llm_cloud",
            )
            reported_cost = effective_estimate
        else:
            await self._budget.settle_reservation(
                session,
                spend_id=spend_id,
                status="settled",
                actual_cost_usd=settled_cost,
                stage=stage,
                model_or_provider=embed_model,
                job_id=job_id,
                route="llm_cloud",
            )
            reported_cost = settled_cost

        vectors = self._parse_embedding_vectors(response, expected_count=len(texts))

        logger.info(
            "embedding_call_completed",
            trace_id=trace_id,
            job_id=str(job_id) if job_id else None,
            stage=stage,
            route="llm_cloud",
            model=embed_model,
            count=len(vectors),
            cost_usd=round(reported_cost, 6),
            duration_ms=round(duration_ms, 2),
        )
        return vectors

    @staticmethod
    def _parse_embedding_vectors(response: Any, *, expected_count: int) -> list[list[float]]:
        data = getattr(response, "data", None)
        if not isinstance(data, list) or len(data) != expected_count:
            raise ValueError("Embedding response data count does not match input texts")

        vectors: list[list[float]] = []
        for item in data:
            emb = item["embedding"] if isinstance(item, dict) else getattr(item, "embedding", None)
            if not isinstance(emb, list):
                raise ValueError("Invalid embedding vector in LiteLLM response")
            vectors.append([float(v) for v in emb])
        return vectors
