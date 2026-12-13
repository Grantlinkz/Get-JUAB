"""12-Factor environment configuration for Get JUAB (get-juab v1.1)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # --- Runtime & Security ---
    ENVIRONMENT: Literal["development", "staging", "production", "test"] = "development"
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    TAILSCALE_BIND_HOST: str = "127.0.0.1"
    AUTO_SUBMIT: bool = False
    DRAIN_TIMEOUT_SECONDS: int = Field(default=30, ge=1, le=60)

    # --- PostgreSQL 16 + pgvector ---
    POSTGRES_USER: str = "juab"
    POSTGRES_PASSWORD: str = "juab_dev_password"
    POSTGRES_DB: str = "juab"
    DATABASE_URL: str = "postgresql+asyncpg://juab:juab_dev_password@localhost:5432/juab"

    # --- Local Workstation Ollama over Tailscale ---
    OLLAMA_TAILSCALE_URL: str = "http://100.64.0.10:11434"
    OLLAMA_MODEL: str = "qwen2.5:14b"
    OLLAMA_TIMEOUT_SECONDS: float = Field(default=3.0, gt=0.0, le=30.0)

    # --- Cloud LLM & Embeddings (LiteLLM) ---
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    EMBEDDING_MODEL: str = "text-embedding-3-small"

    # --- Budget Governor (Hard Cap <= $50/month) ---
    BUDGET_MONTHLY_CAP_USD: float = Field(default=49.00, gt=0.0, le=50.0)
    BUDGET_DAILY_SOFT_USD: float = Field(default=1.10, gt=0.0)
    BUDGET_DAILY_HARD_USD: float = Field(default=1.60, gt=0.0)
    TAILORING_COST_CAP_PER_APP_USD: float = Field(default=0.10, gt=0.0, le=0.50)

    # --- Calibrated Gate Thresholds ---
    GEO_MIN_CONFIDENCE: float = Field(default=0.85, ge=0.0, le=1.0)
    GEO_MIN_UTC1_OVERLAP_HOURS: float = Field(default=3.0, ge=0.0, le=24.0)
    PREFILTER_ARCHETYPE_FLOOR: float = Field(default=0.55, ge=0.0, le=1.0)
    HITL_MAX_DAILY_INTERRUPTS: int = Field(default=12, ge=1, le=50)
    EMPLOYER_COOLDOWN_DAYS: int = Field(default=14, ge=1, le=90)

    # --- Tier B Search & Email (Resend + IMAP) ---
    SERPER_API_KEY: str = ""
    RESEND_API_KEY: str = ""
    RESEND_WEBHOOK_SECRET: str = ""
    RESEND_FROM_EMAIL: str = "apply@apply.yourdomain.com"
    IMAP_HOST: str = "imap.yourdomain.com"
    IMAP_PORT: int = Field(default=993, ge=1, le=65535)
    IMAP_USER: str = "apply@apply.yourdomain.com"
    IMAP_PASSWORD: str = ""

    # --- Isolated Playwright Runner ---
    PLAYWRIGHT_RPC_URL: str = "http://juab-playwright:8100"
    PLAYWRIGHT_RPC_TIMEOUT_SECONDS: int = Field(default=60, ge=5, le=300)

    # --- PII-Free Telegram Summary Bot ---
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    JUAB_WEB_BASE_URL: str = "http://100.64.0.20:3000"

    @model_validator(mode="after")
    def _validate_budget_caps(self) -> "Settings":
        if self.BUDGET_DAILY_SOFT_USD > self.BUDGET_DAILY_HARD_USD:
            raise ValueError("BUDGET_DAILY_SOFT_USD must not exceed BUDGET_DAILY_HARD_USD")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings singleton."""
    return Settings()
