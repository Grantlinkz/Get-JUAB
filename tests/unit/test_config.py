"""Unit tests for 12-factor Settings configuration."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from src.core.config import WEB_ONLY_ENV_KEYS, Settings, extract_model_family


def test_settings_calibrated_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify CI-safe calibrated defaults when .env and process env overrides are absent."""
    for key in Settings.model_fields:
        monkeypatch.delenv(key, raising=False)
    settings = Settings(_env_file=None)
    assert settings.AUTO_SUBMIT is False
    assert settings.GEO_MIN_CONFIDENCE == 0.85
    assert settings.GEO_MIN_UTC1_OVERLAP_HOURS == 3.0
    assert settings.PREFILTER_ARCHETYPE_FLOOR == 0.55
    assert settings.HITL_MAX_DAILY_INTERRUPTS == 12
    assert settings.EMPLOYER_COOLDOWN_DAYS == 14
    assert settings.BUDGET_MONTHLY_CAP_USD == 49.00
    assert settings.BUDGET_DAILY_SOFT_USD == 1.10
    assert settings.BUDGET_DAILY_HARD_USD == 1.60
    assert settings.TAILORING_COST_CAP_PER_APP_USD == 0.10
    assert settings.DRAIN_TIMEOUT_SECONDS == 30


def test_settings_rejects_soft_cap_above_hard_cap() -> None:
    """Soft daily cap must not exceed hard daily cap."""
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            BUDGET_DAILY_SOFT_USD=2.00,
            BUDGET_DAILY_HARD_USD=1.60,
        )


def test_env_example_keys_are_all_declared_in_settings() -> None:
    """Every variable in .env.example must be declared on Settings or exempted as web-only."""
    env_example = Path(".env.example").read_text(encoding="utf-8")
    keys: set[str] = set()
    for line in env_example.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        keys.add(key)

    declared_fields = set(Settings.model_fields.keys())
    missing = keys - declared_fields - WEB_ONLY_ENV_KEYS
    assert not missing, f".env.example keys missing from Settings: {sorted(missing)}"


def test_settings_drain_timeout_and_finite_daily_caps() -> None:
    """DRAIN_TIMEOUT_SECONDS is capped at 30s and daily budget caps reject non-finite values."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, DRAIN_TIMEOUT_SECONDS=31)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, BUDGET_DAILY_SOFT_USD=float("inf"))

    with pytest.raises(ValidationError):
        Settings(_env_file=None, BUDGET_DAILY_HARD_USD=float("nan"))


def test_settings_rejects_unknown_dotenv_keys_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown keys in .env fail explicitly while unrelated process env vars are ignored."""
    monkeypatch.setenv("UNRELATED_PROCESS_ENV_VAR", "ignored-value")
    valid_env = tmp_path / ".env.valid"
    valid_env.write_text("GEO_MIN_CONFIDENCE=0.9\n", encoding="utf-8")
    loaded = Settings(_env_file=valid_env)
    assert loaded.GEO_MIN_CONFIDENCE == 0.9

    typo_env = tmp_path / ".env.typo"
    typo_env.write_text("GEO_MIN_CONFIDNCE=0.9\n", encoding="utf-8")
    with pytest.raises(ValueError, match="GEO_MIN_CONFIDNCE"):
        Settings(_env_file=typo_env)


def test_extract_model_family_and_local_cross_family_validation() -> None:
    """Local ollama/ and unprefixed models classify by base family and enforce ADR-002."""
    assert extract_model_family("ollama/qwen2.5:14b") == "qwen"
    assert extract_model_family("qwen2.5:14b") == "qwen"
    assert extract_model_family("ollama/llama3.1:8b-instruct") == "meta"
    assert extract_model_family("ollama/mistral:7b") == "mistral"
    assert extract_model_family("ollama/gemma2:9b") == "google"

    # Distinct local families pass
    ok = Settings(
        _env_file=None,
        LLM_ROUTE_MODE="local",
        OLLAMA_MODEL="qwen2.5:14b",
        OLLAMA_NLI_MODEL="ollama/llama3.1:8b",
    )
    assert ok.LLM_ROUTE_MODE == "local"

    # Same-family OLLAMA_MODEL and OLLAMA_NLI_MODEL fail ADR-002
    with pytest.raises(ValueError, match="ADR-002"):
        Settings(
            _env_file=None,
            LLM_ROUTE_MODE="local",
            OLLAMA_MODEL="qwen2.5:14b",
            OLLAMA_NLI_MODEL="ollama/qwen2.5:7b",
        )

    # Same-family OLLAMA_MODEL and NLI_JUDGE_MODEL in local mode fail ADR-002
    with pytest.raises(ValueError, match="ADR-002"):
        Settings(
            _env_file=None,
            LLM_ROUTE_MODE="local",
            OLLAMA_MODEL="qwen2.5:14b",
            OLLAMA_NLI_MODEL="",
            NLI_JUDGE_MODEL="ollama/qwen2.5:7b",
        )


def test_settings_global_candidate_profile_and_aliases() -> None:
    """Validate global candidate timezone, working hours, board toggles, and UTC+1 alias."""
    cfg = Settings(
        _env_file=None,
        CANDIDATE_COUNTRY="de",
        CANDIDATE_TIMEZONE="Europe/Berlin",
        CANDIDATE_WORKING_HOURS="08:30-17:30",
        GEO_MIN_TIMEZONE_OVERLAP_HOURS=4.5,
        ENABLED_NICHE_BOARDS="trulyremotework, trulyremote",  # type: ignore[arg-type]
    )
    assert cfg.CANDIDATE_COUNTRY == "DE"
    assert cfg.CANDIDATE_TIMEZONE == "Europe/Berlin"
    assert cfg.CANDIDATE_WORKING_HOURS == "08:30-17:30"
    assert cfg.GEO_MIN_TIMEZONE_OVERLAP_HOURS == 4.5
    assert cfg.GEO_MIN_UTC1_OVERLAP_HOURS == 4.5
    assert cfg.ENABLED_NICHE_BOARDS == ("trulyremotework", "trulyremote")

    # Backward-compatible GEO_MIN_UTC1_OVERLAP_HOURS alias
    legacy = Settings(_env_file=None, GEO_MIN_UTC1_OVERLAP_HOURS=5.0)
    assert legacy.GEO_MIN_TIMEZONE_OVERLAP_HOURS == 5.0

    # Invalid IANA timezone rejected
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CANDIDATE_TIMEZONE="Mars/Olympus_Mons")

    # Invalid working hours rejected
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CANDIDATE_WORKING_HOURS="18:00-09:00")
