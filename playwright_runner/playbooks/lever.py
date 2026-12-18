"""Deterministic Lever ATS playbook."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    AtsPlaybookConfig,
    PlaybookResult,
    execute_ats_playbook,
)

LEVER_CONFIG = AtsPlaybookConfig(
    platform="lever",
    form_selector="form.application-form, form#application-form",
    resume_input_selector='input[type="file"][name="resume"], input.application-file-input',
    submit_button_selector='button[type="submit"], button.postings-btn',
    confirmation_selector=".application-confirmation, [data-confirmation-id]",
    field_selectors={
        "full_name": 'input[name="name"]',
        "email": 'input[name="email"]',
        "phone": 'input[name="phone"]',
        "location": 'input[name="location"]',
        "linkedin_url": 'input[name="urls[LinkedIn]"]',
        "github_url": 'input[name="urls[GitHub]"]',
    },
)


async def run_lever_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Execute the deterministic Lever application playbook."""
    return await execute_ats_playbook(
        page,
        LEVER_CONFIG,
        pdf_path=pdf_path,
        screening_answers=screening_answers,
        auto_submit=auto_submit,
        screenshot_path=screenshot_path,
        http_status=http_status,
    )
