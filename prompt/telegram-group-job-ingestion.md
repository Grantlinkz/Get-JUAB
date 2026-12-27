# Implementation Plan: Telegram Group Chat Job Ingestion (`tier_c` / Forward-to-Bot) & Out-of-Telegram Execution

## Goal
Read job postings from Telegram group chats, filter/match them against the candidate profile, and execute applications **outside Telegram**:
- **Supported ATS / job-board URLs** → Channel A (`playwright_ats` via `juab-playwright`, or `juab-web` HITL handoff).
- **Email / `mailto:` applications** → Channel B (`resend_email` / `gmail_smtp` via `create_email_outbox` with tailored PDF + IMAP confirmation tracking).
- **Unsupported external URLs or Telegram-only DMs** → `NO_CHANNEL` (surfaced in `juab-web` for manual open-in-browser + tailored PDF download, manual channel entry via `POST /v1/leads/{job_id}/channel`, or manual reconciliation via `POST /v1/leads/{job_id}/reconcile`).

---

## Design Decisions & Guardrails (Aligned with `tasks/` & Codebase)
1. **v1.1 Scope: Safe Bot / Forward-to-Bot Only (MTProto Deferred to v2)**:
   - Per `tasks/Get JUAB Implementation Plan.pdf` and `tasks/Get JUAB Project Requirement.pdf`, sacrificial MTProto userbot bridges (`tier_c` MTProto) are **out of scope for v1.1** and deferred to v2 behind an isolated container and a **30-day unique-yield kill criterion**.
   - **v1.1 Implementation (`Mode A — Safe Bot / Forward-to-Bot`)**: Uses the Telegram Bot API (`getUpdates` with a dedicated `TELEGRAM_INGEST_BOT_TOKEN` to avoid polling/webhook conflicts with `TELEGRAM_BOT_TOKEN` in `TelegramSummaryBot`, or Tailscale-only `POST /v1/ingest/telegram`), filtered by `TELEGRAM_ALLOWED_SENDER_IDS` and `TELEGRAM_INGEST_CHAT_IDS`. Zero account-ban risk and zero extra container RAM overhead on the 4 GB VPS.
   - `ConnectorHealthMonitor` tracks `telegram_group` health (errors, latency, and daily unique-lead yield vs. Tier A/B) to support the v2 unique-yield evaluation.
2. **Untrusted Input & Prompt-Injection Defense**:
   - All Telegram message text is treated as untrusted input, stripped via `src/intelligence/sanitizer.py` (`sanitize_text`), and wrapped in `<untrusted_job_description>` before any LLM Geo-Eval or tailoring call.
3. **No PII Over Telegram**:
   - Reading from Telegram never sends `master_resume.json`, `candidate_facts.json`, or tailored bullets back to Telegram. Approval and diff review remain in Tailscale-only `juab-web`.
4. **Deterministic Pre-Dedup Parsing, 3-Layer Dedup & Budget Protection**:
   - `TelegramJobParser` is **100% deterministic** (no pre-dedup LLM calls) so normal chatter, duplicates, or low-relevance posts never spend cloud LLM tokens or hit the `$50/month` Budget Governor.
   - Messages without an HTTP(S) URL or email address (or failing minimal job-post heuristics) are dropped before DB insertion (`telegram_chatter_skipped` at `DEBUG` without raw message body).
   - Accepted posts run through `PipelineRunner` 3-layer dedup (14-day discovery dedup, 90-day `applied_ledger`, 14-day `employer_entity` cooldown).
   - For email-only posts with a synthetic `https://t.me/...` permalink:
     - **Skip `check_url_freshness`** (since `t.me/c/...` private group links return login/404 pages to HTTP `GET`).
     - **Prevent `employer_entity` cooldown collisions**: when `company_name` is `"Unknown"` or generic, never derive `employer_entity` from `t.me` (use a per-recipient-domain or per-message fallback key so unrelated email-only leads do not collide in the 14-day `employer_entity` cooldown).

---

## Step-by-Step Implementation Plan

