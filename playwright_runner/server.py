"""Isolated egress-only FastAPI RPC server for `juab-playwright`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, TypeAdapter

from playwright_runner.playbooks import (
    PlaybookResult,
    run_ashby_playbook,
    run_greenhouse_playbook,
    run_lever_playbook,
)
from playwright_runner.playbooks.base import detect_bot_block
from playwright_runner.ssrf import attach_ssrf_route_interceptor, validate_target_url

_URL_ADAPTER = TypeAdapter(AnyHttpUrl)
_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>", re.I | re.S
)
_EXPIRED_MARKERS: tuple[str, ...] = (
    "no longer accepting applications",
    "job has expired",
    "position has been filled",
    "this job is closed",
    "page not found",
)


def _configure_json_logging() -> logging.Logger:
    logger = logging.getLogger("juab_playwright")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)

        class _JsonFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                payload: dict[str, Any] = {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
                extra = getattr(record, "extra_fields", None)
                if isinstance(extra, dict):
                    payload.update(extra)
                return json.dumps(payload, default=str)

        handler.setFormatter(_JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


logger = _configure_json_logging()


def _log_event(level: int, event: str, **fields: Any) -> None:
    logger.log(level, event, extra={"extra_fields": fields})


class StrictRpcModel(BaseModel):
    """Base RPC contract enforcing `extra='forbid'`."""

    model_config = ConfigDict(extra="forbid")


class RenderRequest(StrictRpcModel):
    """`POST /rpc/render` request payload."""

    url: AnyHttpUrl
    timeout_ms: int = Field(default=15000, ge=1000, le=60000)
    wait_until: Literal["domcontentloaded", "networkidle"] = "networkidle"


class RenderResponse(StrictRpcModel):
    """`POST /rpc/render` response payload."""

    status: Literal["OK", "EXPIRED_OR_404", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: AnyHttpUrl | None = None
    http_status: int | None = None
    html_sanitized: str | None = None


class SubmitRequest(StrictRpcModel):
    """`POST /rpc/submit` request payload."""

    job_id: UUID
    ats_platform: Literal["greenhouse", "lever", "ashby"]
    target_url: AnyHttpUrl
    pdf_path: str = Field(min_length=1)
    screening_answers: dict[str, str] = Field(default_factory=dict)
    auto_submit: bool = False


class SubmitResponse(StrictRpcModel):
    """`POST /rpc/submit` response payload."""

    status: Literal[
        "SUBMITTED",
        "READY_TO_SUBMIT",
        "PAUSED_QUESTION",
        "CAPTCHA_PAUSED",
        "BOT_BLOCKED",
        "FAILED",
    ]
    missing_question: str | None = None
    handoff_url: str | None = None
    confirmation_screenshot_path: str | None = None
    confirmation_id: str | None = None


class _HiddenStripParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return " ".join(" ".join(self._parts).split())


def sanitize_rendered_html(raw_html: str) -> str:
    """Strip script/style blocks from rendered HTML while preserving structure."""
    if not raw_html:
        return ""
    return _SCRIPT_STYLE_RE.sub("", raw_html).strip()


def resolve_artifact_path(raw_path: str, *, artifacts_dir: Path | None = None) -> Path:
    """Resolve `raw_path` within the shared artifacts root, blocking path traversal."""
    root = (artifacts_dir or Path(os.environ.get("JUAB_ARTIFACTS_DIR", "/app/artifacts"))).resolve()
    candidate = Path(raw_path)
    resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Artifact path escapes {root}: {raw_path}") from exc
    return resolved


def _build_handoff_url(job_id: UUID) -> str:
    base = os.environ.get("JUAB_HANDOFF_BASE_URL", "http://100.64.0.20:3000").rstrip("/")
    return f"{base}/leads/{job_id}/handoff"


async def _default_browser_context(app: FastAPI) -> tuple[Any, Any, Any]:
    """Launch an isolated Chromium context if no test backend is injected."""
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    browser = await pw.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    )
    context = await browser.new_context()
    return pw, browser, context


def create_playwright_app(
    *,
    browser_context_factory: Any = None,
    dns_resolver: Any = None,
    artifacts_dir: Path | None = None,
) -> FastAPI:
    """Create the isolated `juab-playwright` FastAPI RPC server."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        app.state.browser_semaphore = asyncio.Semaphore(1)
        app.state.browser_context_factory = browser_context_factory
        app.state.dns_resolver = dns_resolver
        app.state.artifacts_dir = artifacts_dir
        yield

    app = FastAPI(
        title="juab-playwright",
        version="1.1.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.browser_semaphore = asyncio.Semaphore(1)
    app.state.browser_context_factory = browser_context_factory
    app.state.dns_resolver = dns_resolver
    app.state.artifacts_dir = artifacts_dir

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "juab-playwright",
            "timestamp": datetime.now(UTC).isoformat(),
        }

    @app.post("/rpc/render", response_model=RenderResponse)
    async def rpc_render(payload: RenderRequest) -> RenderResponse:
        target = str(payload.url)
        allowed, reason = validate_target_url(target, dns_resolver=app.state.dns_resolver)
        if not allowed:
            _log_event(logging.WARNING, "render_ssrf_blocked", reason=reason)
            return RenderResponse(status="SSRF_BLOCKED")

        sem: asyncio.Semaphore = app.state.browser_semaphore
        async with sem:
            pw = None
            browser = None
            context = None
            try:
                factory = app.state.browser_context_factory
                if factory is not None:
                    context = await factory()
                else:
                    pw, browser, context = await _default_browser_context(app)

                await attach_ssrf_route_interceptor(context, dns_resolver=app.state.dns_resolver)
                page = await context.new_page()
                response = await page.goto(
                    target, timeout=payload.timeout_ms, wait_until=payload.wait_until
                )
                final_url = str(getattr(page, "url", target) or target)
                final_allowed, final_reason = validate_target_url(
                    final_url, dns_resolver=app.state.dns_resolver
                )
                if not final_allowed:
                    _log_event(logging.WARNING, "render_redirect_ssrf_blocked", reason=final_reason)
                    return RenderResponse(status="SSRF_BLOCKED")

                http_status = int(response.status) if response is not None else 200
                raw_html = await page.content()
                sanitized_html = sanitize_rendered_html(raw_html)
                final_parsed = _URL_ADAPTER.validate_python(final_url)

                if http_status in {404, 410} or any(
                    m in sanitized_html.lower() for m in _EXPIRED_MARKERS
                ):
                    return RenderResponse(
                        status="EXPIRED_OR_404",
                        final_url=final_parsed,
                        http_status=http_status,
                        html_sanitized=sanitized_html,
                    )
                if detect_bot_block(sanitized_html, http_status=http_status):
                    return RenderResponse(
                        status="BOT_BLOCKED",
                        final_url=final_parsed,
                        http_status=http_status,
                        html_sanitized=sanitized_html,
                    )

                return RenderResponse(
                    status="OK",
                    final_url=final_parsed,
                    http_status=http_status,
                    html_sanitized=sanitized_html,
                )
            except Exception as exc:
                _log_event(logging.WARNING, "render_failed", error=type(exc).__name__)
                return RenderResponse(status="FAILED")
            finally:
                if context is not None and hasattr(context, "close"):
                    await context.close()
                if browser is not None and hasattr(browser, "close"):
                    await browser.close()
                if pw is not None and hasattr(pw, "stop"):
                    await pw.stop()

    @app.post("/rpc/submit", response_model=SubmitResponse)
    async def rpc_submit(payload: SubmitRequest) -> SubmitResponse:
        target = str(payload.target_url)
        allowed, reason = validate_target_url(target, dns_resolver=app.state.dns_resolver)
        if not allowed:
            _log_event(
                logging.WARNING,
                "submit_ssrf_blocked",
                job_id=str(payload.job_id),
                reason=reason,
            )
            return SubmitResponse(status="FAILED")

        try:
            pdf_resolved = resolve_artifact_path(
                payload.pdf_path, artifacts_dir=app.state.artifacts_dir
            )
            screenshot_resolved = resolve_artifact_path(
                f"confirmations/{payload.job_id}.png", artifacts_dir=app.state.artifacts_dir
            )
        except ValueError:
            _log_event(
                logging.WARNING,
                "submit_artifact_path_rejected",
                job_id=str(payload.job_id),
            )
            return SubmitResponse(status="FAILED")

        sem: asyncio.Semaphore = app.state.browser_semaphore
        async with sem:
            pw = None
            browser = None
            context = None
            try:
                factory = app.state.browser_context_factory
                if factory is not None:
                    context = await factory()
                else:
                    pw, browser, context = await _default_browser_context(app)

                await attach_ssrf_route_interceptor(context, dns_resolver=app.state.dns_resolver)
                page = await context.new_page()
                response = await page.goto(target, timeout=20000, wait_until="domcontentloaded")
                final_url = str(getattr(page, "url", target) or target)
                final_allowed, _ = validate_target_url(
                    final_url, dns_resolver=app.state.dns_resolver
                )
                if not final_allowed:
                    return SubmitResponse(status="FAILED")

                http_status = int(response.status) if response is not None else 200
                screenshot_resolved.parent.mkdir(parents=True, exist_ok=True)

                runners = {
                    "greenhouse": run_greenhouse_playbook,
                    "lever": run_lever_playbook,
                    "ashby": run_ashby_playbook,
                }
                runner = runners[payload.ats_platform]
                result: PlaybookResult = await runner(
                    page,
                    pdf_path=str(pdf_resolved),
                    screening_answers=payload.screening_answers,
                    auto_submit=payload.auto_submit,
                    screenshot_path=str(screenshot_resolved),
                    http_status=http_status,
                )

                handoff_url = (
                    _build_handoff_url(payload.job_id)
                    if result.status in {"READY_TO_SUBMIT", "CAPTCHA_PAUSED"}
                    else None
                )
                _log_event(
                    logging.INFO,
                    "submit_playbook_completed",
                    job_id=str(payload.job_id),
                    ats_platform=payload.ats_platform,
                    status=result.status,
                    auto_submit=payload.auto_submit,
                )
                return SubmitResponse(
                    status=result.status,
                    missing_question=result.missing_question,
                    handoff_url=handoff_url,
                    confirmation_screenshot_path=result.confirmation_screenshot_path,
                    confirmation_id=result.confirmation_id,
                )
            except Exception as exc:
                _log_event(
                    logging.WARNING,
                    "submit_playbook_failed",
                    job_id=str(payload.job_id),
                    error=type(exc).__name__,
                )
                return SubmitResponse(status="FAILED")
            finally:
                if context is not None and hasattr(context, "close"):
                    await context.close()
                if browser is not None and hasattr(browser, "close"):
                    await browser.close()
                if pw is not None and hasattr(pw, "stop"):
                    await pw.stop()

    return app


app = create_playwright_app()
