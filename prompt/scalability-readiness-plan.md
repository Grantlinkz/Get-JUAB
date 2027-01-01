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

## Phase 1 — Config & Startup Validation (`src/core/config.py`)

**Addresses:** `le=50.0` ceiling blocker, missing `JUAB_HANDOFF_BASE_URL` guard.

1. **Decouple single-tenant `$50/mo` cap from multi-tenant SaaS ceiling**
   - Keep `BUDGET_MONTHLY_CAP_USD` validated `<= 50.0` when `AUTH_MODE == "single_tenant"` (preserving v1.1 single-tenant cost invariant).
   - Remove the unconditional `le=50.0` field cap on `BUDGET_MONTHLY_CAP_USD` and `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` (replace with a `@model_validator` enforcing `<= 50.0` only when `AUTH_MODE == "single_tenant"`, and using `PLATFORM_MONTHLY_BUDGET_CAP_USD` when `AUTH_MODE == "clerk"`).
2. **Require explicit `JUAB_HANDOFF_BASE_URL` in `serverless` mode**
   - In `validate_startup_config(settings)`, fail fast if `settings.PLAYWRIGHT_RPC_MODE == "serverless"` and `not settings.JUAB_HANDOFF_BASE_URL.strip()`.
   - Ensures `CAPTCHA_PAUSED` / `READY_TO_SUBMIT` responses never silently return `handoff_url=None`.
3. **Verify `PLAYWRIGHT_RPC_MODE` / `PLAYWRIGHT_MAX_CONCURRENCY` defaults**
   - Keep `PLAYWRIGHT_RPC_MODE = "local"` and `PLAYWRIGHT_MAX_CONCURRENCY = 1` as safe dev/CI defaults, and document the explicit prod env overrides (`serverless`, `5`).

**Tests:** Unit tests covering single-tenant `> 50.0` rejection, multi-tenant `> 50.0` acceptance, and `validate_startup_config()` failure when `PLAYWRIGHT_RPC_MODE="serverless"` without `JUAB_HANDOFF_BASE_URL`.

---

## Phase 2 — Atomic Serverless Budget Reservation & `SUBMIT_UNKNOWN` Accounting (`src/core/budget.py`, `src/execution/ats_rpc_client.py`)

**Addresses:** Concurrent spend race past `$5.00/mo`, unbilled timed-out/cancelled runs.

1. **Add atomic `reserve_playwright_serverless()` in `src/core/budget.py`**
   - Follow the existing `reserve_cloud_call()` pattern: open an independent ledger session, acquire `pg_advisory_xact_lock(748201)`, check:
     - `playwright_serverless` monthly spend + `estimated_cost_usd` against `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` (emitting the 80% warning log).
     - Platform/tenant monthly cap (`BUDGET_MONTHLY_CAP_USD` in `single_tenant`, `PLATFORM_MONTHLY_BUDGET_CAP_USD` in `clerk`).
   - Insert a `SpendLedgerRow` with `service="playwright_serverless"`, `status="reserved"`, `cost_usd=estimated_cost_usd`, and return `spend_id`.
2. **Wire reservation + settlement into `AtsRpcClient.submit_application()`**
   - Replace the non-atomic `check_playwright_serverless_allowed()` call (`ats_rpc_client.py:570`) with `reserve_playwright_serverless()` **before** dispatching `/rpc/submit`.
   - On HTTP response: settle `spend_id` with `actual_cost_usd = rpc_elapsed_s * PLAYWRIGHT_SERVERLESS_COST_PER_SECOND_USD` and `status="settled"`.
   - On timeout, `httpx.HTTPError`, `ValueError`, or `asyncio.CancelledError` routed to `SUBMIT_UNKNOWN`: settle `spend_id` with `status="needs_reconciliation"` and `actual_cost_usd=elapsed_estimate` (so outage/timeout loops still count toward the cap and never silently burn budget).
   - Keep `local` mode free of serverless reservations.

