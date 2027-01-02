"""Isolated egress-only FastAPI RPC server for `juab-playwright`."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request, status
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, TypeAdapter

from playwright_runner.playbooks import (
    AtsPlatform,
    PlaybookResult,
    extract_generic_form_schema,
    run_ashby_playbook,
    run_generic_form_playbook,
    run_greenhouse_playbook,
    run_indeed_playbook,
    run_jobberman_playbook,
    run_lever_playbook,
    run_myjobmag_playbook,
    run_trulyremote_playbook,
    run_trulyremotework_playbook,
    run_wellfound_playbook,
    run_workable_playbook,
)
from playwright_runner.playbooks.base import detect_bot_block, detect_login_wall
from playwright_runner.ssrf import async_validate_target_url, attach_ssrf_route_interceptor

_URL_ADAPTER = TypeAdapter(AnyHttpUrl)
_STRIPPED_TAGS: frozenset[str] = frozenset({"script", "style", "noscript"})
_CANONICAL_SENSITIVE_ALIASES: dict[str, frozenset[str]] = {
    "desired_salary": frozenset(
        {
            "desired_salary",
            "salary",
            "salary_expectation",
            "expected_salary",
            "compensation",
            "comp",
            "desired_compensation",
            "salary_range",
        }
    ),
    "visa_sponsorship_required": frozenset(
        {
            "visa_sponsorship_required",
            "visa",
            "visa_sponsorship",
            "sponsorship",
            "work_auth",
            "work_authorization",
        }
    ),
    "notice_period_days": frozenset(
        {
            "notice_period_days",
            "notice_period",
            "notice",
        }
    ),
    "willingness_to_relocate": frozenset(
        {
            "willingness_to_relocate",
            "relocate",
            "relocation",
            "open_to_relocation",
        }
    ),
}


def _normalize_field_name(field_name: str) -> str:
    split_camel = re.sub(
        r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])",
        "_",
        field_name.strip(),
    )
    return split_camel.lower().replace("-", "_").replace(" ", "_")


def _canonical_sensitive_field(field_name: str) -> str | None:
    norm = _normalize_field_name(field_name)
    if not norm:
        return None
    for canonical, aliases in _CANONICAL_SENSITIVE_ALIASES.items():
        if norm == canonical or norm in aliases:
            return canonical
    tokens = {tok for tok in norm.split("_") if tok}
    if tokens & {"salary", "compensation"}:
        return "desired_salary"
    if tokens & {"visa", "sponsorship"} or (
        "work" in tokens and bool(tokens & {"auth", "authorization"})
    ):
        return "visa_sponsorship_required"
    if "notice" in tokens:
        return "notice_period_days"
    if tokens & {"relocate", "relocation"}:
        return "willingness_to_relocate"
    return None


def _is_sensitive_approved(field_name: str, approved_fields: list[str]) -> bool:
    canon = _canonical_sensitive_field(field_name)
    if canon is None:
        return True
    approved_raw = {_normalize_field_name(f) for f in approved_fields if f and f.strip()}
    if not approved_raw:
        return False
    if _normalize_field_name(field_name) in approved_raw:
        return True
    approved_canonicals = {
        c for f in approved_raw if (c := _canonical_sensitive_field(f)) is not None
    }
    return canon in approved_canonicals


_EXPIRED_MARKERS: tuple[str, ...] = (
    "no longer accepting applications",
    "job has expired",
    "position has been filled",
    "this job is closed",
    "page not found",
)


_REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "secret",
        "token",
        "signature",
        "authorization",
        "cookie",
        "email",
        "phone",
        "pdf_bytes_b64",
        "confirmation_screenshot_b64",
        "storage_state_b64",
        "screening_answers",
    }
)
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\[^\s'\"]+|/(?:app|tmp|var|home|etc|usr|opt)/[^\s'\"]+)")


def _redact_log_value(key: str, value: Any) -> Any:
    """Redact sensitive keys and strip absolute filesystem paths from log values."""
    key_l = key.lower()
    if key_l in _REDACTED_KEYS or any(
        tok in key_l for tok in ("secret", "token", "signature", "authorization", "cookie")
    ):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _redact_log_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_log_value(key, item) for item in value]
    if isinstance(value, str):
        return _ABS_PATH_RE.sub("[PATH_REDACTED]", value)
    return value


def _classify_artifact_rejection(exc: ValueError) -> str:
    """Map artifact `ValueError` messages to fixed PII/path-free reason codes."""
    msg = str(exc).lower()
    if "base64" in msg:
        return "invalid_base64"
    if "empty" in msg:
        return "empty_pdf"
    if "size" in msg or "exceeds" in msg:
        return "pdf_too_large"
    if "checksum" in msg or "sha-256" in msg or "sha256" in msg:
        return "sha256_mismatch"
    if "escapes" in msg or "traversal" in msg:
        return "path_traversal"
    return "invalid_artifact"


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
                    "message": _ABS_PATH_RE.sub("[PATH_REDACTED]", record.getMessage()),
                }
                extra = getattr(record, "extra_fields", None)
                if isinstance(extra, dict):
                    for k, v in extra.items():
                        payload[str(k)] = _redact_log_value(str(k), v)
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
    ats_platform: AtsPlatform | None = None
    storage_state_b64: str | None = None


class RenderResponse(StrictRpcModel):
    """`POST /rpc/render` response payload."""

    status: Literal["OK", "EXPIRED_OR_404", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: AnyHttpUrl | None = None
    http_status: int | None = None
    html_sanitized: str | None = None


_MAX_PDF_BYTES = 10 * 1024 * 1024
_MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
_MAX_STORAGE_STATE_BYTES = 1 * 1024 * 1024
_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9\-_.:]{1,128}$")


def _decode_inline_storage_state(storage_state_b64: str) -> bytes:
    """Decode base64 Playwright `storage_state` JSON, enforcing size cap and object shape."""
    try:
        raw = base64.b64decode(storage_state_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 storage_state payload") from exc
    if not raw:
        raise ValueError("Empty storage_state payload")
    if len(raw) > _MAX_STORAGE_STATE_BYTES:
        raise ValueError("storage_state payload exceeds maximum allowed size")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Invalid JSON storage_state payload") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("storage_state payload must be a non-empty JSON object")
    return raw


def _write_ephemeral_session_file(raw_json: bytes) -> tuple[tempfile.TemporaryDirectory[str], Path]:
    """Write decrypted `storage_state` JSON to a `0600` temp file in an ephemeral directory."""
    tmp_dir = tempfile.TemporaryDirectory(prefix="juab_session_")
    session_path = Path(tmp_dir.name) / "state.json"
    fd = os.open(str(session_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw_json)
    finally:
        os.close(fd)
    return tmp_dir, session_path


def _extract_correlation_fields(request: Request) -> dict[str, str]:
    """Extract sanitized `trace_id` and `job_id` correlation headers for JSON logs."""
    fields: dict[str, str] = {}
    for header_name, field_name in (
        ("X-Juab-Trace-Id", "trace_id"),
        ("X-Juab-Job-Id", "job_id"),
    ):
        raw = request.headers.get(header_name, "").strip()
        if raw and _CORRELATION_ID_RE.fullmatch(raw):
            fields[field_name] = raw
    return fields


def _decode_inline_pdf(pdf_bytes_b64: str, pdf_sha256: str | None) -> bytes:
    """Decode base64 PDF payload, enforce size limit, and verify optional SHA-256 digest."""
    try:
        raw = base64.b64decode(pdf_bytes_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 PDF payload") from exc
    if not raw:
        raise ValueError("Empty PDF payload")
    if len(raw) > _MAX_PDF_BYTES:
        raise ValueError("PDF payload exceeds maximum allowed size")
    if pdf_sha256 is not None and pdf_sha256.strip():
        actual = hashlib.sha256(raw).hexdigest().lower()
        expected = pdf_sha256.strip().lower()
        if not hmac.compare_digest(actual, expected):
            raise ValueError("PDF SHA-256 checksum mismatch")
    return raw


def _encode_inline_screenshot(path: Path) -> str | None:
    """Read a screenshot file and return bounded base64 PNG string, or None."""
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > _MAX_SCREENSHOT_BYTES:
        return None
    return base64.b64encode(raw).decode("ascii")


class SubmitRequest(StrictRpcModel):
    """`POST /rpc/submit` request payload."""

    job_id: UUID
    ats_platform: AtsPlatform
    target_url: AnyHttpUrl
    pdf_path: str | None = Field(default=None, min_length=1)
    pdf_bytes_b64: str | None = None
    pdf_sha256: str | None = None
    storage_state_b64: str | None = None
    return_screenshot_inline: bool = False
    screening_answers: dict[str, str] = Field(default_factory=dict)
    auto_submit: bool = False
    approved_sensitive_fields: list[str] = Field(default_factory=list)


class SubmitResponse(StrictRpcModel):
    """`POST /rpc/submit` response payload."""

    status: Literal[
        "SUBMITTED",
        "SUBMIT_UNKNOWN",
        "READY_TO_SUBMIT",
        "PAUSED_QUESTION",
        "CAPTCHA_PAUSED",
        "BOT_BLOCKED",
        "NO_CHANNEL",
        "FAILED",
    ]
    missing_question: str | None = None
    handoff_url: str | None = None
    confirmation_screenshot_path: str | None = None
    confirmation_screenshot_b64: str | None = None
    confirmation_id: str | None = None
    redirect_url: str | None = None


class ExtractFormRequest(StrictRpcModel):
    """`POST /rpc/extract-form` request payload."""

    target_url: AnyHttpUrl
    timeout_ms: int = Field(default=15000, ge=1000, le=60000)


class ExtractedFormField(StrictRpcModel):
    """Single visible form field extracted by `juab-playwright`."""

    field_key: str = Field(min_length=1)
    label: str = ""
    name: str = ""
    id: str = ""
    type: str = "text"
    required: bool = False
    options: list[str] = Field(default_factory=list)
    is_file_upload: bool = False


class ExtractFormResponse(StrictRpcModel):
    """`POST /rpc/extract-form` response payload."""

    status: Literal["OK", "CAPTCHA_PAUSED", "BOT_BLOCKED", "SSRF_BLOCKED", "FAILED"]
    final_url: AnyHttpUrl | None = None
    fields: list[ExtractedFormField] = Field(default_factory=list)


class _ScriptStyleStripParser(HTMLParser):
    """Single-pass HTML tokenizer stripping `<script>`, `<style>`, and `<noscript>` blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._out: list[str] = []
        self._skip_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _STRIPPED_TAGS:
            self._skip_stack.append(tag_l)
            return
        if not self._skip_stack:
            raw = self.get_starttag_text()
            if raw is not None:
                self._out.append(raw)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in _STRIPPED_TAGS:
            return
        if not self._skip_stack:
            raw = self.get_starttag_text()
            if raw is not None:
                self._out.append(raw)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._skip_stack:
            if tag_l in self._skip_stack:
                idx = len(self._skip_stack) - 1 - self._skip_stack[::-1].index(tag_l)
                del self._skip_stack[idx:]
            return
        self._out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_stack:
            self._out.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._skip_stack:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._skip_stack:
            self._out.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        if not self._skip_stack:
            self._out.append(f"<!--{data}-->")

    def handle_decl(self, decl: str) -> None:
        if not self._skip_stack:
            self._out.append(f"<!{decl}>")

    def handle_pi(self, data: str) -> None:
        if not self._skip_stack:
            self._out.append(f"<?{data}>")

    def get_html(self) -> str:
        return "".join(self._out).strip()


