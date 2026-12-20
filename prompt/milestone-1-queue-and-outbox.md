# Implementation Plan: Milestone 1 — Postgres Queue, Leases, State Machine & Resend Outbox

## Goal
Implement the crash-recoverable PostgreSQL 16 persistence, 21-state machine, 3-layer deduplication, `FOR UPDATE SKIP LOCKED` lease/reaper worker loop, and transactional Resend email outbox + IMAP listener for **Get JUAB (`get-juab` v1.1)**, passing all unit, integration, and `SIGKILL` chaos gates with `0` silent drops and `0` duplicate dispatches.

---

## Scope & Deliverables

### 1. Database Layer, Dependencies & Alembic Migrations (`pyproject.toml`, `src/core/db.py`, `migrations/`)
- **`pyproject.toml` & Schema Sync**:
  - Add `aioimaplib` for non-blocking async IMAP I/O (per `.ai/code-standards.md`, never block the event loop with stdlib `imaplib`).
  - Update `AppliedLedgerEntry.description_embedding` in `src/core/schemas/domain.py` to `list[float] | None = None` (syncing `.ai/doc-api.md` and `api/openapi/openapi.yaml`) so Milestone 1 can write `applied_ledger` rows before embedding generation is wired in Milestone 2/3.
- **`src/core/db.py`**:
  - Async SQLAlchemy 2.0 engine + `async_sessionmaker` (`asyncpg` driver) with bounded pool (`pool_size=5`, `max_overflow=5`) and `command_timeout` / `lock_timeout` suitable for the 4 GB RAM VPS (`768m` `juab-core` + `768m` `juab-db`).
  - Health probe helpers: `check_postgres_health()` (`SELECT 1`) and `check_wal_archiving_health()` (`pg_stat_archiver` + `SHOW archive_mode`, degrading gracefully to `"disabled"` in local test containers where `archive_mode=off`).
- **`alembic.ini` & `migrations/env.py`**:
  - Async Alembic environment reading `Settings.DATABASE_URL` and targeting SQLAlchemy metadata.
- **`migrations/versions/0001_initial_schema.py`**:
  - Enable `pgvector` extension (`CREATE EXTENSION IF NOT EXISTS vector`).
  - **`jobs`** table: `job_id` (UUID PK), `source_tier`, `connector`, `canonical_url`, `ats_req_id`, `content_hash`, `company_name`, `employer_entity`, `role_title`, `normalized_role_title`, `raw_description_sanitized`, `description_embedding` (`vector(1536)`, nullable), `dedup_flag` (`none | borderline_match`, nullable/default `'none'`), `state` (21-state check constraint), `lease_expires_at`, `lease_owner`, `retry_count`, `next_retry_at`, `state_entered_at`, `human_reject_reason`, `trace_id`, `discovered_at`, `updated_at`.
  - **`applied_ledger`** table: `ledger_id` (UUID PK), `job_id` (UUID FK), `ats_req_id`, `employer_entity`, `canonical_url`, `role_title`, `email_company_title_key`, `channel`, `applied_at`, `expires_at` (`NULL` when `ats_req_id` is present, else `applied_at + 90 days`), `description_embedding` (`vector(1536)`, nullable).
  - **`email_outbox`** table: `outbox_id` (UUID PK), `job_id` (UUID FK), `idempotency_key` (UNIQUE), `message_id` (UNIQUE), `recipient_email`, `subject`, `status` (`SENDING | SENT | CONFIRMED | BOUNCED | FAILED`), `resend_email_id`, `last_error`, `created_at`, `sent_at`, `updated_at`.
  - **`bounce_suppression`** table: `suppression_id` (UUID PK), `recipient_email` (UNIQUE), `reason`, `bounce_type`, `source_job_id` (UUID FK nullable), `suppressed_at`.
  - **`spend_ledger`** table: `spend_id` (UUID PK), `job_id` (UUID FK nullable), `service`, `stage`, `model_or_provider`, `cost_usd`, `recorded_at`.
  - Indexes for queue claiming (`state, lease_expires_at, next_retry_at`), 3-layer dedup (`canonical_url`, `ats_req_id`, `content_hash`, `employer_entity, normalized_role_title, discovered_at`), and outbox/suppression lookup.

