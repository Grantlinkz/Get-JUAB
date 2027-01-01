"""Structured JSON logging with mandatory secret and candidate PII redaction."""

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "api_key",
    "password",
    "secret",
    "token",
    "authorization",
    "auth_header",
    "dsn",
    "database_url",
    "master_resume",
    "resume_json",
    "matched_profile_snapshot",
    "parsed_resume",
    "raw_resume",
    "candidate_facts",
    "salary",
    "phone",
    "email",
    "address",
    "visa",
    "private_key",
    "cookie",
    "key_ciphertext",
    "key_nonce",
    "plaintext_key",
    "byok",
    "master_key",
    "svix_signature",
    "sensitive_facts_ciphertext",
    "sensitive_facts_nonce",
    "verif_hash",
    "clerk_webhook_secret",
    "paddle_webhook_secret",
    "paystack_secret",
    "flutterwave_secret",
)

_DSN_RE = re.compile(r"(postgres(?:ql)?(?:\+\w+)?://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk-proj-[A-Za-z0-9_\-]{8,}|sk-ant-[A-Za-z0-9_\-]{8,}|sk-[A-Za-z0-9_\-]{8,}|re_[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{8,}|xoxb-[A-Za-z0-9\-]{8,}|AIza[A-Za-z0-9_\-]{8,}|whsec_[A-Za-z0-9+/=_\-]{8,}|FLWSECK-[A-Za-z0-9_\-]{8,}|pdl_[A-Za-z0-9_\-]{8,})\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"\+\d{1,3}[\s\-]?\d{2,4}[\s\-]?\d{3,4}[\s\-]?\d{3,4}\b")
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api_key|token|password|secret|authorization|auth|email|phone)=)([^&\s]+)",
    re.IGNORECASE,
)
_TELEGRAM_BOT_TOKEN_RE = re.compile(r"(?:\bbot)?(?<!\d)\d{6,}:[A-Za-z0-9_-]{20,}\b")


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_value(value: Any) -> Any:
    """Recursively redact secrets, DSNs, and PII from log event values."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return redact_value(value.decode("utf-8", errors="replace"))
    if isinstance(value, str):
        sanitized = _DSN_RE.sub(r"\1" + REDACTED + ":" + REDACTED + "@", value)
        sanitized = _BEARER_RE.sub(r"\1" + REDACTED, sanitized)
        sanitized = _KEY_PREFIX_RE.sub(REDACTED, sanitized)
        sanitized = _EMAIL_RE.sub(REDACTED, sanitized)
        sanitized = _PHONE_RE.sub(REDACTED, sanitized)
        sanitized = _QUERY_SECRET_RE.sub(r"\1" + REDACTED, sanitized)
        sanitized = _TELEGRAM_BOT_TOKEN_RE.sub(REDACTED, sanitized)
        return sanitized
    if isinstance(value, dict):
        return {
            k: REDACTED if isinstance(k, str) and _is_sensitive_key(k) else redact_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return redact_value(repr(value))


def redact_sensitive_fields(
    _logger: Any,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> MutableMapping[str, Any]:
    """Structlog processor that redacts sensitive keys and inline secret/PII patterns."""
    for key in list(event_dict.keys()):
        if _is_sensitive_key(key):
            event_dict[key] = REDACTED
        else:
            event_dict[key] = redact_value(event_dict[key])
    return event_dict


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structured JSON logging for structlog, stdlib, and Uvicorn."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            structlog.stdlib.ExtraAdder(),
            *shared_processors,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            redact_sensitive_fields,
            structlog.processors.JSONRenderer(),
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers = [handler]
    root_logger.setLevel(level)

    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(logger_name)
        uv_logger.handlers = [handler]
        uv_logger.setLevel(level)
        uv_logger.propagate = False

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "juab") -> structlog.stdlib.BoundLogger:
    """Return a bound structured JSON logger."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger


def bind_log_context(
    *,
    trace_id: str | None = None,
    job_id: str | None = None,
    state: str | None = None,
    stage: str | None = None,
) -> None:
    """Bind correlation metadata to the current async context."""
    context: dict[str, str] = {}
    if trace_id is not None:
        context["trace_id"] = trace_id
    if job_id is not None:
        context["job_id"] = job_id
    if state is not None:
        context["state"] = state
    if stage is not None:
        context["stage"] = stage
    if context:
        structlog.contextvars.bind_contextvars(**context)
