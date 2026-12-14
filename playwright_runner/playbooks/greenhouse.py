"""Deterministic Greenhouse ATS playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    execute_ats_playbook,
)

GREENHOUSE_CONFIG = AtsPlaybookConfig(
    platform="greenhouse",
    form_selector="form#application_form, form#application-form",
    resume_input_selector='input[type="file"][name*="resume"], input#resume',
    submit_button_selector='input#submit_app, button[type="submit"]',
    confirmation_selector="#application_confirmation, [data-confirmation-id]",
    field_selectors={
        "first_name": "input#first_name",
        "last_name": "input#last_name",
        "full_name": "input#full_name",
        "email": "input#email",
        "phone": "input#phone",
        "location": "input#job_application_location",
        "linkedin_url": 'input[name*="linkedin"]',
        "github_url": 'input[name*="github"]',
    },
)


async def run_greenhouse_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute the deterministic Greenhouse application playbook."""
    return await execute_ats_playbook(
        page,
        GREENHOUSE_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
