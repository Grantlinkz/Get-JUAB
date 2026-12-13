# Operational Runbooks — Get JUAB (`get-juab` v1.1)

Authoritative operational runbooks are maintained in [`.ai/progress-tracker.md`](../.ai/progress-tracker.md#3-operational-runbooks):

1. **Runbook 1 — Triaging `SUBMIT_UNKNOWN`**: Inspect via `GET /v1/leads?state=SUBMIT_UNKNOWN`, verify IMAP confirmation emails and screenshots, and reconcile via `POST /v1/leads/{job_id}/reconcile`.
2. **Runbook 2 — Manual `CAPTCHA_PAUSED` Completion**: Open the Tailscale-only handoff link, complete the CAPTCHA manually, and record confirmation.
3. **Runbook 3 — WAL/PITR Restore & Post-Restore Reconciliation**: Sync encrypted (`AES-256` / `age`) WAL/PITR archives off-host, restore PostgreSQL 16 from continuous WAL archives to the latest consistent point-in-time, and reconcile `email_outbox` against Resend logs and IMAP `Message-ID` records before resuming workers.
4. **Runbook 4 — Monthly GlockApps Seed Tests & FX-Dated Compensation Updates**: Verify `apply.yourdomain.com` inbox placement (`SPF`/`DKIM`/`DMARC`) monthly and update FX-dated USD/NGN bands in `seed/candidate_facts.json`.
