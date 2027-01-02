"""Deterministic Jobberman (`jobberman.com`) multi-step authenticated playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    PlaybookResult,
    detect_bot_block,
    detect_captcha,
    detect_login_wall,
    detect_missing_required_question,
    fill_custom_screening_answers,
    is_offsite_host,
)

_ALLOWED_DOMAINS: tuple[str, ...] = ("jobberman.com",)

_JOBBERMAN_FORM_SELECTOR = (
    'form[data-jobberman-form="true"], form#jobberman-apply-form, form.apply-modal-form, form'
)
_JOBBERMAN_RESUME_SELECTOR = (
    'input[type="file"][name="cv"], input[type="file"][name="resume"], input[type="file"]'
)
_JOBBERMAN_NEXT_SELECTOR = (
    'button[data-jobberman-next="true"], '
    'button[data-testid="continue-button"], '
    "button.jobberman-continue-btn"
)
_JOBBERMAN_FINAL_SUBMIT_SELECTOR = (
    'button[data-jobberman-submit="true"], button[type="submit"][data-action="submit"]'
)
_JOBBERMAN_CONFIRMATION_SELECTOR = (
    '[data-jobberman-confirmation="true"], .application-confirmation, #jobberman-confirmation'
)
_JOBBERMAN_APPLY_TRIGGER_SELECTOR = (
    'button[data-jobberman-apply="true"], button[data-testid="apply-button"]'
)

_JOBBERMAN_FIELD_SELECTORS: dict[str, str] = {
    "full_name": 'input[name="name"], input[name="full_name"], input[id="full_name"]',
    "email": 'input[name="email"], input[type="email"], input[id="email"]',
    "phone": 'input[name="phone"], input[type="tel"], input[id="phone"]',
    "location": 'input[name="location"], input[id="location"]',
}


async def run_jobberman_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
    max_steps: int = 6,
) -> PlaybookResult:
    """Execute bounded multi-step authenticated Jobberman apply modal loop."""
    normalized_answers = {k.strip().lower(): v for k, v in screening_answers.items()}

    for step in range(max_steps):
        html_text = await page.content()
        current_url = str(getattr(page, "url", "") or "")
        if detect_bot_block(html_text, http_status=http_status):
            return PlaybookResult(status="BOT_BLOCKED")
        if detect_captcha(html_text) or detect_login_wall(current_url, html_text):
            return PlaybookResult(status="CAPTCHA_PAUSED")
        if is_offsite_host(current_url, allowed_domains=_ALLOWED_DOMAINS):
            return PlaybookResult(status="FAILED")

        conf_el = await page.query_selector(_JOBBERMAN_CONFIRMATION_SELECTOR)
        if conf_el is not None and auto_submit:
            if screenshot_path:
                await page.screenshot(path=screenshot_path, full_page=True)
            conf_id = await conf_el.get_attribute("data-confirmation-id")
            return PlaybookResult(
                status="SUBMITTED",
                confirmation_id=conf_id or "CONFIRMED",
                confirmation_screenshot_path=screenshot_path,
            )

        form_el = await page.query_selector(_JOBBERMAN_FORM_SELECTOR)
        if form_el is None and step == 0:
            apply_btn = await page.query_selector(_JOBBERMAN_APPLY_TRIGGER_SELECTOR)
            if apply_btn is not None:
                await apply_btn.click()
                continue
        if form_el is None:
            return PlaybookResult(status="FAILED")

        resume_input = await page.query_selector(_JOBBERMAN_RESUME_SELECTOR)
        if resume_input is not None:
            await resume_input.set_input_files(pdf_path)

        for key, selector in _JOBBERMAN_FIELD_SELECTORS.items():
            answer = normalized_answers.get(key.lower())
            if answer is None:
                continue
            el = await page.query_selector(selector)
            if el is not None:
                await el.fill(str(answer))

        await fill_custom_screening_answers(
            page,
            _JOBBERMAN_FORM_SELECTOR,
            screening_answers,
            skip_keys=frozenset(k.lower() for k in _JOBBERMAN_FIELD_SELECTORS),
        )

        missing_question = await detect_missing_required_question(page, _JOBBERMAN_FORM_SELECTOR)
        if missing_question:
            return PlaybookResult(status="PAUSED_QUESTION", missing_question=str(missing_question))

        js_valid: bool = await page.evaluate(
            """(formSel) => {
                const form = document.querySelector(formSel);
                return form ? form.checkValidity() : false;
            }""",
            _JOBBERMAN_FORM_SELECTOR,
        )
        if not js_valid:
            return PlaybookResult(status="FAILED")

        submit_btn = await page.query_selector(_JOBBERMAN_FINAL_SUBMIT_SELECTOR)
        if submit_btn is None:
            next_btn = await page.query_selector(_JOBBERMAN_NEXT_SELECTOR)
            if next_btn is not None:
                await next_btn.click()
                continue
            generic_submit = await page.query_selector(
                'button[type="submit"], input[type="submit"]'
            )
            if generic_submit is None:
                return PlaybookResult(status="FAILED")
            label_parts = [
                str(await generic_submit.inner_text() or ""),
                str(await generic_submit.get_attribute("aria-label") or ""),
                str(await generic_submit.get_attribute("value") or ""),
            ]
            label_text = " ".join(label_parts).lower()
            is_intermediate = (
                any(tok in label_text for tok in ("continue", "next", "review"))
                and "submit" not in label_text
            )
            if is_intermediate:
                await generic_submit.click()
                continue
            submit_btn = generic_submit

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
        post_conf = await page.query_selector(_JOBBERMAN_CONFIRMATION_SELECTOR)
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

    return PlaybookResult(status="FAILED")