### 2. 21-State Machine & Transition Guard (`src/queue/state_machine.py`)
- Authoritative transition table covering all 21 `JobState` values (`DISCOVERED` $\rightarrow$ `CONFIRMED` + recovery/terminal states).
- Atomic PostgreSQL state transition helper (`transition_job_state`):
  - Enforces valid transitions, updates `state_entered_at`, clears/updates leases, emits structured `structlog` JSON logs (`trace_id`, `job_id`, `state`, `stage`) with PII redacted, and increments `retry_count` with exponential backoff (`next_retry_at`), transitioning to `FAILED` after `max_retries = 3`.
  - Atomically inserts into `applied_ledger` in the same transaction whenever a job transitions to `SUBMITTED` (with `expires_at = None` if `ats_req_id` is present, else `applied_at + 90 days`).
  - Enforces `7d` TTL expiry helper (`EXPIRED`) for stale `GEO_REVIEW`, `AWAITING_APPROVAL`, and `NO_CHANNEL` leads.

### 3. `employer_entity` Normalizer & 3-Layer Dedup (`src/queue/employer.py`, `src/intelligence/dedup.py`)
- **`extract_employer_entity(company_name, canonical_url)`**:
  - Normalizes ATS slugs (`boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`, `jobs.ashbyhq.com/<slug>`) and direct company domains (stripping subdomains like `careers.`, `jobs.`, legal suffixes `Inc.`, `Ltd.`, `LLC`, `GmbH`).
- **`ThreeLayerDeduplicator` (`src/intelligence/dedup.py`)**:
  1. **14-day discovery dedup**: canonicalized URL, `ats_req_id`, `content_hash`, and composite `(employer_entity + normalized_role_title + pgvector cosine similarity > 0.88)`, flagging borderline `0.80–0.88` matches via `dedup_flag = 'borderline_match'` instead of silently merging.
  2. **90-day `applied_ledger`**: indefinite per `ats_req_id`, `email + company + title` key for email channel ($\rightarrow$ `DUPLICATE_APPLIED`).
  3. **Agency-repost & cooldown**: submitted-embedding similarity check + `14-day` `employer_entity` cooldown (`Settings.EMPLOYER_COOLDOWN_DAYS`) checking both `applied_ledger` and in-flight `jobs` in `SENDING`, `SUBMITTING`, `SUBMIT_UNKNOWN`, or `SUBMITTED` ($\rightarrow$ `DUPLICATE_APPLIED`).

### 4. `FOR UPDATE SKIP LOCKED` Lease Worker, Reaper & `LISTEN/NOTIFY` (`src/queue/worker.py`, `src/queue/reaper.py`)
- **`claim_jobs(...)`**: Short ACID transaction using `SELECT ... FOR UPDATE SKIP LOCKED LIMIT :batch_size` setting `lease_expires_at = NOW() + interval` and `lease_owner`.
- **Advisory `LISTEN/NOTIFY` + Fallback Poll**: Emits/listens on PostgreSQL channel `juab_job_events` with a bounded fallback poll interval (`5–15s`) so dropped listener connections never stall the queue.
- **`reap_expired_leases(...)`**:
  - Atomically claims expired rows (`WHERE lease_expires_at < NOW() FOR UPDATE SKIP LOCKED` / `UPDATE ... RETURNING`) to prevent races with completing workers:
    - `SUBMITTING` $\rightarrow$ `SUBMIT_UNKNOWN` (never auto-retries an interrupted Playwright submit).
    - `SENDING` $\rightarrow$ invokes IMAP `Message-ID` / outbox reconciliation first:
      - If `Message-ID` is confirmed in IMAP Sent/Inbox $\rightarrow$ `email_outbox.status = 'SENT'` (or `'CONFIRMED'`) and `jobs.state = 'SUBMITTED'` (or `'CONFIRMED'`), writing `applied_ledger`.
      - If duplicate `Message-ID` deliveries are detected $\rightarrow$ route to `SUBMIT_UNKNOWN` to surface rather than hide.
      - If absent from IMAP and within Resend idempotency window $\rightarrow$ `RETRY` using the *same* deterministic `Idempotency-Key` (or `SUBMIT_UNKNOWN` if ambiguous/after `max_retries = 3`).
    - All other leased states $\rightarrow$ `RETRY` (with backoff, max 3 attempts $\rightarrow$ `FAILED`).