**Tests:**
- Concurrent 5-task reservation test proving advisory lock prevents exceeding `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD`.
- Timeout / `CancelledError` test verifying `SUBMIT_UNKNOWN` **and** `spend_ledger.status == "needs_reconciliation"`.

---

## Phase 3 — Enforce Daily Caps, Burst Cap & Global Concurrency (`src/core/rate_limit.py`, `src/execution/ats_rpc_client.py`, `src/worker.py`)

**Addresses:** Defined-but-unwired daily caps, burst cap (`3 submits / 10 min`), and `PLAYWRIGHT_MAX_CONCURRENCY`.

1. **Drive burst limiter from config (`src/core/rate_limit.py`)**
   - Instantiate or construct the Playwright submit burst limiter using `settings.PLAYWRIGHT_BURST_MAX_SUBMITS` (`3`) and `settings.PLAYWRIGHT_BURST_WINDOW_SECONDS` (`600`) instead of hardcoded literals.
   - Add a Postgres-backed burst check helper (counting `JobRow` transitions/attempts for `user_id` within `PLAYWRIGHT_BURST_WINDOW_SECONDS`) so limits survive restarts and multi-replica scaling cleanly; keep `SlidingWindowRateLimiter` only for fast local dev or unit tests.
2. **Enforce per-tenant daily caps before `/rpc/submit`**
   - In `AtsRpcClient.submit_application()` (or a dedicated pre-dispatch gate called by `src/worker.py:717,745`), resolve the tenant's billing plan & PPP tier, compute the limit via `compute_daily_playwright_limit()` (single source of truth — consolidate or deprecate duplicate `playwright_daily_cap_for_plan()`), and count today's (`UTC`) `playwright_ats` submissions for `user_id`.
   - If `free` (`0/day`) or at/above daily or burst cap: defer cleanly to `RETRY` (or fail gracefully for `free`) with structured PII-free log `playwright_rate_limited`.
3. **Enforce `PLAYWRIGHT_MAX_CONCURRENCY` in `src/worker.py`**
   - Bound concurrent `submit_application()` dispatches with `asyncio.Semaphore(settings.PLAYWRIGHT_MAX_CONCURRENCY)` (matching Fly's `max_machines_running = 5` in `serverless` mode and `1` in `local` mode).
   - For Stage 2+ multi-worker scaling, note the upgrade to a Postgres count of `state = 'SUBMITTING' AND channel = 'playwright_ats'` (or Redis semaphore).

**Tests:**
- Free tier (`0/day`), Flexible T3 (`8/day`), Flexible T1–2 (`15/day`), Managed (`20/day`) enforcement tests.
- Burst cap (`4th submit within 10 min`) deferred test.
- Concurrency test verifying at most `PLAYWRIGHT_MAX_CONCURRENCY` calls are in flight simultaneously.

---

## Phase 4 — Log Hygiene in `playwright_runner/server.py`

**Addresses:** Bare `_JsonFormatter` and raw `reason=str(exc)` path leak.

1. **Add lightweight redaction helper to `playwright_runner/server.py`**
   - Keep `playwright_runner` standalone (no imports from `src/`), adding a small key/value redactor inside `_JsonFormatter` that masks sensitive keys (`secret`, `token`, `signature`, `authorization`, `cookie`, `email`, `phone`) and strips absolute filesystem paths.
2. **Replace `reason=str(exc)` on `submit_artifact_rejected`**
   - Map `ValueError` rejections (`base64`, `empty`, `size`, `sha256`, `path_traversal`) to fixed enum-like reason codes instead of logging raw exception text.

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
2. **Review `docker-compose.yml` memory limits**
   - Document or apply optional Stage 1 serverless VPS override (e.g., increasing `juab-db` from `768m` to `1536m` and `juab-worker` from `768m` to `1024m` when `local-playwright` is disabled).
3. **Sync `.ai/doc-api.md` and `api/openapi/openapi.yaml`**
   - Document any new/changed config keys, reservation `status="needs_reconciliation"` behavior for `playwright_serverless`, and rate-limit deferral semantics.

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
