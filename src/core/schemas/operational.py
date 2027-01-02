"""Layer-5 operational health, readiness, and sanitized error schemas."""

from typing import Literal

from pydantic import AwareDatetime

from src.core.schemas.domain import StrictModel


class HealthResponse(StrictModel):
    """Liveness probe response (`GET /healthz`)."""

    status: Literal["ok"]
    service: str
    version: str
    candidate_country: str = "NG"
    candidate_timezone: str = "Africa/Lagos"
    timestamp: AwareDatetime


class ReadyResponse(StrictModel):
    """Readiness probe response (`GET /ready`)."""

    status: Literal["ready", "draining", "degraded"]
    postgres_ok: bool
    wal_archiving_ok: bool
    draining: bool
    timestamp: AwareDatetime


class ErrorResponse(StrictModel):
    """Sanitized API error response."""

    error_code: str
    message: str
    trace_id: str | None = None
