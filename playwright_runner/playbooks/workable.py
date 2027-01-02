"""Deterministic Workable ATS playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    execute_ats_playbook,
)

WORKABLE_CONFIG = AtsPlaybookConfig(
    platform="workable",
    form_selector='form[data-ui="application-form"], form.application-form, form',
    resume_input_selector='input[type="file"][name*="resume"], input[type="file"]',
    submit_button_selector='button[type="submit"], button[data-ui="submit-application"]',
    confirmation_selector='[data-ui="application-confirmation"], [data-confirmation-id]',
    field_selectors={
        "first_name": 'input[name="firstname"], input[name="first_name"]',
        "last_name": 'input[name="lastname"], input[name="last_name"]',
        "full_name": 'input[name="name"]',
        "email": 'input[name="email"], input[type="email"]',
        "phone": 'input[name="phone"], input[type="tel"]',
        "location": 'input[name="address"], input[name="location"]',
        "linkedin_url": 'input[name*="linkedin"]',
        "github_url": 'input[name*="github"]',
    },
)


async def run_workable_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute the deterministic Workable application playbook."""
    return await execute_ats_playbook(
        page,
        WORKABLE_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
