"""Deterministic Wellfound (`wellfound.com`) authenticated playbook."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    detect_bot_block,
    detect_captcha,
    detect_login_wall,
    execute_ats_playbook,
)

WELLFOUND_CONFIG = AtsPlaybookConfig(
    platform="wellfound",
    form_selector='form[data-wellfound-form="true"], form#application_form, form',
    resume_input_selector='input[type="file"][name="resume"], input[type="file"]',
    submit_button_selector=(
        'button[data-wellfound-submit="true"], button[type="submit"], input[type="submit"]'
    ),
    confirmation_selector=(
        '[data-wellfound-confirmation="true"], '
        '[data-test="ApplicationConfirmation"], '
        ".application-confirmation"
    ),
    field_selectors={
        "full_name": 'input[name="name"], input[name="full_name"], input[id="name"]',
        "email": 'input[name="email"], input[type="email"], input[id="email"]',
        "phone": 'input[name="phone"], input[type="tel"]',
        "linkedin": 'input[name="linkedin"], input[name="linkedin_url"]',
        "github": 'input[name="github"], input[name="github_url"]',
        "location": 'input[name="location"]',
        "wellfound_intro_note": (
            'textarea[name="wellfound_intro_note"], '
            'textarea[name="intro_note"], '
            'textarea[name="note"], '
            'textarea[data-question-key="wellfound_intro_note"]'
        ),
    },
)

_APPLY_TRIGGER_SELECTOR = (
    'button[data-wellfound-apply="true"], '
    'button[data-test="ApplyButton"], '
    'button[data-testid="apply-button"]'
)


def _is_unexpected_external_redirect(url: str) -> bool:
    host = urlparse(url).netloc.lower().split(":")[0]
    if not host:
        return False
    return not (
        host == "wellfound.com"
        or host.endswith(".wellfound.com")
        or host == "angel.co"
        or host.endswith(".angel.co")
        or host == "mock-ats.example.com"
    )


async def run_wellfound_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute deterministic Wellfound application flow with static-only intro note."""
    html_text = await page.content()
    current_url = str(getattr(page, "url", "") or "")
    if detect_bot_block(html_text, http_status=http_status):
        return PlaybookResult(status="BOT_BLOCKED")
    if detect_captcha(html_text) or detect_login_wall(current_url, html_text):
        return PlaybookResult(status="CAPTCHA_PAUSED")
    if _is_unexpected_external_redirect(current_url):
        return PlaybookResult(status="FAILED")

    # Click Apply trigger if the modal/form is not yet rendered.
    form_el = await page.query_selector(WELLFOUND_CONFIG.form_selector)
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
            if _is_unexpected_external_redirect(url_after):
                return PlaybookResult(status="FAILED")

    return await execute_ats_playbook(
        page,
        WELLFOUND_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
