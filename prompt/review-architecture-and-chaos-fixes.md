# Implementation Plan: Architecture Review & Chaos Test Fixes

## Goals
1. Fix `tests/chaos/test_sigkill_recovery.py::test_sigkill_mid_db_transaction_rolls_back_cleanly` where `structlog` stdout output precedes `"CLAIMED_HOLDING_TX"`.
2. Fix Finding 1 (major): Default screening-answer persistence to job-only PostgreSQL storage (`persist_to_facts=False`), always record `job.screening_answers_override` inside the DB transaction, and only update `candidate_facts.json` after the DB transaction commits.
3. Fix Finding 2 (major): Require and use committed operator authorization (`job.approved_at`, `job.channel`, `job.canonical_url`, `job.pdf_path`, `job.approve_sensitive_fields`, `job.recipient_email`) at both `AtsRpcClient.submit_application` and `ResendOutbox.dispatch` execution boundaries, and remove direct `AWAITING_APPROVAL` / `NO_CHANNEL` / `PAUSED_QUESTION` -> `SUBMITTING` / `SENDING` transitions from `VALID_TRANSITIONS`.
4. Fix Finding 3 (minor): Persist `job.missing_question` on `PAUSED_QUESTION`, expose `missing_question` in `JobSpec` / UI, prefill/lock `question_key` in the UI, and enforce `question_key == job.missing_question` in `POST /v1/leads/{job_id}/screening-answer` when `job.missing_question` is set.
5. Fix Finding 4 (major): Prevent overlapping `ResendOutbox.dispatch` attempts from hijacking a live `SENDING` lease, and give already-recorded `SENT`/`CONFIRMED` outbox status precedence over late failures so `SENT` is never overwritten with `FAILED`/`NO_CHANNEL` and `applied_ledger` is properly written.

## Files to Modify
- `tests/chaos/test_sigkill_recovery.py`
- `src/core/db.py` & `migrations/versions/0007_job_approved_at.py`
- `src/core/schemas/domain.py`
- `src/queue/state_machine.py`
- `src/interfaces/leads.py`
- `src/execution/ats_rpc_client.py`
- `src/execution/resend_outbox.py`
- `web/src/lib/types.ts` & `web/src/app/leads/[job_id]/page.tsx`
- `api/openapi/openapi.yaml` & `.ai/doc-api.md`
- `tests/unit/test_leads_and_observability_api.py`, `tests/unit/test_playwright_ssrf_and_guard.py`, `tests/unit/test_employer_and_state_machine.py`, `tests/integration/test_postgres_queue_and_outbox.py`

## Verification
- `ruff format --check .`
- `ruff check .`
- `mypy --strict src playwright_runner benchmarks`
- `bandit -r src playwright_runner benchmarks -ll`
- `pytest` (unit, integration, chaos where DB is available)