### Step 1: Config, Schemas, DB Constraints & Redaction
- **`src/core/schemas/domain.py`**:
  - Extend `JobSpec.source_tier` to `Literal["tier_a", "tier_b", "tier_c"]`.
  - Extend `AppliedLedgerEntry.channel` (and `JobRow` / `applied_ledger` check constraints if present) to allow `"manual_external"` alongside `"playwright_ats"` and `"resend_email"` for `NO_CHANNEL` manual reconciliations.
- **`src/core/config.py`**:
  - Add `TELEGRAM_INGEST_ENABLED: bool = False`
  - Add `TELEGRAM_INGEST_BOT_TOKEN: str = ""` (dedicated ingest bot token; falls back to `TELEGRAM_BOT_TOKEN` only if explicitly configured and non-conflicting)
  - Add `TELEGRAM_INGEST_CHAT_IDS: str = ""` (comma-separated allowed chat IDs/usernames)
  - Add `TELEGRAM_ALLOWED_SENDER_IDS: str = ""` (for forwarded-to-bot authorization)
- **`src/core/logging.py`**:
  - Ensure `TELEGRAM_INGEST_BOT_TOKEN` and any Telegram session/token fields are covered by secret redaction.
- **`src/core/db.py` & `migrations/versions/`**:
  - Update `JobRow` `ck_jobs_source_tier` from `('tier_a', 'tier_b')` to `('tier_a', 'tier_b', 'tier_c')` (and `ck_jobs_channel` if `"manual_external"` is persisted on `jobs.channel`).
  - Add an Alembic migration extending `ck_jobs_source_tier` and adding `telegram_ingest_cursors` (`chat_id`, `last_message_id`, `update_offset`, `updated_at`) for crash-safe offset persistence.

### Step 2: Deterministic Telegram Message Parser (`src/ingestion/telegram_ingestion.py`)
Create `TelegramJobParser` (modeled on `src/ingestion/email_ingestion.py`):
- Extract all `http://` / `https://` URLs (including Telegram `text_link` entities) and email addresses / `mailto:` links from message text.
- Skip chatter: if neither a valid URL nor a valid email is present, return `None` (log `telegram_chatter_skipped` at `DEBUG` without raw message body).
- URL selection & canonicalization:
  - Prefer known ATS/job-board URLs (`infer_ats_platform(url) is not None`) over generic links (e.g., company homepage or Telegram invite links).
  - If email-only (no external URL), synthesize a deterministic permalink `https://t.me/c/{abs_chat_id}/{message_id}` (or `https://t.me/{username}/{message_id}`) so `JobSpec.canonical_url` (`AnyHttpUrl`) remains unique and traceable.
- Extract `company_name` and `role_title` using **strictly deterministic** regex/heuristics (no LLM calls before dedup/pre-filter), falling back to safe defaults if ambiguous.
- Build `JobSpec(source_tier="tier_c", connector="telegram_group", canonical_url=..., recipient_email=..., raw_description_sanitized=sanitize_text(text), ...)`.

### Step 3: Bot / Forward-to-Bot Ingestion Reader (`src/ingestion/telegram_ingestion.py`)
- **`TelegramBotIngestor`**:
  - Polls `getUpdates` using `TELEGRAM_INGEST_BOT_TOKEN` (persisting `update_offset` / per-chat `last_message_id` in `telegram_ingest_cursors`) and/or accepts Tailscale-only `POST /v1/ingest/telegram` payloads.
  - Verifies `chat.id` / `from.id` against `TELEGRAM_INGEST_CHAT_IDS` and `TELEGRAM_ALLOWED_SENDER_IDS` (fail-closed if both allowlists are empty).
  - Parses messages via `TelegramJobParser` and records `ConnectorHealthMonitor` metrics (`telegram_group`: status, latency, yielded count).

### Step 4: Pipeline & Channel Routing (`src/worker.py`)
- Register `TelegramBotIngestor` in `src/worker.py` (`run_discovery_once`) when `TELEGRAM_INGEST_ENABLED=True`.
- Fix `PipelineRunner.process_job` (`src/worker.py`) so `row.source_tier` (`"tier_c"`) is preserved rather than coerced to `"tier_a"`.
- In `ingest_job_specs`:
  - Bypass `check_url_freshness` for synthetic `t.me` email-only permalinks.
  - Guard `extract_employer_entity` against `"t.me"` / `"unknown"` collisions on email-only leads.
