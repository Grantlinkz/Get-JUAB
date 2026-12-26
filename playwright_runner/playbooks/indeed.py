"""Deterministic Indeed Easy Apply (`indeed.com`) multi-step authenticated playbook."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from playwright_runner.playbooks.base import (
    PlaybookResult,
    _escape_css_attr,
    detect_bot_block,
    detect_captcha,
    detect_login_wall,
)

_INDEED_FORM_SELECTOR = (
    'form[data-indeed-form="true"], form#ia-apply-form, .ia-BasePage-component form, form'
)
_INDEED_RESUME_SELECTOR = 'input[type="file"][name="resume"], input[type="file"]'
_INDEED_NEXT_SELECTOR = 'button[data-indeed-next="true"], button[data-testid="continue-button"], button.ia-continueButton'
_INDEED_SUBMIT_SELECTOR = (
    'button[data-indeed-submit="true"], '
    'button[type="submit"][data-action="submit"], '
    'button[type="submit"]'
)
_INDEED_CONFIRMATION_SELECTOR = (
    '[data-indeed-confirmation="true"], .ia-ConfirmationPage, #ia-confirmation'
)
_INDEED_EXTERNAL_APPLY_SELECTOR = (
    '[data-indeed-external-apply="true"], a[data-tn-element="apply-button"]'
)

_INDEED_FIELD_SELECTORS: dict[str, str] = {
    "full_name": 'input[name="name"], input[name="full_name"], input[id="input-applicant.name"]',
    "email": 'input[name="email"], input[type="email"], input[id="input-applicant.email"]',
    "phone": 'input[name="phone"], input[type="tel"], input[id="input-applicant.phoneNumber"]',
    "location": 'input[name="location"], input[id="input-applicant.location"]',
}


def _is_unexpected_external_redirect(url: str) -> bool:
    host = urlparse(url).netloc.lower().split(":")[0]
    if not host:
        return False
    # Allow mock test host and indeed domains; reject unexpected external ATS redirects.
    return not (
        host == "indeed.com" or host.endswith(".indeed.com") or host == "mock-ats.example.com"
    )


async def run_indeed_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
    max_steps: int = 6,
) -> PlaybookResult:
    """Execute bounded multi-step Indeed Easy Apply modal loop."""
    normalized_answers = {k.strip().lower(): v for k, v in screening_answers.items()}

    for _step in range(max_steps):
        html_text = await page.content()
        current_url = str(getattr(page, "url", "") or "")
        if detect_bot_block(html_text, http_status=http_status):
            return PlaybookResult(status="BOT_BLOCKED")
        if detect_captcha(html_text) or detect_login_wall(current_url, html_text):
            return PlaybookResult(status="CAPTCHA_PAUSED")

        if _is_unexpected_external_redirect(current_url):
            return PlaybookResult(status="FAILED")

        external_btn = await page.query_selector(_INDEED_EXTERNAL_APPLY_SELECTOR)
        form_el = await page.query_selector(_INDEED_FORM_SELECTOR)
        if external_btn is not None and form_el is None:
            return PlaybookResult(status="FAILED")

        conf_el = await page.query_selector(_INDEED_CONFIRMATION_SELECTOR)
        if conf_el is not None and auto_submit:
            if screenshot_path:
                await page.screenshot(path=screenshot_path, full_page=True)
            conf_id = await conf_el.get_attribute("data-confirmation-id")
            return PlaybookResult(
                status="SUBMITTED",
                confirmation_id=conf_id or "CONFIRMED",
                confirmation_screenshot_path=screenshot_path,
            )

        if form_el is None:
            return PlaybookResult(status="FAILED")

        resume_input = await page.query_selector(_INDEED_RESUME_SELECTOR)
        if resume_input is not None:
            await resume_input.set_input_files(pdf_path)

        for key, selector in _INDEED_FIELD_SELECTORS.items():
            answer = normalized_answers.get(key.lower())
            if answer is None:
                continue
            el = await page.query_selector(selector)
            if el is not None:
                await el.fill(str(answer))

        for key, val in screening_answers.items():
            if key.lower() in _INDEED_FIELD_SELECTORS:
                continue
            escaped_key = _escape_css_attr(key)
            custom_sel = (
                f'[name="{escaped_key}"], [id="{escaped_key}"], [data-question-key="{escaped_key}"]'
            )
            el = await page.query_selector(custom_sel)
            if el is not None:
                await el.fill(str(val))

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
                        return f.getAttribute('data-question-key') || f.getAttribute('name') || f.id || `indeed_step_q_${idx}`;
                    }
                }
                return null;
            }""",
            _INDEED_FORM_SELECTOR,
        )
        if missing_question:
            return PlaybookResult(status="PAUSED_QUESTION", missing_question=str(missing_question))

        js_valid: bool = await page.evaluate(
            """(formSel) => {
                const form = document.querySelector(formSel);
                return form ? form.checkValidity() : false;
            }""",
            _INDEED_FORM_SELECTOR,
        )
        if not js_valid:
            return PlaybookResult(status="FAILED")

        submit_btn = await page.query_selector(_INDEED_SUBMIT_SELECTOR)
        if submit_btn is not None:
            if not auto_submit:
                return PlaybookResult(status="READY_TO_SUBMIT")

            await submit_btn.click()
            post_html = await page.content()
            post_url = str(getattr(page, "url", "") or "")
            if detect_bot_block(post_html):
                return PlaybookResult(status="BOT_BLOCKED")
            if detect_captcha(post_html) or detect_login_wall(post_url, post_html):
                return PlaybookResult(status="CAPTCHA_PAUSED")

            if screenshot_path:
                await page.screenshot(path=screenshot_path, full_page=True)
            post_conf = await page.query_selector(_INDEED_CONFIRMATION_SELECTOR)
            if post_conf is None:
                return PlaybookResult(
                    status="SUBMIT_UNKNOWN",
                    confirmation_screenshot_path=screenshot_path,
                )
            conf_id = await post_conf.get_attribute("data-confirmation-id")
            return PlaybookResult(
                status="SUBMITTED",
                confirmation_id=conf_id or "CONFIRMED",
                confirmation_screenshot_path=screenshot_path,
            )

        next_btn = await page.query_selector(_INDEED_NEXT_SELECTOR)
        if next_btn is None:
            return PlaybookResult(status="FAILED")
        await next_btn.click()

    return PlaybookResult(status="FAILED")