### 5. Resend Transactional Outbox, Bounce Webhooks, IMAP Listener & Probes (`src/execution/`, `src/interfaces/`, `src/main.py`)
- **`src/execution/resend_outbox.py`**:
  - Checks `bounce_suppression` before dispatch; suppressed recipients route to `NO_CHANNEL`.
  - Writes `email_outbox` (`SENDING`, deterministic `Idempotency-Key` and RFC-5322 `Message-ID`) and transitions `jobs.state` to `SENDING` *before* calling Resend API.
  - On retry after crash, checks IMAP for `Message-ID` first; if already sent/acknowledged, transitions cleanly (`jobs.state = 'SUBMITTED'`/`'CONFIRMED'` + `applied_ledger`) without duplicate send.
  - Uses `Idempotency-Key` header on `POST /emails` via `httpx.AsyncClient` and redacts `recipient_email` in all `structlog` output.
- **`src/interfaces/webhooks.py` & `src/main.py`**:
  - Minimal FastAPI app entrypoint (`src/main.py`) with `trace_id` logging middleware, sanitized error handler, `GET /healthz`, `GET /ready` (wired to `check_postgres_health()` + `check_wal_archiving_health()`), and `POST /v1/webhooks/resend`.
  - `POST /v1/webhooks/resend` verifies Svix v1 webhook signature (`svix-id`, `svix-timestamp`, `svix-signature` with base64-decoded `whsec_` `RESEND_WEBHOOK_SECRET` and `<= 5 min` replay tolerance), updates `email_outbox` (`SENT`, `BOUNCED`, `CONFIRMED`), records `bounce_suppression`, and transitions `jobs.state` (`SUBMITTED`, `CONFIRMED`, or `NO_CHANNEL` on bounce).
- **`src/execution/imap_listener.py`**:
  - Non-blocking async IMAP client (`aioimaplib`) checking inbox/sent folders for `Message-ID` / `In-Reply-To` matches, ATS confirmation emails, and recruiter replies (`SUBMITTED` $\rightarrow$ `CONFIRMED`), leaving unrelated forwarded-lead emails intact for Milestone 4A.

### 6. Test Doubles, Unit, Integration & Chaos Tests (`tests/`)
- **`tests/doubles/email_double.py`**: Local mock Resend HTTP server (enforcing `Idempotency-Key` deduplication and configurable crash/fault injection) + local async IMAP/SMTP test double, runnable as an independent server process/fixture so `SIGKILL` on the worker does not terminate the double.
- **`tests/unit/`**: Tests for `employer_entity` extractor, 21-state transition guard, 3-layer dedup logic, and Svix/Resend webhook signature + replay verification.
- **`tests/integration/`**: Tests against real PostgreSQL 16 (`pgvector/pgvector:pg16` Docker container) verifying Alembic migrations, `FOR UPDATE SKIP LOCKED` concurrent claims, atomic lease reaper, 3-layer dedup, `applied_ledger` + `bounce_suppression`, `/healthz` + `/ready`, and Resend outbox + IMAP reconciliation.
- **`tests/chaos/`**: Real subprocess `SIGKILL` chaos tests killing worker processes mid-DB-transaction and mid-Resend-dispatch (with the mock Resend/IMAP double in a separate process), verifying `0` silent drops and `0` duplicate dispatches.

### 7. Continuous Doc API, OpenAPI 3.1 & Progress Tracker Sync
- Keep `.ai/doc-api.md` and `api/openapi/openapi.yaml` synchronized with any schema, webhook, state, or database contract refinements.
- Update `.ai/progress-tracker.md` upon Milestone 1 completion.

---

## Verification Plan
1. `ruff format --check src benchmarks tests` and `ruff check src benchmarks tests`
2. `mypy --strict src benchmarks`
3. `bandit -r src benchmarks -ll` and CI secured-logging audit (zero `print()`, zero unredacted secrets/PII)
4. `openapi-spec-validator api/openapi/openapi.yaml`
5. `pytest tests/unit tests/integration tests/chaos -v` (with PostgreSQL 16 Docker container for integration & chaos suites)

---

## Human-in-the-Loop Checkpoints
1. **Plan Approval**: Confirm this Milestone 1 implementation plan before creating migrations and code.
2. **Test Database Execution**: Confirm spinning up a local Docker `pgvector/pgvector:pg16` container for running the Milestone 1 integration and `SIGKILL` chaos tests.
