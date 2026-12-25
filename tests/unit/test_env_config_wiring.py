"""Tests ensuring `.env.example` completeness and `.env` runtime wiring."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import Settings, extract_model_family
from src.core.llm_router import LiteLLMRouter
from src.intelligence.dedup import ThreeLayerDeduplicator

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _parse_env_keys(env_path: Path) -> set[str]:
    keys: set[str] = set()
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _ = line.split("=", 1)
        keys.add(key.strip())
    return keys


def test_env_example_covers_all_settings_fields_and_loads_cleanly() -> None:
    env_example = _REPO_ROOT / ".env.example"
    declared_fields = set(Settings.model_fields.keys())
    example_keys = _parse_env_keys(env_example)

    missing_from_example = sorted(declared_fields - example_keys)
    assert not missing_from_example, (
        f"Settings fields missing from .env.example: {missing_from_example}"
    )

    loaded = Settings(_env_file=env_example)
    assert pytest.approx(17.0) == loaded.BUDGET_VPS_FIXED_MONTHLY_USD


@pytest.mark.asyncio
async def test_dotenv_changes_affect_router_and_deduplicator(tmp_path: Path) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "\n".join(
            [
                "OPENAI_API_KEY=sk-test-openai-from-dotenv",
                "ANTHROPIC_API_KEY=sk-ant-test-from-dotenv",
                "EMPLOYER_COOLDOWN_DAYS=21",
                "BUDGET_VPS_FIXED_MONTHLY_USD=12.50",
                "CLOUD_MINI_MODEL=openai/gpt-4o-mini",
                "NLI_JUDGE_MODEL=anthropic/claude-3-5-haiku-latest",
            ]
        ),
        encoding="utf-8",
    )

    cfg = Settings(_env_file=dotenv_file)
    assert pytest.approx(12.50) == cfg.BUDGET_VPS_FIXED_MONTHLY_USD

    dedup = ThreeLayerDeduplicator(settings=cfg)
    assert dedup._employer_cooldown_days == 21

    budget = MagicMock()
    budget.reserve_cloud_call = AsyncMock(return_value="spend-1")
    budget.settle_reservation = AsyncMock()
    router = LiteLLMRouter(settings=cfg, budget_governor=budget)

    captured_completion: dict[str, object] = {}
    captured_embed: dict[str, object] = {}

    async def fake_acompletion(**kwargs: object) -> object:
        captured_completion.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    async def fake_aembedding(**kwargs: object) -> object:
        captured_embed.update(kwargs)
        return SimpleNamespace(data=[{"embedding": [0.1, 0.2]}])

    session = AsyncMock()
    with (
        patch("src.core.llm_router.litellm.acompletion", side_effect=fake_acompletion),
        patch("src.core.llm_router.litellm.aembedding", side_effect=fake_aembedding),
        patch("src.core.llm_router._lookup_model_token_rates", return_value=(1e-6, 2e-6)),
        patch("src.core.llm_router._compute_settled_cost_usd", return_value=0.001),
    ):
        await router.call_cloud(
            session,
            model=cfg.CLOUD_MINI_MODEL,
            messages=[{"role": "user", "content": "hi"}],
            stage="test",
        )
        assert captured_completion.get("api_key") == "sk-test-openai-from-dotenv"

        await router.call_cloud(
            session,
            model=cfg.NLI_JUDGE_MODEL,
            messages=[{"role": "user", "content": "hi"}],
            stage="test_nli",
        )
        assert captured_completion.get("api_key") == "sk-ant-test-from-dotenv"

        await router.embed_cloud(session, texts=["hello"])
        assert captured_embed.get("api_key") == "sk-test-openai-from-dotenv"


@pytest.mark.asyncio
async def test_gemini_api_key_and_cross_family_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in (
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "CLOUD_MINI_MODEL",
        "TAILOR_MODEL",
        "NLI_JUDGE_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)

    assert extract_model_family("gemini/gemini-4-hydrogen") == "google"
    assert extract_model_family("gemini-4-hydrogen") == "google"

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "\n".join(
            [
                "GEMINI_API_KEY=AIzaTestGeminiKey123456",
                "ANTHROPIC_API_KEY=sk-ant-test-from-dotenv",
                "CLOUD_MINI_MODEL=gemini/gemini-4-hydrogen",
                "TAILOR_MODEL=gemini/gemini-4-hydrogen",
                "NLI_JUDGE_MODEL=anthropic/claude-3-5-haiku-latest",
            ]
        ),
        encoding="utf-8",
    )

    cfg = Settings(_env_file=dotenv_file)
    assert cfg.GEMINI_API_KEY == "AIzaTestGeminiKey123456"

    budget = MagicMock()
    budget.reserve_cloud_call = AsyncMock(return_value="spend-gemini-1")
    budget.settle_reservation = AsyncMock()
    router = LiteLLMRouter(settings=cfg, budget_governor=budget)

    captured_completion: dict[str, object] = {}

    async def fake_acompletion(**kwargs: object) -> object:
        captured_completion.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    session = AsyncMock()
    with (
        patch("src.core.llm_router.litellm.acompletion", side_effect=fake_acompletion),
        patch("src.core.llm_router._lookup_model_token_rates", return_value=(1e-6, 2e-6)),
        patch("src.core.llm_router._compute_settled_cost_usd", return_value=0.001),
    ):
        await router.call_cloud(
            session,
            model=cfg.TAILOR_MODEL,
            messages=[{"role": "user", "content": "hi"}],
            stage="tailor",
        )
        assert captured_completion.get("api_key") == "AIzaTestGeminiKey123456"
        assert captured_completion.get("model") == "gemini/gemini-4-hydrogen"

    same_family_dotenv = tmp_path / ".env.bad"
    same_family_dotenv.write_text(
        "\n".join(
            [
                "TAILOR_MODEL=gemini/gemini-4-hydrogen",
                "NLI_JUDGE_MODEL=gemini-2.5-flash",
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ADR-002 violation"):
        Settings(_env_file=same_family_dotenv)
