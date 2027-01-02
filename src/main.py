"""FastAPI entrypoint for `juab-core` with `/healthz`, `/ready`, `/metrics`, and webhooks."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import structlog
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.config import Settings, get_settings, validate_startup_config
from src.core.db import (
    check_postgres_health,
    check_schema_revision_health,
    check_wal_archiving_health,
    create_db_engine,
    create_session_factory,
)
from src.core.logging import bind_log_context, configure_logging, get_logger
from src.core.metrics import refresh_jobs_state_metrics
from src.core.schemas.operational import ErrorResponse, HealthResponse, ReadyResponse
from src.interfaces.api_keys import router as api_keys_router
from src.interfaces.billing import router as billing_router
from src.interfaces.clerk_webhook import router as clerk_webhook_router
from src.interfaces.ingest import router as ingest_router
from src.interfaces.leads import router as leads_router
from src.interfaces.me import router as me_router
from src.interfaces.observability import compute_funnel_counts
from src.interfaces.observability import router as observability_router
from src.interfaces.resumes import router as resumes_router
from src.interfaces.webhooks import router as webhooks_router
from src.queue.worker import DrainCoordinator, LeaseWorker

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
        validate_startup_config(cfg)
        engine: AsyncEngine | None = None
        if session_factory is None:
            engine = create_db_engine(cfg)
            app.state.session_factory = create_session_factory(engine)
        else:
            app.state.session_factory = session_factory
        app.state.draining = False

        workers: list[LeaseWorker] = getattr(app.state, "workers", [])
        coordinator = DrainCoordinator(
            session_factory=app.state.session_factory,
            workers=workers,
            timeout_seconds=float(cfg.DRAIN_TIMEOUT_SECONDS),
            on_drain_start=lambda: setattr(app.state, "draining", True),
        )
        app.state.drain_coordinator = coordinator

        loop = asyncio.get_running_loop()
        drain_task: asyncio.Task[int] | None = None
        previous_handlers: dict[int, Any] = {}

        def _handle_shutdown_signal(sig_num: int) -> None:
            nonlocal drain_task
            app.state.draining = True
            if drain_task is None or drain_task.done():
                drain_task = loop.create_task(coordinator.drain())
            prev = previous_handlers.get(sig_num)
            if callable(prev):
                prev(sig_num, None)

        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, ValueError, RuntimeError):
                previous_handlers[sig] = signal.getsignal(sig)
                loop.add_signal_handler(sig, _handle_shutdown_signal, sig)

        fx_task: asyncio.Task[None] | None = None
        if cfg.ENVIRONMENT != "test" and (
            cfg.OPERATOR_ALERT_EMAIL.strip() or (cfg.TELEGRAM_BOT_TOKEN and cfg.TELEGRAM_CHAT_ID)
        ):

            async def _monthly_fx_drift_loop() -> None:
                import httpx

                from src.billing.fx_drift import run_monthly_fx_drift_check

                last_checked_month: tuple[int, int] | None = None
                delivered_by_month: dict[tuple[int, int], set[str]] = {}
                while not app.state.draining:
                    now = datetime.now(UTC)
                    month_key = (now.year, now.month)
                    if month_key != last_checked_month:
                        month_delivered = delivered_by_month.setdefault(month_key, set())

                        async def _send_telegram(msg: str) -> None:
                            if not (cfg.TELEGRAM_BOT_TOKEN and cfg.TELEGRAM_CHAT_ID):
                                return
                            async with httpx.AsyncClient(timeout=10.0) as client:
                                resp = await client.post(
                                    f"https://api.telegram.org/bot{cfg.TELEGRAM_BOT_TOKEN}/sendMessage",
                                    json={
                                        "chat_id": cfg.TELEGRAM_CHAT_ID,
                                        "text": msg,
                                    },
                                )
                                resp.raise_for_status()

                        async def _send_email(subject: str, body: str) -> None:
                            recipient = cfg.OPERATOR_ALERT_EMAIL.strip()
                            if not recipient:
                                raise RuntimeError(
                                    "OPERATOR_ALERT_EMAIL is not configured for FX drift alerts"
                                )
                            if cfg.EMAIL_TRANSPORT == "gmail_smtp":
                                from src.execution.smtp_outbox import (
                                    _build_email_message,
                                    _send_smtp_sync,
                                )

                                smtp_user = cfg.SMTP_USER.strip() or cfg.IMAP_USER.strip()
                                smtp_password = (
                                    cfg.SMTP_PASSWORD.strip() or cfg.IMAP_PASSWORD.strip()
                                )
                                if not (smtp_user and smtp_password):
                                    raise RuntimeError(
                                        "Gmail SMTP credentials are not configured for FX drift alerts"
                                    )
                                from_email = cfg.SMTP_FROM_EMAIL.strip() or smtp_user
                                msg = _build_email_message(
                                    from_email=from_email,
                                    to_email=recipient,
                                    subject=subject,
                                    text_body=body,
                                    message_id="",
                                )
                                await asyncio.to_thread(
                                    _send_smtp_sync,
                                    host=cfg.SMTP_HOST.strip() or "smtp.gmail.com",
                                    port=cfg.SMTP_PORT,
                                    username=smtp_user,
                                    password=smtp_password,
                                    message=msg,
                                    timeout_seconds=15.0,
                                )
                                return

                            if not cfg.RESEND_API_KEY.strip():
                                raise RuntimeError(
                                    "RESEND_API_KEY is not configured for FX drift alerts"
                                )
                            async with httpx.AsyncClient(timeout=10.0) as client:
                                resp = await client.post(
                                    "https://api.resend.com/emails",
                                    headers={"Authorization": f"Bearer {cfg.RESEND_API_KEY}"},
                                    json={
                                        "from": cfg.RESEND_FROM_EMAIL,
                                        "to": [recipient],
                                        "subject": subject,
                                        "text": body,
                                    },
                                )
                                resp.raise_for_status()

                        try:
                            async with app.state.session_factory() as session:
                                await run_monthly_fx_drift_check(
                                    session,
                                    cfg,
                                    send_telegram=_send_telegram,
                                    send_email=_send_email,
                                    delivered_keys=month_delivered,
                                )
                            last_checked_month = month_key
                            delivered_by_month.pop(month_key, None)
                        except Exception as exc:
                            logger.warning(
                                "monthly_fx_drift_check_failed",
                                error_type=type(exc).__name__,
                                stage="fx_drift",
                            )
                    with suppress(asyncio.CancelledError):
                        await asyncio.sleep(3600)

            fx_task = loop.create_task(_monthly_fx_drift_loop())

        try:
            yield
        finally:
            app.state.draining = True
            if fx_task is not None and not fx_task.done():
                fx_task.cancel()
                with suppress(asyncio.CancelledError):
                    await fx_task
            if drain_task is not None and not drain_task.done():
                await drain_task
            else:
                await coordinator.drain()
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="Get JUAB API",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.draining = False
    app.state.workers = []
    if session_factory is not None:
        app.state.session_factory = session_factory

    cors_origins = list(
        dict.fromkeys([cfg.JUAB_WEB_BASE_URL, "http://127.0.0.1:3000", "http://localhost:3000"])
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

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

    @app.exception_handler(RequestValidationError)
    async def request_validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", None)
        first_msg = exc.errors()[0].get("msg") if exc.errors() else "Request validation failed"
        payload = ErrorResponse(
            error_code="http_422",
            message=str(first_msg),
            trace_id=trace_id,
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=payload.model_dump(mode="json"),
        )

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
    async def get_healthz(request: Request) -> HealthResponse:
        settings: Settings = getattr(request.app.state, "settings", cfg)
        return HealthResponse(
            status="ok",
            service="juab-core",
            version="1.1.0",
            candidate_country=settings.CANDIDATE_COUNTRY,
            candidate_timezone=settings.CANDIDATE_TIMEZONE,
            timestamp=datetime.now(UTC),
        )

    @app.get("/ready", response_model=ReadyResponse)
    async def get_ready(request: Request) -> JSONResponse:
        sf: async_sessionmaker[AsyncSession] = request.app.state.session_factory
        allow_disabled = getattr(request.app.state, "settings", cfg).ENVIRONMENT == "test"
        postgres_ok = await check_postgres_health(sf)
        wal_status = (
            await check_wal_archiving_health(sf, allow_disabled=allow_disabled)
            if postgres_ok
            else None
        )
        wal_ok = bool(wal_status.ok) if wal_status is not None else False
        schema_ok = (
            await check_schema_revision_health(sf, allow_untracked=allow_disabled)
            if postgres_ok
            else False
        )
        draining = bool(getattr(request.app.state, "draining", False))

        ready_state: Literal["ready", "draining", "degraded"]
        if draining:
            ready_state = "draining"
            code = status.HTTP_503_SERVICE_UNAVAILABLE
        elif not postgres_ok or not wal_ok or not schema_ok:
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
    async def get_metrics(request: Request) -> Response:
        sf: async_sessionmaker[AsyncSession] | None = getattr(
            request.app.state, "session_factory", None
        )
        if sf is not None:
            with suppress(Exception):
                async with sf() as session:
                    refresh_jobs_state_metrics(await compute_funnel_counts(session))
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

    app.include_router(me_router)
    app.include_router(api_keys_router)
    app.include_router(billing_router)
    app.include_router(clerk_webhook_router)
    app.include_router(leads_router)
    app.include_router(resumes_router)
    app.include_router(observability_router)
    app.include_router(webhooks_router)
    app.include_router(ingest_router)
    return app


app = create_app()
