"""Unit tests for 12-factor Settings configuration."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from src.core.config import Settings


def test_settings_calibrated_defaults() -> None:
    """Verify CI-safe calibrated defaults when .env is absent."""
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
    """Every variable in .env.example must be declared on Settings."""
    env_example = Path(".env.example").read_text(encoding="utf-8")
    keys: set[str] = set()
    for line in env_example.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        keys.add(key)

    declared_fields = set(Settings.model_fields.keys())
    missing = keys - declared_fields
    assert not missing, f".env.example keys missing from Settings: {sorted(missing)}"
