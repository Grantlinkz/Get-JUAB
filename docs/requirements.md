# Requirements — Get JUAB (`get-juab` v1.1)

For full authoritative specifications, see [`.ai/project-overview.md`](../.ai/project-overview.md) and [`.ai/ai-workflow-rules.md`](../.ai/ai-workflow-rules.md).

## v1.1 Scope Summary
- **Target User**: Single-tenant software engineer based in Nigeria (`UTC+1`).
- **Release Gates**:
  - `0` silent drops or unflagged duplicate sends across DB, Resend, and Playwright chaos tests.
  - `>= 95%` auto-path geo precision (`calibrated_score >= 0.85`, `>= 3h` UTC+1 overlap).
  - `0` unsupported/exaggerated claims passing the Dual Gatekeeper on `n = 200` adversarial JDs.
  - `>= 95%` field-level post-trim ATS parse accuracy on `pdfminer.six` and `PyMuPDF`.
  - `<= 12` human interrupts/day (`AUTO_SUBMIT=False` default) and `<= $50/month` total spend.

## ATS ToS Risk Acceptance
Single-tenant deterministic Greenhouse, Lever, and Ashby Playwright playbooks operate strictly with `AUTO_SUBMIT=False` by default, polite pacing, bot-block detection, and zero automated CAPTCHA bypassing (`CAPTCHA_PAUSED` hands off to human completion).
