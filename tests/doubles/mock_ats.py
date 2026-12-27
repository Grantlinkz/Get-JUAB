"""Local HTTP/HTML mock ATS servers and fake Playwright context for integration & chaos tests."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx


@dataclass
class MockAtsState:
    """Thread-safe shared state for `MockAtsServer`."""

    submissions: list[dict[str, Any]] = field(default_factory=list)
    response_delay_seconds: float = 0.0
    on_request_received: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reset(self) -> None:
        with self.lock:
            self.submissions.clear()
            self.response_delay_seconds = 0.0
            self.on_request_received.clear()


def _render_ats_html(platform: str, query: dict[str, list[str]]) -> tuple[int, str]:
    if query.get("cloudflare") == ["1"]:
        return (
            403,
            "<html><title>Attention Required! | Cloudflare</title><body>cf-browser-verification</body></html>",
        )

    captcha_snippet = (
        '<div class="g-recaptcha" data-captcha="true"></div>'
        if query.get("captcha") == ["1"]
        else ""
    )
    ssrf_url = query.get("ssrf_subresource", [""])[0]
    ssrf_snippet = f'<iframe src="{ssrf_url}"></iframe>' if ssrf_url else ""
    extra_req = (
        '<input type="text" name="custom_work_auth" data-question-key="custom_work_auth" required />'
        if query.get("missing") == ["1"]
        else ""
    )

    if query.get("login") == ["1"]:
        return (
            200,
            '<html><body data-login-wall="true">Please sign in to apply</body></html>',
        )

    if platform == "wellfound":
        note_req = "required" if query.get("missing_note") == ["1"] else ""
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form data-wellfound-form="true">'
            '<input name="full_name" required />'
            '<input name="email" type="email" required />'
            '<input type="file" name="resume" />'
            f'<textarea name="wellfound_intro_note" {note_req}></textarea>'
            f"{extra_req}"
            '<button type="submit" data-wellfound-submit="true" data-confirm-attr="data-wellfound-confirmation" data-confirm-id="WF-CONF-004">Submit</button>'
            "</form>"
            "</body></html>"
        )
    if platform == "indeed":
        if query.get("external") == ["1"]:
            return 200, (
                '<html><body><a data-indeed-external-apply="true" href="https://boards.greenhouse.io/acme/jobs/1">Apply</a></body></html>'
            )
        step = query.get("step", ["1"])[0]
        if step == "1":
            return 200, (
                f"<html><body>{captcha_snippet}{ssrf_snippet}"
                '<form data-indeed-form="true">'
                '<input name="full_name" required />'
                '<input name="email" type="email" required />'
                '<input type="file" name="resume" />'
                '<button type="button" data-indeed-next="true" data-next-url="https://mock-ats.example.com/indeed/apply?step=2">Continue</button>'
                "</form>"
                "</body></html>"
            )
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form data-indeed-form="true">'
            f"{extra_req}"
            '<button type="submit" data-indeed-submit="true" data-confirm-attr="data-indeed-confirmation" data-confirm-id="INDEED-CONF-005">Submit</button>'
            "</form>"
            "</body></html>"
        )
    if platform == "trulyremotework":
        if query.get("external") == ["1"]:
            return 200, (
                '<html><body><a data-trulyremotework-external-apply="true" '
                'href="https://boards.greenhouse.io/acme/jobs/42">Apply Externally</a></body></html>'
            )
        if query.get("mailto") == ["1"]:
            return 200, (
                '<html><body><a href="mailto:hiring@acme.example.com">Email Resume</a></body></html>'
            )
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form data-trulyremotework-form="true">'
            '<input name="full_name" required />'
            '<input name="email" type="email" required />'
            '<input type="file" name="resume" />'
            f"{extra_req}"
            '<button type="submit" data-trulyremotework-submit="true" data-confirm-attr="data-trulyremotework-confirmation" data-confirm-id="TRW-CONF-006">Submit</button>'
            "</form>"
            "</body></html>"
        )
    if platform == "trulyremote":
        if query.get("external") == ["1"]:
            return 200, (
                '<html><body><a data-trulyremote-external-apply="true" '
                'href="https://jobs.lever.co/acme/99">Apply Externally</a></body></html>'
            )
        if query.get("mailto") == ["1"]:
            return 200, (
                '<html><body><a href="mailto:jobs@beta.example.com">Email Resume</a></body></html>'
            )
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form data-trulyremote-form="true">'
            '<input name="full_name" required />'
            '<input name="email" type="email" required />'
            '<input type="file" name="resume" />'
            f"{extra_req}"
            '<button type="submit" data-trulyremote-submit="true" data-confirm-attr="data-trulyremote-confirmation" data-confirm-id="TR-CONF-007">Submit</button>'
            "</form>"
            "</body></html>"
        )
    if platform == "myjobmag":
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form data-myjobmag-form="true">'
            '<input name="full_name" required />'
            '<input name="email" type="email" required />'
            '<input type="file" name="cv" />'
            f"{extra_req}"
            '<button type="submit" data-myjobmag-submit="true" data-confirm-attr="data-myjobmag-confirmation" data-confirm-id="MJM-CONF-008">Submit</button>'
            "</form>"
            "</body></html>"
        )
    if platform == "jobberman":
        step = query.get("step", ["1"])[0]
        if step == "1":
            return 200, (
                f"<html><body>{captcha_snippet}{ssrf_snippet}"
                '<form data-jobberman-form="true">'
                '<input name="full_name" required />'
                '<input name="email" type="email" required />'
                '<input type="file" name="cv" />'
                '<button type="button" data-jobberman-next="true" '
                'data-next-url="https://mock-ats.example.com/jobberman/apply?step=2">Continue</button>'
                "</form>"
                "</body></html>"
            )
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form data-jobberman-form="true">'
            f"{extra_req}"
            '<button type="submit" data-jobberman-submit="true" data-confirm-attr="data-jobberman-confirmation" data-confirm-id="JB-CONF-009">Submit</button>'
            "</form>"
            "</body></html>"
        )
    if platform == "greenhouse":
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form id="application_form">'
            '<input id="first_name" name="first_name" required />'
            '<input id="last_name" name="last_name" required />'
            '<input id="email" name="email" required />'
            '<input id="resume" type="file" name="resume" />'
            f"{extra_req}"
            '<input id="submit_app" type="submit" value="Submit" data-confirm-id-attr="application_confirmation" data-confirm-id="GH-CONF-001" />'
            "</form>"
            "</body></html>"
        )
    if platform == "lever":
        return 200, (
            f"<html><body>{captcha_snippet}{ssrf_snippet}"
            '<form class="application-form">'
            '<input name="name" required />'
            '<input name="email" required />'
            '<input type="file" name="resume" />'
            f"{extra_req}"
            '<button type="submit" class="postings-btn" data-confirm-class="application-confirmation" data-confirm-id="LEVER-CONF-002">Submit</button>'
            "</form>"
            "</body></html>"
        )
    return 200, (
        f"<html><body>{captcha_snippet}{ssrf_snippet}"
        '<form data-ashby-form="true">'
        '<input name="_systemfield_name" required />'
        '<input name="_systemfield_email" required />'
        '<input type="file" name="resume" />'
        f"{extra_req}"
        '<button type="submit" data-confirm-attr="data-ashby-confirmation" data-confirm-id="ASHBY-CONF-003">Submit</button>'
        "</form>"
        "</body></html>"
    )


class MockAtsServer:
    """Local HTTP server hosting Greenhouse, Lever, Ashby HTML and mock `/rpc/submit`."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.state = MockAtsState()
        state = self.state

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if parsed.path == "/expired":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"Job has expired")
                    return
                if parsed.path in {
                    "/greenhouse/apply",
                    "/lever/apply",
                    "/ashby/apply",
                    "/wellfound/apply",
                    "/indeed/apply",
                    "/trulyremotework/apply",
                    "/trulyremote/apply",
                    "/myjobmag/apply",
                    "/jobberman/apply",
                }:
                    platform = parsed.path.split("/")[1]
                    code, html = _render_ats_html(platform, query)
                    self.send_response(code)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(html.encode("utf-8"))
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                if self.path != "/rpc/submit":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                with state.lock:
                    state.submissions.append(payload)
                    delay = state.response_delay_seconds
                state.on_request_received.set()
                if delay > 0:
                    time.sleep(delay)
                body = json.dumps(
                    {
                        "status": "SUBMITTED",
                        "confirmation_id": "CHAOS-CONF-001",
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        host_str = host.decode("utf-8") if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@dataclass
class _DomInput:
    tag: str
    attrs: dict[str, str]
    value: str = ""
    files: list[str] = field(default_factory=list)
    inner_text: str = ""

    @property
    def required(self) -> bool:
        return (
            "required" in self.attrs
            or self.attrs.get("aria-required") == "true"
            or self.attrs.get("data-required") == "true"
        )


class _SimpleDomParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[_DomInput] = []
        self.subresources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        self.elements.append(_DomInput(tag=t, attrs=attr_map))
        if t in {"iframe", "img", "script"} and attr_map.get("src"):
            self.subresources.append(attr_map["src"])


def _matches_single_selector(el: _DomInput, sel: str) -> bool:
    sel = sel.strip()
    if sel.startswith("#"):
        return el.attrs.get("id") == sel[1:]
    if sel.startswith("."):
        classes = el.attrs.get("class", "").split()
        return sel[1:] in classes
    tag_match = re.match(r"^([a-z0-9]+)", sel, re.I)
    if tag_match and el.tag != tag_match.group(1).lower():
        return False
    id_match = re.search(r"#([A-Za-z0-9_\-]+)", sel)
    if id_match and el.attrs.get("id") != id_match.group(1):
        return False
    class_match = re.search(r"\.([A-Za-z0-9_\-]+)", sel)
    if class_match and class_match.group(1) not in el.attrs.get("class", "").split():
        return False
    for attr_m in re.finditer(r'\[([a-z0-9_\-]+)(\*?="([^"]*)")?\]', sel, re.I):
        attr_name = attr_m.group(1).lower()
        op_val = attr_m.group(2)
        expected = attr_m.group(3)
        if attr_name not in el.attrs:
            return False
        if op_val and expected is not None:
            actual = el.attrs[attr_name]
            if op_val.startswith("*="):
                if expected not in actual:
                    return False
            elif actual != expected:
                return False
    return True


def _matches_selector(el: _DomInput, selector: str) -> bool:
    return any(_matches_single_selector(el, part) for part in selector.split(","))


class FakePlaywrightElement:
    """Fake Playwright ElementHandle backed by `_DomInput`."""

    def __init__(self, node: _DomInput, page: FakePlaywrightPage | None = None) -> None:
        self._node = node
        self._page = page

    async def fill(self, value: str) -> None:
        self._node.value = value

    async def set_input_files(self, files: str | list[str]) -> None:
        self._node.files = [files] if isinstance(files, str) else list(files)

    async def click(self) -> None:
        if self._page is not None:
            attrs = self._node.attrs
            is_continue = (
                attrs.get("data-indeed-next") == "true"
                or attrs.get("data-testid") == "continue-button"
                or "ia-continuebutton" in attrs.get("class", "").lower()
                or "continue" in (self._node.inner_text or "").lower()
            )
            if is_continue:
                self._page.continue_clicks += 1
            elif (
                attrs.get("type") == "submit"
                or attrs.get("data-indeed-submit") == "true"
                or attrs.get("data-wellfound-submit") == "true"
            ):
                self._page.final_submit_clicks += 1
                self._page.reveal_confirmation(attrs)
        next_url = self._node.attrs.get("data-next-url")
        if next_url and self._page is not None:
            await self._page.goto(next_url)
        return None

    async def get_attribute(self, name: str) -> str | None:
        return self._node.attrs.get(name.lower())

    async def inner_text(self) -> str:
        return self._node.inner_text or "Confirmed"


class _FakeRouteRequest:
    def __init__(self, url: str) -> None:
        self.url = url


class _FakeRoute:
    def __init__(self, url: str, context: FakePlaywrightContext) -> None:
        self.request = _FakeRouteRequest(url)
        self._context = context

    async def abort(self, _reason: str = "failed") -> None:
        self._context.blocked_urls.append(self.request.url)

    async def continue_(self) -> None:
        self._context.allowed_urls.append(self.request.url)


class _FakeHttpResponse:
    def __init__(self, status: int) -> None:
        self.status = status


class FakePlaywrightPage:
    """Fake Playwright Page fetching real HTML from `MockAtsServer` and enforcing route checks."""

    def __init__(self, context: FakePlaywrightContext) -> None:
        self._context = context
        self.url = ""
        self._html = ""
        self._elements: list[_DomInput] = []
        self.continue_clicks = 0
        self.final_submit_clicks = 0

    def reveal_confirmation(self, button_attrs: dict[str, str]) -> None:
        """Append confirmation markup to the fake DOM only after final submit."""
        conf_id = button_attrs.get("data-confirm-id")
        if not conf_id:
            return
        conf_attrs: dict[str, str] = {"data-confirmation-id": conf_id}
        if "data-confirm-attr" in button_attrs:
            conf_attrs[button_attrs["data-confirm-attr"]] = "true"
        if "data-confirm-id-attr" in button_attrs:
            conf_attrs["id"] = button_attrs["data-confirm-id-attr"]
        if "data-confirm-class" in button_attrs:
            conf_attrs["class"] = button_attrs["data-confirm-class"]
        self._elements.append(_DomInput(tag="div", attrs=conf_attrs, inner_text="Confirmed"))
        attr_str = " ".join(f'{k}="{v}"' for k, v in conf_attrs.items())
        self._html = self._html.replace("</body>", f"<div {attr_str}>Confirmed</div></body>")

    async def goto(self, url: str, **_kwargs: Any) -> _FakeHttpResponse:
        if self._context.route_handler is not None:
            await self._context.route_handler(_FakeRoute(url, self._context))
            if url in self._context.blocked_urls:
                raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            resp = await client.get(url)
        self.url = str(resp.url)
        self._html = resp.text
        parser = _SimpleDomParser()
        parser.feed(self._html)
        parser.close()
        self._elements = parser.elements

        # Exercise browser-level route interceptor on every subresource in the HTML.
        if self._context.route_handler is not None:
            for sub_url in parser.subresources:
                await self._context.route_handler(_FakeRoute(sub_url, self._context))
        return _FakeHttpResponse(resp.status_code)

    async def content(self) -> str:
        return self._html

    async def query_selector(self, selector: str) -> FakePlaywrightElement | None:
        for el in self._elements:
            if _matches_selector(el, selector):
                return FakePlaywrightElement(el, self)
        return None

    async def evaluate(self, script: str, _arg: Any = None) -> Any:
        if "checkValidity" in script:
            for el in self._elements:
                if (
                    el.tag in {"input", "select", "textarea"}
                    and el.required
                    and el.attrs.get("type") not in {"hidden", "file", "submit"}
                    and not el.value.strip()
                ):
                    return False
            return True
        for el in self._elements:
            if (
                el.tag in {"input", "select", "textarea"}
                and el.required
                and el.attrs.get("type") not in {"hidden", "file", "submit"}
                and not el.value.strip()
            ):
                return (
                    el.attrs.get("data-question-key")
                    or el.attrs.get("name")
                    or el.attrs.get("id")
                    or "unknown_question"
                )
        return None

    async def screenshot(self, *, path: str, **_kwargs: Any) -> None:
        Path(path).write_bytes(b"PNG_FAKE_CONFIRMATION")


class FakePlaywrightContext:
    """Fake Playwright BrowserContext supporting `route('**/*', ...)` and `new_page()`."""

    def __init__(self) -> None:
        self.route_handler: Any = None
        self.blocked_urls: list[str] = []
        self.allowed_urls: list[str] = []

    async def route(self, _pattern: str, handler: Any) -> None:
        self.route_handler = handler

    async def new_page(self) -> FakePlaywrightPage:
        return FakePlaywrightPage(self)

    async def close(self) -> None:
        return None
