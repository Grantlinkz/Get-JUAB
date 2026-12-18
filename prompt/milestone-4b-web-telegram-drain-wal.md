# Implementation Plan: Milestone 4B — Web Per-Bullet Diff UI, Telegram Bot, Graceful Drain & WAL/PITR

## Goal
Complete **Milestone 4B (Weeks 7–8)** of **Get JUAB (`get-juab` v1.1)**: implement the FastAPI admin/HITL REST API (`src/interfaces/`), the Tailscale-bound Next.js per-bullet diff & observability dashboard (`web/`), the PII-free volume-capped Telegram summary bot (`src/interfaces/telegram_bot.py`), `SIGTERM` 30s graceful-shutdown drain (`src/main.py` & worker coordinator), and encrypted PostgreSQL 16 WAL/PITR backup & restore tooling (`scripts/`).

---

## Current Baseline
- **Completed**: Phase 0, Milestone 0, Milestone 2, Milestone 4A.
- **In Progress (external Docker/Linux env)**: Milestone 1 (integration & chaos tests awaiting Docker `pgvector/pgvector:pg16` daemon) and Milestone 3 (native WeasyPrint GTK3 verification in Docker/Linux).
- **Unit Test Baseline**: `tests/unit` passes (`83 passed`).
- **Missing for Milestone 4B**:
  1. FastAPI `/v1/leads*` and `/v1/observability/summary` endpoints (already specified in `api/openapi/openapi.yaml` and `.ai/doc-api.md`, not yet mounted in `src/main.py`).
  2. Prometheus `juab_jobs_state_total{state}` (`Gauge`) and `juab_human_review_dwell_seconds` (`Histogram`) in `src/core/metrics.py`.
  3. Next.js dashboard in `web/` (referenced by `docker-compose.yml` `juab-web` service).
  4. PII-free Telegram summary bot (`<= 12` daily interrupts).
  5. `SIGTERM` 30s drain coordinator marking in-flight Playwright RPCs as `SUBMIT_UNKNOWN`.
  6. Encrypted (`age` / `AES-256`) PostgreSQL 16 WAL/PITR backup and restore scripts.

---

## Scope & Deliverables

### 0. PostgreSQL Schema & State Machine Readiness (`src/core/db.py`, `migrations/versions/0006_milestone_4b_hitl_fields.py`, `src/queue/state_machine.py`)
- **Alembic Migration `0006_milestone_4b_hitl_fields.py` & `JobRow` updates**:
  - Add persistence for Milestone 4B HITL and observability fields missing from `0001`–`0005`: `archetype` (`String`, indexed for `GET /v1/leads?archetype=`), `geo_evaluation` (`JSONB` or structured columns), `pdf_page_count` (`Integer`), `ats_parse_accuracy` (`Double`), `approve_sensitive_fields` (`Boolean`), `dwell_seconds` (`Double`, for durable `median_dwell_seconds`), `screening_answers_override` (`JSONB`, for per-`job_id` answers when `persist_to_facts=False`), `missing_question` (`Text`), `handoff_url` (`Text`), `confirmation_id` (`String`), `reconcile_notes` (`Text`), and `telegram_interrupt_log` (or daily counter table keyed by `Africa/Lagos` `UTC+1` date).
- **State Machine `applied_ledger` Fix (`src/queue/state_machine.py`)**:
  - Update `transition_job_state()` so transitioning directly to `JobState.CONFIRMED` (e.g., from `SUBMIT_UNKNOWN` or `CAPTCHA_PAUSED` via `/reconcile`) also invokes `_ensure_applied_ledger_entry()`, preserving 3-layer dedup.

