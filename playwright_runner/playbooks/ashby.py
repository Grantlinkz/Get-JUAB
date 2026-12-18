"""Deterministic Ashby ATS playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    execute_ats_playbook,
)

ASHBY_CONFIG = AtsPlaybookConfig(
    platform="ashby",
    form_selector="form[data-ashby-form], form.ashby-application-form",
    resume_input_selector='input[type="file"][name*="resume"], input[type="file"]',
    submit_button_selector='button[type="submit"]',
    confirmation_selector="[data-ashby-confirmation], [data-confirmation-id]",
    field_selectors={
        "full_name": 'input[name="_systemfield_name"]',
        "email": 'input[name="_systemfield_email"]',
        "phone": 'input[name="_systemfield_phone"]',
        "location": 'input[name="_systemfield_location"]',
        "linkedin_url": 'input[name*="linkedin"]',
        "github_url": 'input[name*="github"]',
    },
)


async def run_ashby_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute the deterministic Ashby application playbook."""
    return await execute_ats_playbook(
        page,
        ASHBY_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
