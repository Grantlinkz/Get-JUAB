# Implementation Plan — `scalability.md` Readiness (Stage 1 Hardening & Spec Alignment)

- **Status**: Draft — Ready for Review
- **Target Spec**: [`scalability.md`](../scalability.md)
- **Companion Spec**: [`prompt/serverless-playwright-option-b.md`](serverless-playwright-option-b.md)
- **Goal**: Close every blocker, durability/security gap, and stale assumption identified during the pressure test of `scalability.md` so the Stage 1 post-Option B baseline is truthful, atomic, cap-enforced, and safe to scale into Stage 2.

---

## Non-Negotiable Invariants Preserved

- **Zero-secret Playwright (`ADR-004`)**: Never pass DB DSNs, LLM keys, Clerk JWTs, Resend keys, or `BYOK_MASTER_KEY` into `juab-playwright`.
- **Crash-safe external side effects (`ADR-005`)**: Persist `SUBMITTING` + `lease_expires_at` before calling `/rpc/submit`; route timeouts, `5xx`, network drops, and cancellations to `SUBMIT_UNKNOWN`. Never auto-retry `/rpc/submit`.
- **SSRF & no CAPTCHA bypass**: Keep `.flycast`, `.internal`, `.local`, `.localhost`, RFC1918, `100.64.0.0/10`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10` blocked; route bot challenges strictly to `CAPTCHA_PAUSED`.
- **Secured logging**: Structured JSON logs with `trace_id` / `job_id`, strictly redacting secrets, DSNs, candidate PII, and local filesystem paths.
- **Doc API & OpenAPI sync**: Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` alongside every contract, schema, or config change.

---

## Phase 1 — Config & Startup Validation (`src/core/config.py`, `src/core/budget.py`, `playwright_runner/server.py`)

**Addresses:** `le=50.0` ceiling blocker, `PLATFORM_MONTHLY_BUDGET_CAP_USD` wiring gap, missing `JUAB_HANDOFF_BASE_URL` guard in both `juab-core` and `juab-playwright`.

1. **Decouple single-tenant `$50/mo` cap from multi-tenant SaaS ceiling**
   - Keep `BUDGET_MONTHLY_CAP_USD` validated `<= 50.0` when `AUTH_MODE == "single_tenant"` (preserving v1.1 single-tenant cost invariant).
   - Remove the unconditional `le=50.0` field cap on `BUDGET_MONTHLY_CAP_USD` and `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` (replace with a `@model_validator` enforcing `<= 50.0` only when `AUTH_MODE == "single_tenant"`). Note that `AUTH_MODE` defaults to `"clerk"` (`src/core/config.py:143`), so tests asserting rejection must explicitly set `AUTH_MODE="single_tenant"`.
   - Add an `effective_monthly_cap_usd` helper on `BudgetGovernor` returning `BUDGET_MONTHLY_CAP_USD` in `single_tenant` and `PLATFORM_MONTHLY_BUDGET_CAP_USD` in `clerk`, and use it consistently in `get_status()`, `_assert_caps()`, and `reserve_playwright_serverless()` (currently all three hardcode `BUDGET_MONTHLY_CAP_USD`).
2. **Require explicit `JUAB_HANDOFF_BASE_URL` in `serverless` mode (both services)**
   - In `validate_startup_config(settings)` (`src/core/config.py`), fail fast if `settings.PLAYWRIGHT_RPC_MODE == "serverless"` and `not settings.JUAB_HANDOFF_BASE_URL.strip()`.
   - Also fail fast in `playwright_runner/server.py` lifespan if `PLAYWRIGHT_RPC_MODE == "serverless"` and `JUAB_HANDOFF_BASE_URL` is unset (since Fly.io sets secrets separately from `juab-core`, as noted in `playwright_runner/fly.toml:17`).
   - Ensures `CAPTCHA_PAUSED` / `READY_TO_SUBMIT` responses never silently return `handoff_url=None`.
3. **Verify `PLAYWRIGHT_RPC_MODE` / `PLAYWRIGHT_MAX_CONCURRENCY` defaults**
   - Keep `PLAYWRIGHT_RPC_MODE = "local"` and `PLAYWRIGHT_MAX_CONCURRENCY = 1` as safe dev/CI defaults, and document the explicit prod env overrides (`serverless`, `5`).

