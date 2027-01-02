"""Deterministic MyJobMag (`myjobmag.com`) authenticated playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    detect_bot_block,
    detect_captcha,
    detect_login_wall,
    execute_ats_playbook,
    is_offsite_host,
)

_ALLOWED_DOMAINS: tuple[str, ...] = ("myjobmag.com",)

MYJOBMAG_CONFIG = AtsPlaybookConfig(
    platform="myjobmag",
    form_selector=(
        'form[data-myjobmag-form="true"], form#job-application-form, form.apply-form, form'
    ),
    resume_input_selector=(
        'input[type="file"][name="cv"], input[type="file"][name="resume"], input[type="file"]'
    ),
    submit_button_selector=(
        'button[data-myjobmag-submit="true"], button[type="submit"], input[type="submit"]'
    ),
    confirmation_selector=(
        '[data-myjobmag-confirmation="true"], .application-success, .apply-confirmation'
    ),
    field_selectors={
        "full_name": 'input[name="name"], input[name="full_name"], input[id="full_name"]',
        "first_name": 'input[name="first_name"], input[id="first_name"]',
        "last_name": 'input[name="last_name"], input[id="last_name"]',
        "email": 'input[name="email"], input[type="email"], input[id="email"]',
        "phone": 'input[name="phone"], input[type="tel"], input[id="phone"]',
        "location": 'input[name="location"], input[id="location"]',
        "linkedin": 'input[name="linkedin"], input[name="linkedin_url"]',
        "cover_letter": 'textarea[name="cover_letter"], textarea[name="message"]',
    },
)

_APPLY_TRIGGER_SELECTOR = (
    'button[data-myjobmag-apply="true"], a[data-myjobmag-apply="true"], button.apply-btn'
)


async def run_myjobmag_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute deterministic authenticated MyJobMag application flow."""
    html_text = await page.content()
    current_url = str(getattr(page, "url", "") or "")
    if detect_bot_block(html_text, http_status=http_status):
        return PlaybookResult(status="BOT_BLOCKED")
    if detect_captcha(html_text) or detect_login_wall(current_url, html_text):
        return PlaybookResult(status="CAPTCHA_PAUSED")
    if is_offsite_host(current_url, allowed_domains=_ALLOWED_DOMAINS):
        return PlaybookResult(status="FAILED")

    form_el = await page.query_selector(MYJOBMAG_CONFIG.form_selector)
    if form_el is None:
        apply_btn = await page.query_selector(_APPLY_TRIGGER_SELECTOR)
        if apply_btn is not None:
            await apply_btn.click()
            html_after = await page.content()
            url_after = str(getattr(page, "url", "") or "")
            if detect_bot_block(html_after, http_status=http_status):
                return PlaybookResult(status="BOT_BLOCKED")
            if detect_captcha(html_after) or detect_login_wall(url_after, html_after):
                return PlaybookResult(status="CAPTCHA_PAUSED")
            if is_offsite_host(url_after, allowed_domains=_ALLOWED_DOMAINS):
                return PlaybookResult(status="FAILED")

    return await execute_ats_playbook(
        page,
        MYJOBMAG_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