def sanitize_rendered_html(raw_html: str) -> str:
    """Strip script/style/noscript blocks from rendered HTML in a single pass."""
    if not raw_html:
        return ""
    parser = _ScriptStyleStripParser()
    parser.feed(raw_html)
    parser.close()
    return parser.get_html()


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


def _build_handoff_url(job_id: UUID) -> str | None:
    raw_base = os.environ.get("JUAB_HANDOFF_BASE_URL", "").strip()
    mode = os.environ.get("PLAYWRIGHT_RPC_MODE", "local").strip().lower()
    if not raw_base:
        if mode == "serverless":
            _log_event(
                logging.WARNING,
                "handoff_base_url_missing_in_serverless_mode",
                job_id=str(job_id),
            )
            return None
        raw_base = "http://100.64.0.20:3000"
    return f"{raw_base.rstrip('/')}/leads/{job_id}/handoff"


async def _close_browser_resources(
    context: Any,
    browser: Any,
    pw: Any,
    *,
    stage: str,
) -> None:
    """Independently close context, browser, and Playwright driver without masking errors."""
    for name, obj, method in (
        ("context", context, "close"),
        ("browser", browser, "close"),
        ("playwright", pw, "stop"),
    ):
        if obj is not None and hasattr(obj, method):
            try:
                await getattr(obj, method)()
            except Exception as exc:
                _log_event(
                    logging.WARNING,
                    "browser_cleanup_failed",
                    stage=stage,
                    resource=name,
                    error=type(exc).__name__,
                )


