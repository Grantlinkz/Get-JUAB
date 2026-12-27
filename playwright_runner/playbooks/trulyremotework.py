"""Deterministic TrulyRemoteWork (`trulyremotework.com`) playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    detect_bot_block,
    detect_captcha,
    detect_external_apply_href,
    detect_login_wall,
    execute_ats_playbook,
    is_offsite_host,
)

_ALLOWED_DOMAINS: tuple[str, ...] = ("trulyremotework.com",)

TRULYREMOTEWORK_CONFIG = AtsPlaybookConfig(
    platform="trulyremotework",
    form_selector=(
        'form[data-trulyremotework-form="true"], '
        "form#trulyremotework-apply, "
        "form.application-form, "
        "form"
    ),
    resume_input_selector='input[type="file"][name="resume"], input[type="file"]',
    submit_button_selector=(
        'button[data-trulyremotework-submit="true"], button[type="submit"], input[type="submit"]'
    ),
    confirmation_selector=(
        '[data-trulyremotework-confirmation="true"], '
        ".application-confirmation, "
        "#application-confirmation"
    ),
    field_selectors={
        "full_name": 'input[name="name"], input[name="full_name"], input[id="full_name"]',
        "email": 'input[name="email"], input[type="email"], input[id="email"]',
        "phone": 'input[name="phone"], input[type="tel"]',
        "location": 'input[name="location"]',
        "linkedin": 'input[name="linkedin"], input[name="linkedin_url"]',
        "github": 'input[name="github"], input[name="github_url"]',
    },
)

_APPLY_TRIGGER_SELECTOR = 'button[data-trulyremotework-apply="true"], button.apply-button, button[data-testid="apply-btn"]'
_EXTERNAL_APPLY_SELECTOR = (
    'a[data-trulyremotework-external-apply="true"], '
    'a[data-external-apply="true"], '
    'a[href^="mailto:"], '
    "a.external-apply-link"
)


async def run_trulyremotework_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute TrulyRemoteWork native form flow or route off-site targets to `NO_CHANNEL`."""
    html_text = await page.content()
    current_url = str(getattr(page, "url", "") or "")
    if detect_bot_block(html_text, http_status=http_status):
        return PlaybookResult(status="BOT_BLOCKED")
    if detect_captcha(html_text) or detect_login_wall(current_url, html_text):
        return PlaybookResult(status="CAPTCHA_PAUSED")
    if is_offsite_host(current_url, allowed_domains=_ALLOWED_DOMAINS):
        return PlaybookResult(status="NO_CHANNEL", redirect_url=current_url)

    form_el = await page.query_selector(TRULYREMOTEWORK_CONFIG.form_selector)
    if form_el is None:
        ext_href = await detect_external_apply_href(
            page,
            external_link_selector=_EXTERNAL_APPLY_SELECTOR,
            allowed_domains=_ALLOWED_DOMAINS,
        )
        if ext_href is not None:
            return PlaybookResult(status="NO_CHANNEL", redirect_url=ext_href)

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
                return PlaybookResult(status="NO_CHANNEL", redirect_url=url_after)
            ext_after = await detect_external_apply_href(
                page,
                external_link_selector=_EXTERNAL_APPLY_SELECTOR,
                allowed_domains=_ALLOWED_DOMAINS,
            )
            if ext_after is not None:
                return PlaybookResult(status="NO_CHANNEL", redirect_url=ext_after)

    return await execute_ats_playbook(
        page,
        TRULYREMOTEWORK_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
