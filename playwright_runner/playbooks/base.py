"""Shared deterministic ATS playbook engine (no CAPTCHA bypass, auto_submit=False default)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

AtsPlatform = Literal[
    "greenhouse",
    "lever",
    "ashby",
    "workable",
    "wellfound",
    "indeed",
    "trulyremotework",
    "trulyremote",
    "myjobmag",
    "jobberman",
    "generic_form",
]

PlaybookStatus = Literal[
    "SUBMITTED",
    "SUBMIT_UNKNOWN",
    "READY_TO_SUBMIT",
    "PAUSED_QUESTION",
    "CAPTCHA_PAUSED",
    "BOT_BLOCKED",
    "NO_CHANNEL",
    "FAILED",
]

_BOT_BLOCK_MARKERS: tuple[str, ...] = (
    "attention required! | cloudflare",
    "cf-browser-verification",
    "checking your browser before accessing",
    "just a moment...",
)
_CAPTCHA_MARKERS: tuple[str, ...] = (
    "g-recaptcha",
    "h-captcha",
    "cf-turnstile",
    "recaptcha/api.js",
    "hcaptcha.com/1/api.js",
    "challenges.cloudflare.com/turnstile",
    'data-captcha="true"',
)
_LOGIN_WALL_URL_MARKERS: tuple[str, ...] = (
    "/login",
    "/signin",
    "/sign-in",
    "secure.indeed.com/auth",
    "/account/login",
)
_LOGIN_WALL_HTML_MARKERS: tuple[str, ...] = (
    "sign in to apply",
    "log in to apply",
    "sign in to continue",
    "please sign in",
    "create an account to apply",
    'data-login-wall="true"',
)


@dataclass(frozen=True, slots=True)
class AtsPlaybookConfig:
    """Deterministic DOM selector configuration for an ATS platform."""

    platform: AtsPlatform
    form_selector: str
    resume_input_selector: str
    submit_button_selector: str
    confirmation_selector: str
    field_selectors: dict[str, str]


@dataclass(frozen=True, slots=True)
class PlaybookResult:
    """Structured outcome returned by an ATS playbook."""

    status: PlaybookStatus
    missing_question: str | None = None
    confirmation_id: str | None = None
    confirmation_screenshot_path: str | None = None
    redirect_url: str | None = None


def _escape_css_attr(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def detect_bot_block(html_text: str, http_status: int | None = None) -> bool:
    """Return True if HTTP status or HTML indicates a Cloudflare/bot block."""
    if http_status in {403, 429}:
        return True
    lowered = html_text.lower()
    return any(marker in lowered for marker in _BOT_BLOCK_MARKERS)


def detect_captcha(html_text: str) -> bool:
    """Return True if page HTML contains a CAPTCHA challenge (never automated)."""
    lowered = html_text.lower()
    return any(marker in lowered for marker in _CAPTCHA_MARKERS)


def detect_login_wall(url: str, html_text: str) -> bool:
    """Return True if URL or HTML indicates an expired session / login wall."""
    lowered_url = url.lower()
    if any(marker in lowered_url for marker in _LOGIN_WALL_URL_MARKERS):
        return True
    lowered_html = html_text.lower()
    return any(marker in lowered_html for marker in _LOGIN_WALL_HTML_MARKERS)


def is_offsite_host(url: str, *, allowed_domains: tuple[str, ...]) -> bool:
    """Return True if `url` points to a non-empty host outside `allowed_domains` and test mocks."""
    host = urlparse(url).netloc.lower().split(":")[0]
    if not host or host == "mock-ats.example.com":
        return False
    return not any(host == dom or host.endswith(f".{dom}") for dom in allowed_domains)


async def detect_external_apply_href(
    page: Any,
    *,
    external_link_selector: str,
    allowed_domains: tuple[str, ...],
) -> str | None:
    """Return an off-site apply URL or `mailto:` target if present on the page."""
    el = await page.query_selector(external_link_selector)
    if el is None:
        return None
    href = str(await el.get_attribute("href") or "").strip()
    if not href:
        return None
    if href.lower().startswith("mailto:"):
        return href
    if is_offsite_host(href, allowed_domains=allowed_domains):
        return href
    return None


async def fill_custom_screening_answers(
    page: Any,
    form_selector: str,
    screening_answers: dict[str, str],
    *,
    skip_keys: frozenset[str] = frozenset(),
) -> None:
    """Fill custom screening inputs matched by name/id/data-question-key or verified field signature."""
    for key, val in screening_answers.items():
        if key.lower() in skip_keys:
            continue
        if key.startswith("__juab_field_"):
            rest = key.removeprefix("__juab_field_")
            idx_part, _, sig_part = rest.partition(":")
            if idx_part.isdigit():
                await page.evaluate(
                    """([formSel, idx, expectedSig, val]) => {
                        const form = document.querySelector(formSel);
                        if (!form) return;
                        const fieldSig = (el) => {
                            const lbl = (el.labels && el.labels[0] ? el.labels[0].innerText : '')
                                || el.getAttribute('aria-label')
                                || el.getAttribute('placeholder')
                                || '';
                            const raw = `${el.tagName.toLowerCase()}|${el.type || ''}|${String(lbl).replace(/\\s+/g, ' ').trim().toLowerCase()}`;
                            let h = 2166136261;
                            for (let i = 0; i < raw.length; i++) {
                                h ^= raw.charCodeAt(i);
                                h = Math.imul(h, 16777619);
                            }
                            return (h >>> 0).toString(16).padStart(8, '0');
                        };
                        const isUnnamed = (el) => !el.getAttribute('data-question-key') && !el.getAttribute('name') && !el.id;
                        const fields = form.querySelectorAll('input, select, textarea');
                        let target = null;
                        const atIdx = fields[idx];
                        if (atIdx && atIdx.type !== 'hidden' && atIdx.type !== 'file' && atIdx.type !== 'submit' && isUnnamed(atIdx)) {
                            if (!expectedSig || fieldSig(atIdx) === expectedSig) {
                                target = atIdx;
                            }
                        }
                        if (!target && expectedSig) {
                            const matches = [];
                            for (const f of fields) {
                                if (f.type === 'hidden' || f.type === 'file' || f.type === 'submit') continue;
                                if (isUnnamed(f) && fieldSig(f) === expectedSig) {
                                    matches.push(f);
                                }
                            }
                            if (matches.length === 1) {
                                target = matches[0];
                            }
                        }
                        if (!target) return;
                        target.value = String(val);
                        target.dispatchEvent(new Event('input', { bubbles: true }));
                        target.dispatchEvent(new Event('change', { bubbles: true }));
                    }""",
                    [form_selector, int(idx_part), sig_part, str(val)],
                )
            continue
        if key == "unknown_question":
            await page.evaluate(
                """([formSel, val]) => {
                    const form = document.querySelector(formSel);
                    if (!form) return;
                    const fields = form.querySelectorAll('input, select, textarea');
                    for (const f of fields) {
                        if (f.type === 'hidden' || f.type === 'file' || f.type === 'submit') continue;
                        const req = f.required || f.getAttribute('aria-required') === 'true' || f.dataset.required === 'true';
                        if (!req || String(f.value || '').trim()) continue;
                        if (!f.getAttribute('data-question-key') && !f.getAttribute('name') && !f.id) {
                            f.value = String(val);
                            f.dispatchEvent(new Event('input', { bubbles: true }));
                            f.dispatchEvent(new Event('change', { bubbles: true }));
                            return;
                        }
                    }
                }""",
                [form_selector, str(val)],
            )
            continue
        escaped_key = _escape_css_attr(key)
        custom_sel = (
            f'[name="{escaped_key}"], [id="{escaped_key}"], [data-question-key="{escaped_key}"]'
        )
        el = await page.query_selector(custom_sel)
        if el is not None:
            await el.fill(str(val))


async def detect_missing_required_question(page: Any, form_selector: str) -> str | None:
    """Return the first unfilled required field key or verified field signature."""
    missing_question: str | None = await page.evaluate(
        """(formSel) => {
            const form = document.querySelector(formSel);
            if (!form) return null;
            const fields = form.querySelectorAll('input, select, textarea');
            for (let idx = 0; idx < fields.length; idx++) {
                const f = fields[idx];
                if (f.type === 'hidden' || f.type === 'file' || f.type === 'submit') continue;
                const req = f.required || f.getAttribute('aria-required') === 'true' || f.dataset.required === 'true';
                if (!req) continue;
                if (!String(f.value || '').trim()) {
                    const existingKey = f.getAttribute('data-question-key') || f.getAttribute('name') || f.id;
                    if (existingKey) return existingKey;
                    const lbl = (f.labels && f.labels[0] ? f.labels[0].innerText : '')
                        || f.getAttribute('aria-label')
                        || f.getAttribute('placeholder')
                        || '';
                    const raw = `${f.tagName.toLowerCase()}|${f.type || ''}|${String(lbl).replace(/\\s+/g, ' ').trim().toLowerCase()}`;
                    let h = 2166136261;
                    for (let i = 0; i < raw.length; i++) {
                        h ^= raw.charCodeAt(i);
                        h = Math.imul(h, 16777619);
                    }
                    return `__juab_field_${idx}:${(h >>> 0).toString(16).padStart(8, '0')}`;
                }
            }
            return null;
        }""",
        form_selector,
    )
    return str(missing_question) if missing_question else None


async def execute_ats_playbook(
    page: Any,
    config: AtsPlaybookConfig,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute deterministic pre-checks, PDF upload, field filling, and optional submit."""
    html_text = await page.content()
    if detect_bot_block(html_text, http_status=http_status):
        return PlaybookResult(status="BOT_BLOCKED")

    if detect_captcha(html_text):
        return PlaybookResult(status="CAPTCHA_PAUSED")

    # Pre-submit existence check: verify the application form is present.
    form_el = await page.query_selector(config.form_selector)
    if form_el is None:
        return PlaybookResult(status="FAILED")

    # Attach tailored resume PDF.
    resume_input = await page.query_selector(config.resume_input_selector)
    if resume_input is not None:
        await resume_input.set_input_files(pdf_path)

    # Fill known fields & screening answers.
    normalized_answers = {k.strip().lower(): v for k, v in screening_answers.items()}
    for key, selector in config.field_selectors.items():
        answer = normalized_answers.get(key.lower())
        if answer is None:
            continue
        el = await page.query_selector(selector)
        if el is not None:
            await el.fill(str(answer))

    await fill_custom_screening_answers(
        page,
        config.form_selector,
        screening_answers,
        skip_keys=frozenset(k.lower() for k in config.field_selectors),
    )

    missing_question = await detect_missing_required_question(page, config.form_selector)
    if missing_question:
        return PlaybookResult(status="PAUSED_QUESTION", missing_question=str(missing_question))

    # Run native JS form validation check before submit/handoff.
    js_valid: bool = await page.evaluate(
        """(formSel) => {
            const form = document.querySelector(formSel);
            return form ? form.checkValidity() : false;
        }""",
        config.form_selector,
    )
    if not js_valid:
        return PlaybookResult(status="FAILED")

    if not auto_submit:
        return PlaybookResult(status="READY_TO_SUBMIT")

    submit_btn = await page.query_selector(config.submit_button_selector)
    if submit_btn is None:
        return PlaybookResult(status="FAILED")

    await submit_btn.click()

    # Re-check for CAPTCHA or bot-block triggered on submit.
    post_html = await page.content()
    if detect_bot_block(post_html):
        return PlaybookResult(status="BOT_BLOCKED")
    if detect_captcha(post_html):
        return PlaybookResult(status="CAPTCHA_PAUSED")

    conf_el = await page.query_selector(config.confirmation_selector)
    conf_id: str | None = None
    if conf_el is not None:
        conf_id = await conf_el.get_attribute("data-confirmation-id")
        if not conf_id:
            text = (await conf_el.inner_text()).strip()
            conf_id = text[:128] if text else None

    saved_screenshot: str | None = None
    if screenshot_path:
        await page.screenshot(path=screenshot_path)
        saved_screenshot = screenshot_path

    result_status: PlaybookStatus = (
        "SUBMITTED" if (conf_el is not None and conf_id) else "SUBMIT_UNKNOWN"
    )
    return PlaybookResult(
        status=result_status,
        confirmation_id=conf_id,
        confirmation_screenshot_path=saved_screenshot,
    )