_AUTH_PLATFORMS: frozenset[str] = frozenset({"wellfound", "indeed", "myjobmag", "jobberman"})


def resolve_session_state_path(
    platform: str,
    *,
    sessions_dir: Path | None = None,
) -> Path | None:
    """Return a valid `<platform>_state.json` path if present and readable, else None."""
    root = (sessions_dir or Path(os.environ.get("JUAB_SESSIONS_DIR", "/app/sessions"))).resolve()
    candidate = (root / f"{platform}_state.json").resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    try:
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    return candidate


async def _default_browser_context(
    app: FastAPI,
    *,
    storage_state_path: Path | None = None,
) -> tuple[Any, Any, Any]:
    """Launch an isolated Chromium context if no test backend is injected."""
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    browser = None
    context = None
    try:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        ctx_kwargs: dict[str, Any] = {"service_workers": "block"}
        if storage_state_path is not None:
            ctx_kwargs["storage_state"] = str(storage_state_path)
        context = await browser.new_context(**ctx_kwargs)
        return pw, browser, context
    except BaseException:
        await _close_browser_resources(context, browser, pw, stage="browser_startup")
        raise


def _verify_rpc_auth(
    request: Request,
    body_bytes: bytes,
    *,
    expected_path: str,
    secret: str,
    max_skew_seconds: int = 300,
) -> None:
    """Verify HMAC-SHA256 signature binding caller identity, path, timestamp, and payload."""
    if not secret:
        if os.environ.get("ENVIRONMENT", "development").strip().lower() in {
            "production",
            "staging",
        }:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="RPC authentication secret not configured",
            )
        return

    ts_raw = request.headers.get("X-Juab-Timestamp", "").strip()
    sig_raw = request.headers.get("X-Juab-Signature", "").strip().lower()
    if not ts_raw or not sig_raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing RPC authentication headers",
        )
    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid RPC timestamp",
        ) from exc

    if abs(int(time.time()) - ts_val) > max_skew_seconds:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Expired RPC timestamp",
        )

    signed_msg = f"{ts_raw}.{expected_path}.".encode() + body_bytes
    expected_sig = hmac.new(
        secret.encode("utf-8"),
        signed_msg,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig_raw, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid RPC signature",
        )


