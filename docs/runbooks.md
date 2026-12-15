# Operational Runbooks — Get JUAB (`get-juab` v1.1)

Authoritative operational runbooks are maintained in [`.ai/progress-tracker.md`](../.ai/progress-tracker.md#3-operational-runbooks):

1. **Runbook 1 — Triaging `SUBMIT_UNKNOWN`**: Inspect via `GET /v1/leads?state=SUBMIT_UNKNOWN`, verify IMAP confirmation emails and screenshots, and reconcile via `POST /v1/leads/{job_id}/reconcile`.
2. **Runbook 2 — Manual `CAPTCHA_PAUSED` Completion**: Open the Tailscale-only handoff link, complete the CAPTCHA manually, and record confirmation.
3. **Runbook 3 — WAL/PITR Restore & Post-Restore Reconciliation**: Run `scripts/backup_wal.sh` to create and encrypt (`age` / `AES-256`) PostgreSQL 16 base backups together with continuous `./wal_archive` segments. On restore, run `scripts/restore_pitr.sh <backup_dir>` to restore the base backup first, replay archived WAL (`recovery.signal` + `recovery_target_timeline = 'latest'`), and reconcile both `email_outbox` (Resend logs + IMAP `Message-ID`) and all external ATS submissions from the lost interval before resuming `juab-core` workers.
4. **Runbook 4 — Monthly GlockApps Seed Tests & FX-Dated Compensation Updates**: Verify `apply.yourdomain.com` inbox placement (`SPF`/`DKIM`/`DMARC`) monthly and update FX-dated USD/NGN bands in `seed/candidate_facts.json`.
