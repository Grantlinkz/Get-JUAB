# Implementation Plan: Review Fixes for `ae468b72` (Parts 1 & 2)

## Goals
Address all 29 Major and Minor code review findings from `ae468b72` against current code, keeping changes minimal, preserving invariants, and validating all quality gates.

## Phases & Files
1. **Execution & Playwright Runner**:
   - `src/execution/ats_rpc_client.py`: remove duplicate `AppliedLedgerRow` insert; reject concurrent/unreconciled `SUBMITTING` under row lock; require positive ATS acceptance evidence; set lease timestamp after row lock & verify attempt ownership on reconciliation; enforce sensitive-field approval before `auto_submit=True` dispatch.
   - `src/execution/screening_guard.py`: discard blank approvals; replace substring matching with canonical/alias matching (fixing `company_size`, `desired_salary`, `notice_period_days`).
   - `playwright_runner/ssrf.py`: bounded async DNS resolution off the event loop; connection-time redirect destination validation.
   - `playwright_runner/server.py`: independent cleanup helper; `_default_browser_context` resource cleanup on failure/cancellation; explicit HTTP status precedence over body markers; single-pass HTML-aware tokenizer replacing `_SCRIPT_STYLE_RE`; enforce sensitive-field approval at `/rpc/submit` boundary.
   - `playwright_runner/playbooks/base.py`: escape custom question keys in CSS selectors (or direct attribute matching).
   - `prompt/milestone-0-bootstrap.md`: document `./artifacts` host directory provisioning for `pwuser`.
2. **Email Outbox, IMAP & Webhooks**:
   - `src/execution/imap_listener.py`: close transport in `finally` on logout error; check top-level `In-Reply-To`/`References` headers for `known_outbox_ids`.
   - `src/execution/resend_outbox.py`: reject provider IDs > 255 chars; hash effective outbound `from` value; gate transient error writes on attempt ownership & return actual/superseded outcome; do not bind null-hash legacy rows to unverified retry bodies.
   - `src/interfaces/webhooks.py`: preserve `BOUNCED` status on `email.sent`/`email.delivered`.
3. **Ingestion & Synthesis**:
   - `src/ingestion/polite_crawlers.py`: `urljoin` for `data-url`; record `FAILED` render status as error health; manual redirect following with `robots.txt` & pacing per hop.
   - `src/ingestion/freshness.py`: keep unrendered SPA shell retryable when `render_client` is absent; validate `rendered.http_status` before returning `LIVE_VERIFIED`.
   - `src/ingestion/tier_b_search.py`: atomic budget reservation before paid Serper POST.
   - `src/ingestion/health.py`: leave `consecutive_empty_runs` unchanged on `throttled`.
   - `src/ingestion/email_ingestion.py`: catch `LookupError` on unknown MIME charset and fall back to UTF-8.
   - `src/synthesis/renderer.py`: worker-owned `threading.Lock` so cancellation cannot allow concurrent WeasyPrint renders.
4. **Intelligence, Benchmarks & Docs**:
   - `src/intelligence/numeric_validator.py`: normalize metric synonyms / defer ambiguous metric names to NLI.
   - `src/intelligence/tailor.py` & `src/core/db.py`: persist rejected claim separately on `TailoringAuditRow`.
   - `src/intelligence/geo_gate.py`: preserve `llm_res.cost_usd` on parse failure; fix `IsotonicCalibrator.predict` upper-bound lookup.
   - `benchmarks/eval_ats_parsers.py` & `.ai/progress-tracker.md`: accurate Affinda document count; record fallback separately and keep WeasyPrint gate pending.
   - `.ai/doc-api.md` & `api/openapi/openapi.yaml`: sync schema contracts (`EmailOutboxRecord`, `SpendLedgerEntry`, etc.).
5. **Tests & Verification**:
   - Update `tests/unit/test_playwright_ssrf_and_guard.py`, `tests/integration/test_playwright_playbooks_and_ssrf.py`, and add targeted unit tests for all fixes.
   - Run `ruff format --check .`, `ruff check .`, `mypy --strict src playwright_runner benchmarks`, `bandit -r src playwright_runner benchmarks -ll`, and `pytest`.