def create_playwright_app(
    *,
    browser_context_factory: Any = None,
    dns_resolver: Any = None,
    artifacts_dir: Path | None = None,
    sessions_dir: Path | None = None,
    rpc_secret: str | None = None,
) -> FastAPI:
    """Create the isolated `juab-playwright` FastAPI RPC server."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        mode = os.environ.get("PLAYWRIGHT_RPC_MODE", "local").strip().lower()
        handoff_base = os.environ.get("JUAB_HANDOFF_BASE_URL", "").strip()
        if mode == "serverless" and not handoff_base:
            raise RuntimeError(
                "JUAB_HANDOFF_BASE_URL must be set when PLAYWRIGHT_RPC_MODE='serverless'"
            )
        app.state.browser_semaphore = asyncio.Semaphore(1)
        app.state.browser_context_factory = browser_context_factory
        app.state.dns_resolver = dns_resolver
        app.state.artifacts_dir = artifacts_dir
        app.state.sessions_dir = sessions_dir
        app.state.rpc_secret = (
            rpc_secret if rpc_secret is not None else os.environ.get("PLAYWRIGHT_RPC_SECRET", "")
        )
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
    app.state.sessions_dir = sessions_dir
    app.state.rpc_secret = (
        rpc_secret if rpc_secret is not None else os.environ.get("PLAYWRIGHT_RPC_SECRET", "")
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {
            "status": "ok",
            "service": "juab-playwright",
            "timestamp": datetime.now(UTC).isoformat(),
        }

    @app.post("/rpc/render", response_model=RenderResponse)
    async def rpc_render(request: Request, payload: RenderRequest) -> RenderResponse:
        _verify_rpc_auth(
            request,
            await request.body(),
            expected_path="/rpc/render",
            secret=str(getattr(app.state, "rpc_secret", "") or ""),
        )
        corr = _extract_correlation_fields(request)
        target = str(payload.url)
        allowed, reason = await async_validate_target_url(
            target, dns_resolver=app.state.dns_resolver
        )
        if not allowed:
            _log_event(logging.WARNING, "render_ssrf_blocked", reason=reason, **corr)
            return RenderResponse(status="SSRF_BLOCKED")

        storage_state_path: Path | None = None
        session_tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        pw = None
        browser = None
        context = None
        try:
            if payload.ats_platform in _AUTH_PLATFORMS:
                if payload.storage_state_b64 is not None:
                    try:
                        raw_state = _decode_inline_storage_state(payload.storage_state_b64)
                        session_tmp_dir, storage_state_path = _write_ephemeral_session_file(
                            raw_state
                        )
                    except ValueError as exc:
                        _log_event(
                            logging.WARNING,
                            "render_session_state_rejected",
                            ats_platform=payload.ats_platform,
                            reason=_classify_artifact_rejection(exc),
                            **corr,
                        )
                        return RenderResponse(status="BOT_BLOCKED")
                else:
                    storage_state_path = resolve_session_state_path(
                        payload.ats_platform,
                        sessions_dir=app.state.sessions_dir,
                    )
                if storage_state_path is None:
                    _log_event(
                        logging.WARNING,
                        "auth_session_expired",
                        ats_platform=payload.ats_platform,
                        stage="rpc_render",
                    )
                    return RenderResponse(status="BOT_BLOCKED")

            sem: asyncio.Semaphore = app.state.browser_semaphore
            async with sem:
                try:
                    factory = app.state.browser_context_factory
                    if factory is not None:
                        context = await factory()
                    else:
                        pw, browser, context = await _default_browser_context(
                            app, storage_state_path=storage_state_path
                        )

                    await attach_ssrf_route_interceptor(
                        context, dns_resolver=app.state.dns_resolver
                    )
                    page = await context.new_page()
                    response = await page.goto(
                        target, timeout=payload.timeout_ms, wait_until=payload.wait_until
                    )
                    final_url = str(getattr(page, "url", target) or target)
                    final_allowed, final_reason = await async_validate_target_url(
                        final_url, dns_resolver=app.state.dns_resolver
                    )
                    if not final_allowed:
                        _log_event(
                            logging.WARNING, "render_redirect_ssrf_blocked", reason=final_reason
                        )
                        return RenderResponse(status="SSRF_BLOCKED")

                    http_status = int(response.status) if response is not None else 200
                    raw_html = await page.content()
                    sanitized_html = sanitize_rendered_html(raw_html)
                    final_parsed = _URL_ADAPTER.validate_python(final_url)

                    if payload.ats_platform in _AUTH_PLATFORMS and detect_login_wall(
                        final_url, sanitized_html
                    ):
                        _log_event(
                            logging.WARNING,
                            "auth_session_expired",
                            ats_platform=payload.ats_platform,
                            stage="rpc_render",
                        )
                        return RenderResponse(
                            status="BOT_BLOCKED",
                            final_url=final_parsed,
                            http_status=http_status,
                            html_sanitized=sanitized_html,
                        )

                    if http_status in {404, 410}:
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
                    if http_status >= 400:
                        return RenderResponse(
                            status="FAILED",
                            final_url=final_parsed,
                            http_status=http_status,
                            html_sanitized=sanitized_html,
                        )
                    if any(m in sanitized_html.lower() for m in _EXPIRED_MARKERS):
                        return RenderResponse(
                            status="EXPIRED_OR_404",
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
                finally:
                    await _close_browser_resources(context, browser, pw, stage="rpc_render")
        except Exception as exc:
            _log_event(logging.WARNING, "render_failed", error=type(exc).__name__)
            return RenderResponse(status="FAILED")
        finally:
            if session_tmp_dir is not None:
                session_tmp_dir.cleanup()

    @app.post("/rpc/extract-form", response_model=ExtractFormResponse)
    async def rpc_extract_form(
        request: Request, payload: ExtractFormRequest
    ) -> ExtractFormResponse:
        _verify_rpc_auth(
            request,
            await request.body(),
            expected_path="/rpc/extract-form",
            secret=str(getattr(app.state, "rpc_secret", "") or ""),
        )
        corr = _extract_correlation_fields(request)
        target = str(payload.target_url)
        allowed, reason = await async_validate_target_url(
            target, dns_resolver=app.state.dns_resolver
        )
        if not allowed:
            _log_event(logging.WARNING, "extract_form_ssrf_blocked", reason=reason, **corr)
            return ExtractFormResponse(status="SSRF_BLOCKED")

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
                    target, timeout=payload.timeout_ms, wait_until="domcontentloaded"
                )
                final_url = str(getattr(page, "url", target) or target)
                final_allowed, _ = await async_validate_target_url(
                    final_url, dns_resolver=app.state.dns_resolver
                )
                if not final_allowed:
                    return ExtractFormResponse(status="SSRF_BLOCKED")

                http_status = int(response.status) if response is not None else 200
                extracted = await extract_generic_form_schema(page, http_status=http_status)
                post_url = str(getattr(page, "url", final_url) or final_url)
                post_allowed, _ = await async_validate_target_url(
                    post_url, dns_resolver=app.state.dns_resolver
                )
                if not post_allowed:
                    return ExtractFormResponse(status="SSRF_BLOCKED")

                return ExtractFormResponse(
                    status=extracted["status"],
                    final_url=_URL_ADAPTER.validate_python(post_url),
                    fields=[
                        ExtractedFormField.model_validate(f) for f in extracted.get("fields", [])
                    ],
                )
            except Exception as exc:
                _log_event(logging.WARNING, "extract_form_failed", error=type(exc).__name__)
                return ExtractFormResponse(status="FAILED")
            finally:
                await _close_browser_resources(context, browser, pw, stage="rpc_extract_form")

    @app.post("/rpc/submit", response_model=SubmitResponse)
    async def rpc_submit(request: Request, payload: SubmitRequest) -> SubmitResponse:
        _verify_rpc_auth(
            request,
            await request.body(),
            expected_path="/rpc/submit",
            secret=str(getattr(app.state, "rpc_secret", "") or ""),
        )
        corr = _extract_correlation_fields(request)
        corr.setdefault("job_id", str(payload.job_id))
        if payload.ats_platform == "generic_form" and payload.auto_submit:
            _log_event(
                logging.WARNING,
                "generic_form_auto_submit_rejected",
                **corr,
            )
            return SubmitResponse(status="FAILED")
        if payload.auto_submit:
            unapproved = [
                key
                for key in payload.screening_answers
                if not _is_sensitive_approved(key, payload.approved_sensitive_fields)
            ]
            if unapproved:
                _log_event(
                    logging.WARNING,
                    "submit_unapproved_sensitive_field",
                    unapproved_count=len(unapproved),
                    **corr,
                )
                return SubmitResponse(status="FAILED")

        target = str(payload.target_url)
        allowed, reason = await async_validate_target_url(
            target, dns_resolver=app.state.dns_resolver
        )
        if not allowed:
            _log_event(
                logging.WARNING,
                "submit_ssrf_blocked",
                reason=reason,
                **corr,
            )
            return SubmitResponse(status="FAILED")

        inline_mode = payload.pdf_bytes_b64 is not None
        want_inline_screenshot = payload.return_screenshot_inline or inline_mode
        tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        try:
            if inline_mode:
                assert payload.pdf_bytes_b64 is not None
                pdf_bytes = _decode_inline_pdf(payload.pdf_bytes_b64, payload.pdf_sha256)
                tmp_dir = tempfile.TemporaryDirectory(prefix="juab_submit_")
                tmp_root = Path(tmp_dir.name)
                pdf_resolved = tmp_root / "resume.pdf"
                pdf_resolved.write_bytes(pdf_bytes)
                screenshot_resolved = tmp_root / f"{payload.job_id}.png"
            elif payload.pdf_path:
                pdf_resolved = resolve_artifact_path(
                    payload.pdf_path, artifacts_dir=app.state.artifacts_dir
                )
                screenshot_resolved = resolve_artifact_path(
                    f"confirmations/{payload.job_id}.png", artifacts_dir=app.state.artifacts_dir
                )
            else:
                _log_event(logging.WARNING, "submit_missing_pdf", **corr)
                return SubmitResponse(status="FAILED")
        except ValueError as exc:
            _log_event(
                logging.WARNING,
                "submit_artifact_rejected",
                reason=_classify_artifact_rejection(exc),
                **corr,
            )
            if tmp_dir is not None:
                tmp_dir.cleanup()
            return SubmitResponse(status="FAILED")

        storage_state_path: Path | None = None
        session_tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        pw = None
        browser = None
        context = None
        try:
            if payload.ats_platform in _AUTH_PLATFORMS:
                if payload.storage_state_b64 is not None:
                    try:
                        raw_state = _decode_inline_storage_state(payload.storage_state_b64)
                        session_tmp_dir, storage_state_path = _write_ephemeral_session_file(
                            raw_state
                        )
                    except ValueError as exc:
                        _log_event(
                            logging.WARNING,
                            "submit_session_state_rejected",
                            ats_platform=payload.ats_platform,
                            reason=_classify_artifact_rejection(exc),
                            **corr,
                        )
                        return SubmitResponse(
                            status="CAPTCHA_PAUSED",
                            handoff_url=_build_handoff_url(payload.job_id),
                        )
                else:
                    storage_state_path = resolve_session_state_path(
                        payload.ats_platform,
                        sessions_dir=app.state.sessions_dir,
                    )
                if storage_state_path is None:
                    _log_event(
                        logging.WARNING,
                        "auth_session_expired",
                        ats_platform=payload.ats_platform,
                        stage="rpc_submit",
                        **corr,
                    )
                    return SubmitResponse(
                        status="CAPTCHA_PAUSED",
                        handoff_url=_build_handoff_url(payload.job_id),
                    )

            sem: asyncio.Semaphore = app.state.browser_semaphore
            async with sem:
                try:
                    factory = app.state.browser_context_factory
                    if factory is not None:
                        context = await factory()
                    else:
                        pw, browser, context = await _default_browser_context(
                            app, storage_state_path=storage_state_path
                        )

                    await attach_ssrf_route_interceptor(
                        context, dns_resolver=app.state.dns_resolver
                    )
                    page = await context.new_page()
                    response = await page.goto(target, timeout=20000, wait_until="domcontentloaded")
                    final_url = str(getattr(page, "url", target) or target)
                    final_allowed, _ = await async_validate_target_url(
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
                        "workable": run_workable_playbook,
                        "wellfound": run_wellfound_playbook,
                        "indeed": run_indeed_playbook,
                        "trulyremotework": run_trulyremotework_playbook,
                        "trulyremote": run_trulyremote_playbook,
                        "myjobmag": run_myjobmag_playbook,
                        "jobberman": run_jobberman_playbook,
                        "generic_form": run_generic_form_playbook,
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
                    screenshot_b64: str | None = None
                    screenshot_path_out: str | None = result.confirmation_screenshot_path
                    if want_inline_screenshot:
                        screenshot_b64 = _encode_inline_screenshot(screenshot_resolved)
                        if inline_mode:
                            screenshot_path_out = None
                    _log_event(
                        logging.INFO,
                        "submit_playbook_completed",
                        ats_platform=payload.ats_platform,
                        status=result.status,
                        auto_submit=payload.auto_submit,
                        inline_pdf=inline_mode,
                        **corr,
                    )
                    return SubmitResponse(
                        status=result.status,
                        missing_question=result.missing_question,
                        handoff_url=handoff_url,
                        confirmation_screenshot_path=screenshot_path_out,
                        confirmation_screenshot_b64=screenshot_b64,
                        confirmation_id=result.confirmation_id,
                        redirect_url=result.redirect_url,
                    )
                finally:
                    await _close_browser_resources(context, browser, pw, stage="rpc_submit")
        except Exception as exc:
            _log_event(
                logging.WARNING,
                "submit_playbook_failed",
                error=type(exc).__name__,
                **corr,
            )
            return SubmitResponse(status="FAILED")
        finally:
            if session_tmp_dir is not None:
                session_tmp_dir.cleanup()
            if tmp_dir is not None:
                tmp_dir.cleanup()

    return app


app = create_playwright_app()
