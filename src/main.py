"""FastAPI entrypoint for `juab-core` with `/healthz`, `/ready`, `/metrics`, and webhooks."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import structlog
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings
from src.core.db import (
    check_postgres_health,
    check_wal_archiving_health,
    create_db_engine,
    create_session_factory,
)
from src.core.logging import bind_log_context, configure_logging, get_logger
from src.core.schemas.operational import ErrorResponse, HealthResponse, ReadyResponse
from src.interfaces.webhooks import router as webhooks_router

logger = get_logger(__name__)


def create_app(
    *,
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> FastAPI:
    """Create and configure the `juab-core` FastAPI application."""
    cfg = settings or get_settings()
    configure_logging(cfg.LOG_LEVEL)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine: AsyncEngine | None = None
        if session_factory is None:
            engine = create_db_engine(cfg)
            app.state.session_factory = create_session_factory(engine)
        else:
            app.state.session_factory = session_factory
        app.state.draining = False
        try:
            yield
        finally:
            app.state.draining = True
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="Get JUAB API",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.draining = False
    if session_factory is not None:
        app.state.session_factory = session_factory

    @app.middleware("http")
    async def trace_id_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        structlog.contextvars.clear_contextvars()
        trace_id = request.headers.get("X-Trace-Id") or str(uuid4())
        request.state.trace_id = trace_id
        bind_log_context(trace_id=trace_id, stage="http_request")
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", None)
        payload = ErrorResponse(
            error_code=f"http_{exc.status_code}",
            message=str(exc.detail),
            trace_id=trace_id,
        )
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", None)
        logger.error(
            "unhandled_http_exception",
            error_type=type(exc).__name__,
            trace_id=trace_id,
            stage="http_error",
        )
        payload = ErrorResponse(
            error_code="internal_error",
            message="An internal error occurred",
            trace_id=trace_id,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=payload.model_dump(mode="json"),
        )

    @app.get("/healthz", response_model=HealthResponse)
    async def get_healthz() -> HealthResponse:
        return HealthResponse(
            status="ok",
            service="juab-core",
            version="1.1.0",
            timestamp=datetime.now(UTC),
        )

    @app.get("/ready", response_model=ReadyResponse)
    async def get_ready(request: Request) -> JSONResponse:
        draining = bool(getattr(request.app.state, "draining", False))
        sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
        allow_disabled = getattr(request.app.state, "settings", cfg).ENVIRONMENT == "test"
        postgres_ok = await check_postgres_health(sf)
        wal_status = (
            await check_wal_archiving_health(sf, allow_disabled=allow_disabled)
            if postgres_ok
            else None
        )
        wal_ok = bool(wal_status.ok) if wal_status is not None else False

        ready_state: Literal["ready", "draining", "degraded"]
        if draining:
            ready_state = "draining"
            code = status.HTTP_503_SERVICE_UNAVAILABLE
        elif not postgres_ok or not wal_ok:
            ready_state = "degraded"
            code = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            ready_state = "ready"
            code = status.HTTP_200_OK

        payload = ReadyResponse(
            status=ready_state,
            postgres_ok=postgres_ok,
            wal_archiving_ok=wal_ok,
            draining=draining,
            timestamp=datetime.now(UTC),
        )
        return JSONResponse(status_code=code, content=payload.model_dump(mode="json"))

    @app.get("/metrics")
    async def get_metrics() -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/openapi.yaml")
    async def get_openapi_yaml() -> Response:
        spec_path = Path(__file__).resolve().parents[1] / "api" / "openapi" / "openapi.yaml"
        if not spec_path.is_file():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="OpenAPI specification file not found",
            )
        return Response(
            content=spec_path.read_text(encoding="utf-8"),
            media_type="application/yaml",
        )

    app.include_router(webhooks_router)
    return app


app = create_app()
