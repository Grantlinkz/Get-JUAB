"""Secret-free generic form schema extractor & handoff-only fill playbook (ADR-010)."""

from __future__ import annotations

from typing import Any

from playwright_runner.playbooks.base import (
    PlaybookResult,
    detect_bot_block,
    detect_captcha,
    detect_missing_required_question,
    fill_custom_screening_answers,
)

_GENERIC_FIELD_SELECTORS: dict[str, str] = {
    "full_name": 'input[name*="name"]:not([name*="first"]):not([name*="last"]), input[id*="full_name"]',
    "first_name": 'input[name*="first"], input[id*="first_name"]',
    "last_name": 'input[name*="last"], input[id*="last_name"]',
    "email": 'input[type="email"], input[name*="email"], input[id*="email"]',
    "phone": 'input[type="tel"], input[name*="phone"], input[id*="phone"]',
    "location": 'input[name*="location"], input[name*="city"], input[id*="location"]',
    "linkedin_url": 'input[name*="linkedin"], input[id*="linkedin"]',
    "github_url": 'input[name*="github"], input[id*="github"]',
}


async def extract_generic_form_schema(
    page: Any,
    *,
    http_status: int | None = None,
) -> dict[str, Any]:
    """Extract visible form fields from the target page (clicking Apply CTA once if needed)."""
    html_text = await page.content()
    if detect_bot_block(html_text, http_status=http_status):
        return {"status": "BOT_BLOCKED", "fields": []}
    if detect_captcha(html_text):
        return {"status": "CAPTCHA_PAUSED", "fields": []}

    form_el = await page.query_selector("form")
    if form_el is None:
        cta = await page.query_selector(
            'a:has-text("Apply Now"), button:has-text("Apply Now"), '
            'a:has-text("Apply"), button:has-text("Apply")'
        )
        if cta is not None:
            await cta.click()
            html_text = await page.content()
            if detect_bot_block(html_text):
                return {"status": "BOT_BLOCKED", "fields": []}
            if detect_captcha(html_text):
                return {"status": "CAPTCHA_PAUSED", "fields": []}
            form_el = await page.query_selector("form")

    if form_el is None:
        return {"status": "FAILED", "fields": []}

    fields: list[dict[str, Any]] = await page.evaluate(
        """() => {
            const form = document.querySelector('form');
            if (!form) return [];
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
            const out = [];
            const els = form.querySelectorAll('input, select, textarea');
            for (let idx = 0; idx < els.length; idx++) {
                const el = els[idx];
                const t = (el.type || el.tagName).toLowerCase();
                if (t === 'hidden' || t === 'submit' || t === 'button' || t === 'reset') continue;
                const name = el.getAttribute('name') || '';
                const id = el.id || '';
                const qkey = el.getAttribute('data-question-key') || '';
                const lbl = (el.labels && el.labels[0] ? el.labels[0].innerText : '')
                    || el.getAttribute('aria-label')
                    || el.getAttribute('placeholder')
                    || '';
                const req = Boolean(
                    el.required
                    || el.getAttribute('aria-required') === 'true'
                    || el.dataset.required === 'true'
                );
                const opts = el.tagName.toLowerCase() === 'select'
                    ? Array.from(el.options).map(o => (o.text || o.value || '').trim()).filter(Boolean)
                    : [];
                const fieldKey = qkey || name || id || `__juab_field_${idx}:${fieldSig(el)}`;
                out.push({
                    field_key: fieldKey,
                    label: String(lbl).replace(/\\s+/g, ' ').trim(),
                    name: name,
                    id: id,
                    type: t,
                    required: req,
                    options: opts,
                    is_file_upload: t === 'file',
                });
            }
            return out;
        }"""
    )
    return {"status": "OK", "fields": fields}


async def run_generic_form_playbook(
    page: Any,
    *,
    pdf_path: str,
    screening_answers: dict[str, str],
    auto_submit: bool = False,
    screenshot_path: str | None = None,
    http_status: int | None = None,
) -> PlaybookResult:
    """Fill generic career-page form and always stop at `READY_TO_SUBMIT` (handoff-only)."""
    _ = auto_submit  # ADR-010: generic_form hard-enforces handoff-only (never auto-submits).
    html_text = await page.content()
    if detect_bot_block(html_text, http_status=http_status):
        return PlaybookResult(status="BOT_BLOCKED")
    if detect_captcha(html_text):
        return PlaybookResult(status="CAPTCHA_PAUSED")

    form_el = await page.query_selector("form")
    if form_el is None:
        return PlaybookResult(status="FAILED")

    resume_input = await page.query_selector('input[type="file"]')
    if resume_input is not None:
        await resume_input.set_input_files(pdf_path)

    normalized = {k.strip().lower(): v for k, v in screening_answers.items()}
    for key, selector in _GENERIC_FIELD_SELECTORS.items():
        answer = normalized.get(key.lower())
        if answer is None:
            continue
        el = await page.query_selector(selector)
        if el is not None:
            await el.fill(str(answer))

    await fill_custom_screening_answers(
        page,
        "form",
        screening_answers,
        skip_keys=frozenset(k.lower() for k in _GENERIC_FIELD_SELECTORS),
    )

    missing_question = await detect_missing_required_question(page, "form")
    if missing_question:
        return PlaybookResult(status="PAUSED_QUESTION", missing_question=str(missing_question))

    saved_screenshot: str | None = None
    if screenshot_path:
        await page.screenshot(path=screenshot_path)
        saved_screenshot = screenshot_path

    return PlaybookResult(
        status="READY_TO_SUBMIT",
        confirmation_screenshot_path=saved_screenshot,
    )