### 1. FastAPI Admin & Observability Endpoints (`src/interfaces/leads.py`, `src/interfaces/observability.py`, `src/core/metrics.py`, `src/main.py`)
- **Lead Management Router (`src/interfaces/leads.py`)**:
  - `GET /v1/leads`: Paginated list of `JobSpec` (`state`, `channel`, `archetype`, `limit`, `offset`), returning `{items, total}`.
  - `GET /v1/leads/{job_id}/diff`: Returns `{job, geo_evaluation, diffs, audits, pdf_page_count, ats_parse_accuracy}` sourced from `jobs` and `tailoring_audits`.
  - `POST /v1/leads/{job_id}/approve`: Validates `AWAITING_APPROVAL` state and non-null `channel` (`409` otherwise), applies optional `edited_bullets` (re-validating numeric consistency via `src/intelligence/numeric_validator.py`, updating `tailoring_audits`, and re-rendering the WeasyPrint PDF via `src/synthesis/` so execution never sends a stale PDF), records `approve_sensitive_fields` and `dwell_seconds` (persisted in DB + observed in `juab_human_review_dwell_seconds`), and transitions to `SUBMITTING` (`playwright_ats`) or `SENDING` (`resend_email`).
  - `POST /v1/leads/{job_id}/reject`: Records `human_reject_reason` and transitions to `GEO_REJECTED` (if geo-stage) or `EXPIRED` (never `FAILED`, preserving technical failure telemetry; returns `409` for invalid states such as `SUBMIT_UNKNOWN` or terminal states).
  - `POST /v1/leads/{job_id}/geo-review`: Adjudicates `GEO_REVIEW` -> `GEO_APPROVED` or `GEO_REJECTED`.
  - `POST /v1/leads/{job_id}/channel`: Supplies `ats_url` or `recruiter_email` for `NO_CHANNEL` -> `AWAITING_APPROVAL`.
  - `POST /v1/leads/{job_id}/screening-answer`: Records `question_key`/`answer` for `PAUSED_QUESTION`; when `persist_to_facts=True` (default), updates `CandidateFacts.custom_screening_answers` in `seed/candidate_facts.json` atomically; when `False`, stores per-`job_id` only (`screening_answers_override`); transitions to `AWAITING_APPROVAL`.
  - `POST /v1/leads/{job_id}/reconcile`: Reconciles `SUBMIT_UNKNOWN` or `CAPTCHA_PAUSED` -> `SUBMITTED`, `CONFIRMED`, or `FAILED`, recording `confirmation_id`/`reconcile_notes` and writing `applied_ledger` on both `SUBMITTED` and `CONFIRMED`.
- **Observability Router & Metrics (`src/interfaces/observability.py`, `src/core/metrics.py`)**:
  - Add `JOBS_STATE_TOTAL` (`Gauge`, `juab_jobs_state_total{state}`) and `HUMAN_REVIEW_DWELL_SECONDS` (`Histogram`, `juab_human_review_dwell_seconds`) to `src/core/metrics.py`.
  - `GET /v1/observability/summary`: Computes `ObservabilitySummary` (`funnel_counts`, `monthly_spend_usd`, `daily_spend_usd`, `daily_tier_b_throttled`, `cost_per_confirmed_app_usd`, `nli_false_rejection_rate`, `fallback_to_master_rate`, `median_dwell_seconds` from persisted `dwell_seconds`, and `connector_health` backed by DB job/connector telemetry so it survives restarts).
- **CORS & Tailscale Binding (`src/main.py`)**:
  - Mount `leads_router` and `observability_router`, configure CORS for `JUAB_WEB_BASE_URL` / `http://127.0.0.1:3000`, and refresh `juab_jobs_state_total` on `/metrics`.

### 2. Graceful `SIGTERM` 30s Drain (`src/main.py`, `src/queue/worker.py`)
- Wire `LeaseWorker` + `DrainCoordinator` into `src/main.py` lifespan and `SIGTERM`/`SIGINT` handlers, and track in-flight tasks in `LeaseWorker._active_tasks` (`src/queue/worker.py`) so `drain()` actually awaits active tasks:
  1. Sets `app.state.draining = True` (`/ready` immediately returns `503` `draining`).
  2. Stops claiming new queue leases from `jobs`.
  3. Waits up to `DRAIN_TIMEOUT_SECONDS` (30s) for active short tasks to finish.
  4. Marks any uncompleted `SUBMITTING` Playwright RPCs as `SUBMIT_UNKNOWN` in PostgreSQL before process exit (leaving `SENDING` protected by `email_outbox` + IMAP reconciliation).