**Tests:** Unit tests covering single-tenant `> 50.0` rejection, multi-tenant (`AUTH_MODE="clerk"`) `> 50.0` acceptance, `effective_monthly_cap_usd` parity across `BudgetGovernor`, and fail-fast startup when `PLAYWRIGHT_RPC_MODE="serverless"` without `JUAB_HANDOFF_BASE_URL` in both `validate_startup_config()` and `playwright_runner/server.py`.

---

## Phase 2 — Atomic Serverless Budget Reservation & `SUBMIT_UNKNOWN` Accounting (`src/core/budget.py`, `src/execution/ats_rpc_client.py`)

**Addresses:** Concurrent spend race past `$5.00/mo`, unbilled timed-out/cancelled runs, missing `user_id` attribution, dropped `actual_cost_usd` on `needs_reconciliation`, and orphaned reservations on rollback.

1. **Add atomic `reserve_playwright_serverless()` and tenant attribution in `src/core/budget.py`**
   - Add `user_id: UUID | None = None` to `reserve_cloud_call()` and `reserve_playwright_serverless()` so `SpendLedgerRow.user_id` (`src/core/db.py:805-810`) is attributed to `job.user_id` instead of defaulting to `LEGACY_TENANT_UUID`.
   - In `reserve_playwright_serverless()`, open an independent ledger session, acquire `pg_advisory_xact_lock(748201)`, and check **global** spend (`user_id=None`):
     - `playwright_serverless` monthly spend + `estimated_cost_usd` against `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` (emitting the 80% warning log).
     - Platform monthly cap via `effective_monthly_cap_usd` (`BUDGET_MONTHLY_CAP_USD` in `single_tenant`, `PLATFORM_MONTHLY_BUDGET_CAP_USD` in `clerk`).
     - Enforce `BUDGET_DAILY_HARD_USD` in `single_tenant` mode (explicitly decouple serverless Playwright from the single-tenant `$1.60/day` hard cap in `clerk` mode, since `VARIABLE_DAILY_SERVICES` includes `"playwright_serverless"`).
   - Insert a `SpendLedgerRow` with `service="playwright_serverless"`, `status="reserved"`, `user_id=job.user_id`, `cost_usd=estimated_cost_usd`, and return `spend_id`.
2. **Persist `actual_cost_usd` on `needs_reconciliation` in `settle_reservation()` (`src/core/budget.py:259-265`)**
   - Update `settle_reservation()` so `status in {"settled", "needs_reconciliation"}` writes `max(0.0, float(actual_cost_usd))` when provided (instead of silently ignoring `actual_cost_usd` for `needs_reconciliation`).
3. **Wire reservation + rollback release + settlement into `AtsRpcClient.submit_application()`**
   - Replace the non-atomic `check_playwright_serverless_allowed()` call (`ats_rpc_client.py:570`) with `reserve_playwright_serverless()` **before** dispatching `/rpc/submit`.
   - If the outer `JobRow` transaction fails/rolls back after `reserve_playwright_serverless()` commits (before `SUBMITTING` is persisted), call `settle_reservation(..., status="released")` so the reservation is never orphaned against the `$5.00/mo` cap.
   - On HTTP response: settle `spend_id` with `actual_cost_usd = rpc_elapsed_s * PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD` and `status="settled"`.
   - On timeout, `httpx.HTTPError`, `ValueError`, or `asyncio.CancelledError` routed to `SUBMIT_UNKNOWN`: settle `spend_id` with `status="needs_reconciliation"` and `actual_cost_usd=elapsed_estimate` (so outage/timeout loops still count toward the cap and never silently burn budget).
   - Keep `local` mode free of serverless reservations.

**Tests:**
- Concurrent 5-task reservation test proving advisory lock prevents exceeding `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD`.
- Timeout / `CancelledError` test verifying `SUBMIT_UNKNOWN`, `spend_ledger.status == "needs_reconciliation"`, and persisted `cost_usd == elapsed_estimate`.
- Rollback test verifying `spend_ledger.status == "released"` if `SUBMITTING` fails to commit after reservation.
- Multi-tenant attribution test verifying `spend_ledger.user_id == job.user_id`.

---

## Phase 3 — Enforce Daily Caps, Burst Cap & Global Concurrency (`src/billing/pricing.py`, `src/core/rate_limit.py`, `src/execution/ats_rpc_client.py`, `src/worker.py`)