- Verify `infer_submission_channel(canonical_url, recipient_email)` routing:
  1. **Supported ATS/board URL** → `channel="playwright_ats"` → `AWAITING_APPROVAL` → on approval (`VERIFIED`), `juab-playwright` opens the URL outside Telegram and submits.
  2. **Email-only (or unsupported URL + `recipient_email` present)** → `channel="resend_email"` → `AWAITING_APPROVAL` → on approval (`SENDING`), `create_email_outbox` sends the tailored PDF via Resend or Gmail SMTP.
  3. **Unsupported external URL with no email** → `channel=None` → `NO_CHANNEL` (user opens `canonical_url` from `juab-web`, downloads the tailored PDF, applies manually, or supplies a channel via `POST /v1/leads/{job_id}/channel`).

### Step 4B: `NO_CHANNEL` Manual-Apply Flow (`worker.py`, `leads.py`, `state_machine.py`, `juab-web`)
- **Telegram Digest Notification & Interrupt Cap (`src/worker.py`, `src/interfaces/telegram_bot.py`)**:
  - Include `NO_CHANNEL` in `DIGEST_STATES` and notify via `_notify_hitl_digest` when `next_hitl == JobState.NO_CHANNEL`, strictly respecting the `<= 12/day` `Africa/Lagos` interrupt cap (`HITL_MAX_DAILY_INTERRUPTS`).
- **Tailored PDF Endpoint (Already Implemented in `src/interfaces/leads.py`)**:
  - Reuse existing `GET /v1/leads/{job_id}/pdf` (Tailscale Admin, path-traversal-validated) — optionally add `?download=1` (`Content-Disposition: attachment`) if needed for one-click download.
- **Manual Reconciliation & `applied_ledger` Write (`src/interfaces/leads.py`, `src/queue/state_machine.py`)**:
  - Extend `VALID_TRANSITIONS[JobState.NO_CHANNEL]` in `src/queue/state_machine.py` to permit `SUBMITTED` and `CONFIRMED`.
  - Allow `NO_CHANNEL` in `POST /v1/leads/{job_id}/reconcile` (`src/interfaces/leads.py`), recording optional `confirmation_id` and `notes`, setting `channel="manual_external"` if `channel` is `None`, and inserting an `applied_ledger` entry so 90-day dedup and 14-day `employer_entity` cooldown remain accurate.
- **`juab-web` `NO_CHANNEL` Panel (`web/src/app/leads/[job_id]/page.tsx`)**:
  - Add an **"Open Career Page"** external link (`job.canonical_url`, `target="_blank" rel="noopener noreferrer"`), a **"Download Tailored PDF"** button (using existing `getLeadPdfUrl(jobId)`), and **"I Applied Manually"** (`reconcile` → `SUBMITTED`) / **"Skip / Reject"** (`reject`) actions alongside the existing **Supply Execution Channel** form.

### Step 5: Sync Docs, OpenAPI, & Verify
- Update `.ai/doc-api.md`, `api/openapi/openapi.yaml`, and `.ai/progress-tracker.md` for `tier_c`, `telegram_ingest_cursors`, `POST /v1/ingest/telegram`, `NO_CHANNEL` reconcile rules, and `manual_external` ledger channel.
- Write unit & integration tests in `tests/unit/test_telegram_ingestion.py` (and `leads` / `state_machine` tests):
  - Chatter filtering (messages with no URL/email ignored)
  - ATS URL extraction + `playwright_ats` routing
  - `mailto:` / email extraction + `resend_email` routing + `t.me` freshness-skip & non-colliding `employer_entity`
  - Unsupported URL without email → `NO_CHANNEL`, `NO_CHANNEL` → `SUBMITTED` reconcile + `applied_ledger` insert (`manual_external`)
  - Prompt-injection `</untrusted_job_description>` escaping & secret redaction
  - Allowlist enforcement (`TELEGRAM_ALLOWED_SENDER_IDS` / `TELEGRAM_INGEST_CHAT_IDS`) and fail-closed default
- Run quality gates:
  - `ruff format --check .`
  - `ruff check .`
  - `mypy --strict src playwright_runner benchmarks`
  - `bandit -r src playwright_runner benchmarks -ll`
  - `pytest`