### 3. PII-Free Telegram Summary Bot (`src/interfaces/telegram_bot.py`)
- Async `httpx` client for Telegram Bot API (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
- **Strict PII-Free & Content Invariant**: Messages include only `job_id`, `role_title`, `company_name`, `state`, and a Tailscale-only deep link (`{JUAB_WEB_BASE_URL}/leads/{job_id}`) — **zero** resume bullets, **zero** candidate PII (email, phone, address, salary bands), and **zero** screening answers.
- **Durable Daily Interrupt Cap**: Enforces `HITL_MAX_DAILY_INTERRUPTS` (`<= 12/day`) persisted in PostgreSQL keyed by `Africa/Lagos` (`UTC+1`) date (surviving restarts), with high-priority immediate alerts (`CAPTCHA_PAUSED`, `SUBMIT_UNKNOWN`, `PAUSED_QUESTION`) and batched digest summaries for `AWAITING_APPROVAL` / `GEO_REVIEW`.

### 4. Next.js Per-Bullet Diff & Observability Dashboard (`web/`)
- Next.js (App Router, TypeScript, Tailwind CSS) standalone build (`web/Dockerfile` fitting `384m` RAM limit in `docker-compose.yml`).
- **Server-Side API Proxy**: Route browser requests through Next.js server-side Route Handlers / rewrites to `http://juab-core:8000` over `juab_internal` (avoiding Next.js build-time `NEXT_PUBLIC_API_BASE_URL` baking issues in `docker-compose.yml` and Tailscale CORS errors).
- Pages/Components:
  - `/` — **Lead Queue & Funnel**: Filter by `state`, `channel`, `archetype`, pagination, and quick-triage badges.
  - `/leads/[job_id]` — **Per-Bullet Diff & HITL Triage**:
    - Side-by-side `original_text` vs `tailored_text` with `entailment_verdict` (`ENTAILED`/`EXAGGERATED`/`UNSUPPORTED`), `numeric_check_passed`, `relevance_score`, and inline per-bullet accept/reject/edit.
    - Sensitive-field approval toggle (`comp`, `visa`, `notice`, `relocation`), dwell-time timer (`dwell_seconds`), and Approve / Reject actions.
    - Contextual triage panels for `GEO_REVIEW` (`GeoEvaluation` evidence & UTC+1 overlap), `NO_CHANNEL` (ATS URL / recruiter email), `PAUSED_QUESTION` (screening answer + `persist_to_facts`), and `CAPTCHA_PAUSED` / `SUBMIT_UNKNOWN` (manual handoff link + Reconcile `SUBMITTED`/`CONFIRMED`/`FAILED`).
  - `/observability` — **Unit Economics & Quality Dashboard**: Funnel counts, monthly/daily spend vs `$50/mo` Budget Governor cap, NLI false-rejection & fallback-to-master rates, median human dwell time (`< 10s` rubber-stamping warning), and Tier A/B connector health.

### 5. PostgreSQL 16 WAL/PITR Backup & Restore Scripts (`scripts/`, `docs/runbooks.md`)
- `scripts/backup_wal.sh`: Targets the Docker `pgvector/pgvector:pg16` (`juab-db`) + `./wal_archive` topology, runs `pg_basebackup`, encrypts base backup and WAL segments at rest (`age` / `AES-256` via `openssl`), verifies archive integrity, and supports parameterized off-host sync (e.g., `rclone` / `rsync`).
- `scripts/restore_pitr.sh`: Pulls/decrypts the base backup and WAL archives into the `juab-db` volume, configures `recovery.signal` + `recovery_target_timeline = 'latest'`, and outputs the Runbook 3 post-restore ledger reconciliation checklist before `juab-core` workers start.

### 6. Tests & Documentation Sync
- **Unit & API Tests (`tests/unit/`)**:
  - `tests/unit/test_leads_and_observability_api.py`: All `/v1/leads*` and `/v1/observability/summary` endpoints, state transition guards (`409` on invalid state/missing channel), numeric validation + PDF re-render on `edited_bullets`, `persist_to_facts` behavior, `applied_ledger` write on `reconcile -> CONFIRMED`, and `juab_human_review_dwell_seconds` / `juab_jobs_state_total` metrics.
  - `tests/unit/test_telegram_and_drain.py`: Telegram PII-redaction assertions (no email/phone/salary/resume text), durable `UTC+1` `<= 12/day` interrupt cap, and `SIGTERM` drain tracking `_active_tasks` and marking in-flight `SUBMITTING` leads as `SUBMIT_UNKNOWN`.
- **Frontend Verification**: `npm run build` / `npm run lint` / `npx tsc --noEmit` in `web/`.
- **Doc Sync**: Keep `.ai/doc-api.md` (including `0006` schema updates), `api/openapi/openapi.yaml` (including `PlaywrightSubmitRequest.approved_sensitive_fields` alignment), and `.ai/progress-tracker.md` synchronized.

---

## Verification Plan
1. `ruff format --check .` and `ruff check .`
2. `mypy --strict src playwright_runner benchmarks`
3. `bandit -r src playwright_runner benchmarks -ll` and secured-logging audit
4. `openapi-spec-validator api/openapi/openapi.yaml`
5. `pytest tests/unit -v`
6. `cd web && npm run lint && npx tsc --noEmit && npm run build`

---

## Human-in-the-Loop Checkpoints
1. **Plan Approval**: Confirm this Milestone 4B implementation plan before writing code.
2. **Calibrated Defaults**: Confirm keeping `AUTO_SUBMIT=False`, `HITL_MAX_DAILY_INTERRUPTS=12`, `DRAIN_TIMEOUT_SECONDS=30`, and Tailscale-only binding (`TAILSCALE_BIND_HOST=127.0.0.1` default) for `juab-web` and FastAPI admin routes.
3. **External Operational Gates**: Confirm that live `apply.yourdomain.com` GlockApps inbox-placement testing and the 7-day live VPS dry run remain external operational verification steps after Milestone 4B code is complete.