**Addresses:** Defined-but-unwired daily caps, duplicate cap helpers, burst cap (`3 submits / 10 min`), non-failing deferral semantics, and `PLAYWRIGHT_MAX_CONCURRENCY`.

1. **Consolidate daily cap calculation (`src/billing/pricing.py`, `src/execution/ats_rpc_client.py`)**
   - Update `compute_daily_playwright_limit()` (`src/billing/pricing.py:201-215`) to read `settings.PLAYWRIGHT_DAILY_CAP_FLEX_T3`, `PLAYWRIGHT_DAILY_CAP_FLEX_T12`, and `PLAYWRIGHT_DAILY_CAP_MANAGED` instead of hardcoded `8 / 15 / 20` literals.
   - Deprecate or delegate `playwright_daily_cap_for_plan()` (`src/execution/ats_rpc_client.py:48-61`) to `compute_daily_playwright_limit()` and update `tests/unit/test_serverless_playwright_option_b.py:206-210`.
2. **Drive burst limiter from config and use an authoritative timestamp (`src/core/rate_limit.py`)**
   - Instantiate or construct the Playwright submit burst limiter using `settings.PLAYWRIGHT_BURST_MAX_SUBMITS` (`3`) and `settings.PLAYWRIGHT_BURST_WINDOW_SECONDS` (`600`) instead of hardcoded literals.
   - Add a Postgres-backed burst check helper counting rows in `spend_ledger` (where `service == "playwright_serverless"` / `stage == "playwright_submit"` and `status != "released"`, indexed on `recorded_at`) — or an explicit `audit_log` transition event to `SUBMITTING` — for `user_id` within `PLAYWRIGHT_BURST_WINDOW_SECONDS`. Do **not** rely on `JobRow.updated_at`, which mutates on unrelated updates and `RETRY` deferrals. Keep `SlidingWindowRateLimiter` only for fast local dev or unit tests.
3. **Enforce per-tenant daily caps before `/rpc/submit` with non-failing deferrals**
   - In `AtsRpcClient.submit_application()` (reading `job.user_id` inside the pre-dispatch transaction), resolve the tenant's active `SubscriptionRow.daily_playwright_limit` (already populated by `src/interfaces/billing.py:173`; fall back to `compute_daily_playwright_limit()` when no active subscription row exists), and count today's (`UTC`) `playwright_ats` submissions/attempts for `user_id`.
   - If `free` (`0/day`) or at/above daily or burst cap: transition to `RETRY` **without incrementing `retry_count`**, setting `next_retry_at` to next UTC midnight (daily cap) or window expiry (burst cap) — never call `retry_or_fail_job()` — and emit structured PII-free log `playwright_rate_limited`.
