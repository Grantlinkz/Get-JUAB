"""12-Factor environment configuration for Get JUAB (get-juab v1.1)."""

import json
import re
from functools import lru_cache
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# Frontend-only (`juab-web`) environment variables permitted in a shared root `.env` file.
WEB_ONLY_ENV_KEYS: frozenset[str] = frozenset(
    {
        "NEXT_PUBLIC_API_BASE_URL",
        "NEXT_PUBLIC_AUTH_MODE",
        "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY",
        "CLERK_SECRET_KEY",
        "NEXT_PUBLIC_CLERK_SIGN_IN_URL",
        "NEXT_PUBLIC_CLERK_SIGN_UP_URL",
        "NEXT_PUBLIC_CLERK_AFTER_SIGN_IN_URL",
        "NEXT_PUBLIC_CLERK_AFTER_SIGN_UP_URL",
        "INTERNAL_API_BASE_URL",
    }
)


class _StrictDotEnvSettingsSource(DotEnvSettingsSource):
    """Dotenv source that rejects unknown keys while leaving process env vars ignored."""

    def __call__(self) -> dict[str, Any]:
        declared = set(self.settings_cls.model_fields.keys())
        allowed = declared | WEB_ONLY_ENV_KEYS
        unknown = sorted(key for key in self.env_vars if key not in allowed)
        if unknown:
            raise ValueError(f"Unknown keys in dotenv file: {', '.join(unknown)}")
        return super().__call__()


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
    DRAIN_TIMEOUT_SECONDS: int = Field(default=30, ge=1, le=30)

    # --- PostgreSQL 16 + pgvector ---
    POSTGRES_USER: str = "juab"
    POSTGRES_PASSWORD: str = "juab_dev_password"
    POSTGRES_DB: str = "juab"
    DATABASE_URL: str = "postgresql+asyncpg://juab:juab_dev_password@localhost:5432/juab"

    # --- Local Workstation Ollama over Tailscale ---
    LLM_ROUTE_MODE: Literal["local", "cloud"] = "cloud"
    OLLAMA_TAILSCALE_URL: str = "http://100.64.0.10:11434"
    OLLAMA_MODEL: str = "qwen2.5:14b"
    OLLAMA_TIMEOUT_SECONDS: float = Field(default=3.0, gt=0.0, le=30.0)
    OLLAMA_TAILOR_TIMEOUT_SECONDS: float = Field(default=20.0, gt=0.0, le=120.0)
    OLLAMA_EMBEDDING_MODEL: str = "ollama/nomic-embed-text"
    OLLAMA_NLI_MODEL: str = ""

    # --- Cloud LLM & Embeddings (LiteLLM) ---
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    EMBEDDING_MODEL: str = "text-embedding-3-small"
    CLOUD_MINI_MODEL: str = "openai/gpt-4o-mini"
    TAILOR_MODEL: str = "openai/gpt-4o-mini"
    NLI_JUDGE_MODEL: str = "anthropic/claude-3-5-haiku-latest"

    # --- Budget Governor (Hard Cap <= $50/month in single_tenant mode) ---
    BUDGET_MONTHLY_CAP_USD: float = Field(default=49.00, gt=0.0, allow_inf_nan=False)
    BUDGET_VPS_FIXED_MONTHLY_USD: float = Field(default=17.00, ge=0.0, le=50.0)
    BUDGET_DAILY_SOFT_USD: float = Field(default=1.10, gt=0.0, allow_inf_nan=False)
    BUDGET_DAILY_HARD_USD: float = Field(default=1.60, gt=0.0, allow_inf_nan=False)
    TAILORING_COST_CAP_PER_APP_USD: float = Field(default=0.10, gt=0.0, le=0.50)

    # --- Global Candidate Profile & Regional Connectors ---
    CANDIDATE_COUNTRY: str = Field(default="NG", min_length=2, max_length=2)
    CANDIDATE_TIMEZONE: str = Field(default="Africa/Lagos")
    CANDIDATE_WORKING_HOURS: str = Field(default="09:00-18:00")
    ENABLED_NICHE_BOARDS: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("trulyremotework", "trulyremote", "myjobmag", "jobberman")
    )

    # --- Calibrated Gate Thresholds ---
    GEO_MIN_CONFIDENCE: float = Field(default=0.85, ge=0.0, le=1.0)
    GEO_MIN_TIMEZONE_OVERLAP_HOURS: float = Field(default=3.0, ge=0.0, le=24.0)
    GEO_MIN_UTC1_OVERLAP_HOURS: float = Field(default=3.0, ge=0.0, le=24.0)
    PREFILTER_ARCHETYPE_FLOOR: float = Field(default=0.55, ge=0.0, le=1.0)
    HITL_PREAPPROVAL_GATE: float = Field(default=0.72, ge=0.0, le=1.0)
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

    # --- Temporary Email Transport Toggle (set EMAIL_TRANSPORT=resend to disable) ---
    EMAIL_TRANSPORT: Literal["resend", "gmail_smtp"] = "resend"
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = Field(default=465, ge=1, le=65535)
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""

    # --- Isolated Playwright Runner ---
    PLAYWRIGHT_RPC_URL: str = "http://juab-playwright:8100"
    PLAYWRIGHT_RPC_TIMEOUT_SECONDS: int = Field(default=90, ge=5, le=300)
    PLAYWRIGHT_RPC_SECRET: str = ""
    PLAYWRIGHT_DAILY_CAP_FLEX_T3: int = Field(default=8, ge=0, le=100)
    PLAYWRIGHT_DAILY_CAP_FLEX_T12: int = Field(default=15, ge=0, le=100)
    PLAYWRIGHT_DAILY_CAP_MANAGED: int = Field(default=20, ge=0, le=100)
    PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD: float = Field(default=5.00, gt=0.0, allow_inf_nan=False)
    PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD: float = Field(default=0.000025, gt=0.0)
    PLAYWRIGHT_BURST_MAX_SUBMITS: int = Field(default=3, ge=1, le=20)
    PLAYWRIGHT_BURST_WINDOW_SECONDS: int = Field(default=600, ge=60, le=3600)
    JUAB_HANDOFF_BASE_URL: str = ""

    # --- PII-Free Telegram Summary Bot ---
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    JUAB_WEB_BASE_URL: str = "http://100.64.0.20:3000"

    # --- Telegram Group Job Ingestion (tier_c / Safe Bot) ---
    TELEGRAM_INGEST_ENABLED: bool = False
    TELEGRAM_INGEST_BOT_TOKEN: str = ""
    TELEGRAM_INGEST_CHAT_IDS: str = ""
    TELEGRAM_ALLOWED_SENDER_IDS: str = ""

    # --- Channel Resolution & Universal Form-Fill (ADR-010) ---
    CHANNEL_RESOLVER_ENABLE_SEARCH: bool = False
    GENERIC_FORM_ENABLED: bool = False
    GENERIC_FORM_LLM_MAPPING: bool = True

    # --- Clerk Auth, Multi-Tenancy & BYOK Vault (v1.2a / ADR-011) ---
    AUTH_MODE: Literal["single_tenant", "clerk"] = "clerk"
    CLERK_ISSUER: str = ""
    CLERK_JWKS_URL: str = ""
    CLERK_AUTHORIZED_PARTIES: str = ""
    CLERK_WEBHOOK_SECRET: str = ""
    BYOK_MASTER_KEY: str = ""
    BYOK_PREVIOUS_MASTER_KEYS: str = ""
    BYOK_KEY_VERSION: int = Field(default=1, ge=1)
    ALLOW_PLATFORM_KEY_FALLBACK: bool = False
    PLATFORM_MONTHLY_BUDGET_CAP_USD: float = Field(default=50.0, gt=0.0)
    BYOK_ALLOWED_PROVIDERS: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("openai", "anthropic", "gemini")
    )
    DEFAULT_LEGACY_TENANT_ID: str = "00000000-0000-0000-0000-000000000001"
    PLAYWRIGHT_MAX_CONCURRENCY: int = Field(default=1, ge=1, le=20)
    PLAYWRIGHT_RPC_MODE: Literal["local", "serverless"] = "local"
    INTERNAL_ADMIN_BIND_HOST: str = "127.0.0.1"
    INTERNAL_ADMIN_PORT: int = Field(default=8001, ge=1, le=65535)

    # --- Billing, PPP & FX Drift Alerts (v1.2b / ADR-012) ---
    FREE_TIER_ANNUAL_APP_QUOTA: int = Field(default=15, ge=0)
    MANAGED_PAYMENT_FEES_USD: float = Field(default=0.40, ge=0.0)
    MANAGED_INFRA_FLOOR_USD: float = Field(default=1.60, ge=0.0)
    MANAGED_ALL_IN_COST_PER_APP_USD: float = Field(default=0.15, gt=0.0)
    PADDLE_API_KEY: str = ""
    PADDLE_WEBHOOK_SECRET: str = ""
    PADDLE_ENV: Literal["sandbox", "production"] = "sandbox"
    PAYSTACK_SECRET_KEY: str = ""
    FLUTTERWAVE_SECRET_KEY: str = ""
    FLUTTERWAVE_VERIF_HASH: str = ""
    OPERATOR_ALERT_EMAIL: str = ""
    FX_RATES_API_URL: str = "https://open.er-api.com/v6/latest/USD"
    FX_DRIFT_THRESHOLD: float = Field(default=0.15, gt=0.0, lt=1.0)
    ADMIN_CLERK_USER_IDS: str = ""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        strict_dotenv: PydanticBaseSettingsSource = dotenv_settings
        if isinstance(dotenv_settings, DotEnvSettingsSource):
            strict_dotenv = _StrictDotEnvSettingsSource(
                settings_cls,
                env_file=dotenv_settings.env_file,
                env_file_encoding=dotenv_settings.env_file_encoding,
                case_sensitive=dotenv_settings.case_sensitive,
                env_prefix=dotenv_settings.env_prefix,
                env_nested_delimiter=dotenv_settings.env_nested_delimiter,
                env_ignore_empty=dotenv_settings.env_ignore_empty,
                env_parse_none_str=dotenv_settings.env_parse_none_str,
                env_parse_enums=dotenv_settings.env_parse_enums,
            )
        return (init_settings, env_settings, strict_dotenv, file_secret_settings)

    @field_validator("CANDIDATE_COUNTRY")
    @classmethod
    def _validate_candidate_country(cls, value: str) -> str:
        normalized = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", normalized):
            raise ValueError("CANDIDATE_COUNTRY must be a 2-letter ISO 3166-1 alpha-2 code")
        return normalized

    @field_validator("CANDIDATE_TIMEZONE")
    @classmethod
    def _validate_candidate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        try:
            ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Invalid IANA timezone for CANDIDATE_TIMEZONE: {cleaned!r}") from exc
        return cleaned

    @field_validator("CANDIDATE_WORKING_HOURS")
    @classmethod
    def _validate_candidate_working_hours(cls, value: str) -> str:
        cleaned = value.strip()
        match = re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", cleaned)
        if not match:
            raise ValueError("CANDIDATE_WORKING_HOURS must match HH:MM-HH:MM (e.g. 09:00-18:00)")
        sh, sm, eh, em = (int(g) for g in match.groups())
        if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
            raise ValueError("CANDIDATE_WORKING_HOURS contains out-of-range hour or minute")
        if (sh * 60 + sm) >= (eh * 60 + em):
            raise ValueError("CANDIDATE_WORKING_HOURS start must precede end")
        return cleaned

    @field_validator("ENABLED_NICHE_BOARDS", mode="before")
    @classmethod
    def _normalize_enabled_niche_boards(cls, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ()
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("ENABLED_NICHE_BOARDS JSON value must be a list")
                return tuple(str(item).strip().lower() for item in parsed if str(item).strip())
            return tuple(part.strip().lower() for part in stripped.split(",") if part.strip())
        if isinstance(value, (list, tuple, set)):
            return tuple(str(item).strip().lower() for item in value if str(item).strip())
        raise ValueError("ENABLED_NICHE_BOARDS must be a comma-separated string or list")

    @model_validator(mode="after")
    def _sync_timezone_overlap_alias(self) -> "Settings":
        if (
            "GEO_MIN_UTC1_OVERLAP_HOURS" in self.model_fields_set
            and "GEO_MIN_TIMEZONE_OVERLAP_HOURS" not in self.model_fields_set
        ):
            self.GEO_MIN_TIMEZONE_OVERLAP_HOURS = self.GEO_MIN_UTC1_OVERLAP_HOURS
        else:
            self.GEO_MIN_UTC1_OVERLAP_HOURS = self.GEO_MIN_TIMEZONE_OVERLAP_HOURS
        return self

    @model_validator(mode="after")
    def _validate_budget_caps(self) -> "Settings":
        if self.BUDGET_DAILY_SOFT_USD > self.BUDGET_DAILY_HARD_USD:
            raise ValueError("BUDGET_DAILY_SOFT_USD must not exceed BUDGET_DAILY_HARD_USD")
        if self.AUTH_MODE == "single_tenant":
            if self.BUDGET_MONTHLY_CAP_USD > 50.0:
                raise ValueError(
                    "BUDGET_MONTHLY_CAP_USD must be <= 50.0 when AUTH_MODE='single_tenant'"
                )
            if self.PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD > 50.0:
                raise ValueError(
                    "PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD must be <= 50.0 "
                    "when AUTH_MODE='single_tenant'"
                )
        return self

    @model_validator(mode="after")
    def _validate_cross_family_models(self) -> "Settings":
        tailor_family = extract_model_family(self.TAILOR_MODEL)
        judge_family = extract_model_family(self.NLI_JUDGE_MODEL)
        if tailor_family == judge_family:
            raise ValueError(
                "ADR-002 violation: TAILOR_MODEL and NLI_JUDGE_MODEL must belong to "
                f"distinct model families (both resolved to '{tailor_family}')"
            )
        ollama_family = extract_model_family(self.OLLAMA_MODEL)
        ollama_nli = self.OLLAMA_NLI_MODEL.strip()
        if ollama_nli:
            ollama_nli_family = extract_model_family(ollama_nli)
            if ollama_nli_family == ollama_family:
                raise ValueError(
                    "ADR-002 violation: OLLAMA_MODEL and OLLAMA_NLI_MODEL must belong to "
                    f"distinct model families (both resolved to '{ollama_nli_family}')"
                )
            if ollama_nli_family == tailor_family:
                raise ValueError(
                    "ADR-002 violation: TAILOR_MODEL and OLLAMA_NLI_MODEL must belong to "
                    f"distinct model families (both resolved to '{ollama_nli_family}')"
                )
        elif self.LLM_ROUTE_MODE == "local" and judge_family == ollama_family:
            raise ValueError(
                "ADR-002 violation: OLLAMA_MODEL and NLI_JUDGE_MODEL must belong to "
                f"distinct model families in local mode (both resolved to '{judge_family}')"
            )
        return self


def _classify_base_model_family(model_name: str) -> str:
    """Classify an unprefixed model name (with optional `:tag`) into its base family."""
    base = model_name.strip().lower().split(":", 1)[0]
    if base.startswith(("gpt-", "o1", "o3", "o4", "text-embedding-")):
        return "openai"
    if base.startswith("claude-"):
        return "anthropic"
    if base.startswith("gemini-"):
        return "google"
    if base.startswith("qwen"):
        return "qwen"
    if base.startswith("llama"):
        return "meta"
    if base.startswith(("mistral", "mixtral")):
        return "mistral"
    if base.startswith("gemma"):
        return "google"
    if base.startswith("deepseek"):
        return "deepseek"
    if base.startswith("phi"):
        return "microsoft"
    return base.split("-", 1)[0]


def extract_model_family(model_id: str) -> str:
    """Extract normalized provider/model family from a LiteLLM model identifier."""
    cleaned = model_id.strip().lower()
    if "/" in cleaned:
        provider, rest = cleaned.split("/", 1)
        normalized = provider.strip()
        if normalized == "ollama":
            return _classify_base_model_family(rest)
        return "google" if normalized == "gemini" else normalized
    return _classify_base_model_family(cleaned)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings singleton."""
    return Settings()


def validate_startup_config(settings: Settings) -> None:
    """Fail fast at boot for invalid serverless or multi-tenant clerk configuration."""
    if settings.PLAYWRIGHT_RPC_MODE == "serverless" and not settings.JUAB_HANDOFF_BASE_URL.strip():
        raise ValueError("JUAB_HANDOFF_BASE_URL must be set when PLAYWRIGHT_RPC_MODE='serverless'")
    if settings.AUTH_MODE != "clerk":
        return
    if not settings.CLERK_ISSUER.strip():
        raise ValueError("CLERK_ISSUER must be set when AUTH_MODE='clerk'")
    from src.core.crypto import build_keyring

    build_keyring(
        settings.BYOK_MASTER_KEY,
        settings.BYOK_PREVIOUS_MASTER_KEYS,
        current_version=settings.BYOK_KEY_VERSION,
    )
