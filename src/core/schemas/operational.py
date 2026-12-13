"""Layer-5 operational health, readiness, and sanitized error schemas."""

from datetime import datetime
from typing import Literal

from src.core.schemas.domain import StrictModel


class HealthResponse(StrictModel):
    """Liveness probe response (`GET /healthz`)."""

    status: Literal["ok"]
    service: str
    version: str
    timestamp: datetime


class ReadyResponse(StrictModel):
    """Readiness probe response (`GET /ready`)."""

    status: Literal["ready", "draining", "degraded"]
    postgres_ok: bool
    wal_archiving_ok: bool
    draining: bool
    timestamp: datetime


class ErrorResponse(StrictModel):
    """Sanitized API error response."""

    error_code: str
    message: str
    trace_id: str | None = None