4. **Enforce `PLAYWRIGHT_MAX_CONCURRENCY` via a shared semaphore in `src/worker.py`**
   - Hold a single shared `asyncio.Semaphore(settings.PLAYWRIGHT_MAX_CONCURRENCY)` on the worker runner (matching Fly's `max_machines_running = 5` in `serverless` mode and `1` in `local` mode), and ensure the worker dispatch loop runs up to `PLAYWRIGHT_MAX_CONCURRENCY` `process_job()` tasks concurrently rather than sequentially.
   - For Stage 2+ multi-worker scaling, note the upgrade to a Postgres count of `state = 'SUBMITTING' AND channel = 'playwright_ats'` (or Redis semaphore).

**Tests:**
- Free tier (`0/day`), Flexible T3 (`8/day`), Flexible T1–2 (`15/day`), Managed (`20/day`) enforcement tests verifying `retry_count` is unchanged on deferral and `next_retry_at` is set properly.
- Burst cap (`4th submit within 10 min`) deferred test backed by the authoritative table/column.
- Concurrency test verifying at most `PLAYWRIGHT_MAX_CONCURRENCY` calls are in flight simultaneously through the shared worker semaphore.

---

## Phase 4 — Log Hygiene in `playwright_runner/server.py`

**Addresses:** Bare `_JsonFormatter` and raw `reason=str(exc)` path leak.

1. **Add lightweight redaction helper to `playwright_runner/server.py`**
   - Keep `playwright_runner` standalone (no imports from `src/`), adding a small key/value redactor inside `_JsonFormatter` that masks sensitive/payload keys (`secret`, `token`, `signature`, `authorization`, `cookie`, `email`, `phone`, `pdf_bytes_b64`, `confirmation_screenshot_b64`, `screening_answers`) and strips absolute filesystem paths.
2. **Replace `reason=str(exc)` on `submit_artifact_rejected` and audit SSRF-block log reasons**
   - Map `ValueError` rejections (`base64`, `empty`, `size`, `sha256`, `path_traversal`) to fixed enum-like reason codes instead of logging raw exception text (`server.py:847`).
   - Audit `reason=` emitted on `render_ssrf_blocked`, `render_redirect_ssrf_blocked`, `extract_form_ssrf_blocked`, and `submit_ssrf_blocked` (`server.py:604,646,727,816`) to ensure no candidate URLs, credentials, or filesystem paths leak.

**Tests:** Unit test asserting `submit_artifact_rejected` emits a fixed code with no absolute path and that `_JsonFormatter` redacts sensitive keys.

---

## Phase 5 — Spec, Compose & Contract Sync (`scalability.md`, `docker-compose.yml`, `.ai/doc-api.md`, `api/openapi/openapi.yaml`)

**Addresses:** Stale assumptions, `768m` container limits, and Invariant #1 (Doc API / OpenAPI sync).

1. **Update `scalability.md`**
   - Clarify baseline status: Option B *code support* is built (`fly.toml`, slim Chromium `Dockerfile`, `.flycast`, inline PDF/screenshot RPC, `profiles: ["local-playwright"]`), while runtime defaults stay `local`/`1` until cutover.
   - Explicitly document in Stage 1 that authenticated boards (`wellfound`, `indeed`, `myjobmag`, `jobberman`) remain `local`-only until encrypted session-blob delivery exists.
   - Note that `juab-playwright` is already behind `profiles: ["local-playwright"]`, so VPS tuning means raising `juab-db` / `juab-worker` `mem_limit` from `768m` (and moving artifacts off inline base64 to S3/R2 if worker RAM spikes under concurrency `5`).
   - Clarify in Stage 2 that `canonical_jobs` exists as schema only (`src/core/db.py:374`) and must be wired into ingestion/dedup/embedding pipelines.
   - Keep Fly private-networking (WireGuard / 6pn / Tailscale) preference explicit alongside HMAC auth.
2. **Review `docker-compose.yml` memory limits and Fly.io scaling gate**
   - Document or apply optional Stage 1 serverless VPS override (e.g., increasing `juab-db` from `768m` to `1536m` and `juab-worker` from `768m` to `1024m` when `local-playwright` is disabled, noting that inline base64 PDFs/screenshots at `PLAYWRIGHT_MAX_CONCURRENCY=5` add transient peak RSS alongside WeasyPrint).
   - Mark `fly scale count --max-per-region 5` as a **required cutover step** because `playwright_runner/fly.toml` documents it only in a comment and does not enforce the 5-machine ceiling declaratively.
3. **Sync `.ai/doc-api.md` and `api/openapi/openapi.yaml`**
   - Note that `playwright_serverless`, `needs_reconciliation`, `pdf_bytes_b64`, `pdf_sha256`, and `return_screenshot_inline` are **already** documented in `api/openapi/openapi.yaml` (lines 1598, 1795–1802) and `.ai/doc-api.md` (lines 77, 101).
   - Sync only the deltas introduced by Phases 1–4 (updated config semantics, `needs_reconciliation` elapsed cost persistence, and non-failing rate-limit deferral behavior).

---

## Verification Gates

Before marking implementation complete:

1. `ruff format --check .`
2. `ruff check .`
3. `mypy --strict src benchmarks`
4. `bandit -r src benchmarks -ll`
5. `pytest` (including all new Phase 1–4 unit & concurrency tests)
6. Verify `.ai/doc-api.md` and `api/openapi/openapi.yaml` match all code changes.

---

## Recommended Commit Breakdown

1. `feat: decouple multi-tenant budget caps and require handoff URL in serverless mode` (Phase 1)
2. `feat: reserve playwright_serverless spend atomically and reconcile SUBMIT_UNKNOWN runs` (Phase 2)
3. `feat: enforce per-tenant daily caps, burst limits, and PLAYWRIGHT_MAX_CONCURRENCY` (Phase 3)
4. `fix: redact sensitive fields and error codes in playwright_runner JSON logs` (Phase 4)
5. `docs: align scalability.md, docker-compose comments, doc-api, and openapi` (Phase 5)
