# Documented APIs & Contracts - Get JUAB (`get-juab` v1.1)

This document is the authoritative specification for all FastAPI operational/admin HTTP endpoints, Pydantic v2 schemas, `juab-playwright` internal RPC contracts, PostgreSQL 16 state/outbox contracts, and observability metrics of Get JUAB.

> [!IMPORTANT]
> **Continuous Doc API & OpenAPI 3.1 Updates**: This file and `api/openapi/openapi.yaml` MUST be kept synchronized on **every code change or addition**, regardless of how small the modification is.

---

## 1. OpenAPI 3.1 FastAPI Specification (`src/interfaces/` & `api/openapi/openapi.yaml`)

### Base URL & Exposure
`http://localhost:8000` (Bound exclusively to Tailscale / Cloudflare Access; zero public internet exposure except signed webhook ingress if configured).

### Operational & Admin Endpoints

| Method | Endpoint | Description | Auth Scope |
| :--- | :--- | :--- | :--- |
| `GET` | `/healthz` | Liveness probe (event-loop responsiveness) | Internal / Docker |
| `GET` | `/ready` | Readiness probe (checks PostgreSQL 16 + WAL health & drain state) | Internal / Docker |
| `GET` | `/metrics` | Prometheus metrics scrape endpoint | Internal / Tailscale |
| `GET` | `/openapi.yaml` | Raw OpenAPI 3.1 YAML specification | Internal / Tailscale |
| `GET` | `/docs` | Swagger UI / ReDoc interface | Internal / Tailscale |
| `GET` | `/v1/leads` | Paginated list of leads filterable by `state`, `channel`, and `archetype` | Tailscale Admin |
| `GET` | `/v1/leads/{job_id}/diff` | Per-bullet diff (`master_resume.json` or `matched_profile_snapshot` vs. tailored bullets), `GeoEvaluation`, `EntailmentAudit`, matched profile metadata, PDF preview metadata, and `ManualApplyKit` (for `NO_CHANNEL` / `CAPTCHA_PAUSED` / `PAUSED_QUESTION`) | Tailscale Admin |
| `GET` | `/v1/leads/{job_id}/pdf` | Stream the rendered tailored PDF artifact (`application/pdf`, `inline` or `?download=1` `attachment`) with path-traversal protection | Tailscale Admin |
| `GET` | `/v1/resumes` | List all non-archived resume profiles (max 5 active slots), keywords, confirmation status, and bullet counts | Tailscale Admin |
| `GET` | `/v1/resumes/{profile_id}` | Return full parsed `MasterResume` JSON and validation warnings for a resume profile | Tailscale Admin |
| `POST` | `/v1/resumes` | Upload a resume profile (`.pdf`/`.docx`/`.txt`/`.json`, `<= 5 MB`) with `pg_advisory_xact_lock` max-5 cap enforcement and entailed keyword generation | Tailscale Admin |
| `PUT` | `/v1/resumes/{profile_id}` | In-place multipart file replacement (`.pdf`/`.docx`/`.txt`/`.json`, `<= 5 MB`), incrementing `version` and re-computing active embedding | Tailscale Admin |
| `POST` | `/v1/resumes/{profile_id}/keywords` | Regenerate or update entailed keywords and re-compute active profile embedding | Tailscale Admin |
| `PATCH` | `/v1/resumes/{profile_id}` | Update profile `name`, `keywords`, `is_active`, `is_confirmed`, or edited `resume_json` bullets; increments `version` and re-computes embedding | Tailscale Admin |
| `DELETE` | `/v1/resumes/{profile_id}` | Soft-delete (`archived_at = now()`) if referenced by `jobs`/`applied_ledger` (freeing its 5-profile slot); hard-delete if unreferenced | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/approve` | Human approval (with optional per-bullet edits & sensitive-field approval) setting `jobs.approved_at` and transitioning `AWAITING_APPROVAL` $\rightarrow$ `VERIFIED` (for `playwright_ats` durable handoff) or `SENDING` | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/reject` | Human rejection transitioning lead to `GEO_REJECTED` (if geo-stage) or `EXPIRED` / human-rejected terminal metadata (never `FAILED`, preserving technical failure telemetry) | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/geo-review` | Adjudicate `GEO_REVIEW` lead (`GEO_APPROVED` or `GEO_REJECTED`) | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/channel` | Supply a manual ATS URL or recruiter email for `NO_CHANNEL` leads and transition to `AWAITING_APPROVAL` | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/screening-answer` | Supply missing screening answer for `PAUSED_QUESTION`; always persists to `jobs.screening_answers_override` in PostgreSQL (`persist_to_facts` defaults to `false`; when `true`, updates `seed/candidate_facts.json` after DB commit), and enforces `question_key == jobs.missing_question` when set | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/reconcile` | Reconcile `SUBMIT_UNKNOWN`, `CAPTCHA_PAUSED`, `NO_CHANNEL`, or restore-recovered `SUBMITTING` lead (`SUBMITTED`, `CONFIRMED`, or `FAILED`) | Tailscale Admin |
| `POST` | `/v1/leads/resolve-no-channel` | Trigger an on-demand `ChannelResolver` sweep over `NO_CHANNEL` leads (single `job_id` or bounded batch) | Tailscale Admin |
| `POST` | `/v1/ingest/telegram` | Ingest a Telegram Bot API `Update` payload into `tier_c` discovery (fail-closed allowlist) | Tailscale Admin |
| `POST` | `/v1/webhooks/resend` | Signed Resend delivery/bounce/complaint webhook handler (`401` on bad signature, `422` on invalid payload envelope) | Signed Webhook |
| `GET` | `/v1/me` | Return authenticated tenant profile, region, model choices, plan, and active quotas (`MeProfileResponse`) | `ClerkBearerAuth` |
| `POST` | `/v1/me/onboarding` | Complete post-signup country, IANA timezone, working hours, and niche-board onboarding | `ClerkBearerAuth` |
| `PATCH` | `/v1/me` | Update tenant preferences (ADR-002 cross-family, benchmarked model allowlist, admin-only `local` mode, locked `auto_submit`) | `ClerkBearerAuth` |
| `GET` | `/v1/me/facts` | Return tenant-scoped `candidate_facts` (decrypting sensitive fields in memory only) | `ClerkBearerAuth` |
| `PUT` | `/v1/me/facts` | Persist tenant-scoped `candidate_facts` (AES-256-GCM encrypted sensitive payload) | `ClerkBearerAuth` |
| `GET` | `/v1/me/archetypes` | List tenant-scoped target role archetypes (pinned `text-embedding-3-small` 1536-dim) | `ClerkBearerAuth` |
| `PUT` | `/v1/me/archetypes` | Replace tenant target role archetypes | `ClerkBearerAuth` |
| `GET` | `/v1/api-keys` | List masked write-only BYOK LLM key metadata (`openai`, `anthropic`, `gemini` only) | `ClerkBearerAuth` |
| `PUT` | `/v1/api-keys/{provider}` | Encrypt and upsert BYOK LLM key (write-only; forbids custom `base_url`) | `ClerkBearerAuth` |
| `POST` | `/v1/api-keys/{provider}/verify` | Rate-limited (`5/min`) fixed-endpoint key verification; scrubs secret from errors | `ClerkBearerAuth` |
| `DELETE` | `/v1/api-keys/{provider}` | Delete tenant BYOK LLM key from `user_api_keys` | `ClerkBearerAuth` |
| `GET` | `/v1/billing/plans` | Resolve eligible PPP tier, currency, gateway, and quotas via 3-signal verification | `ClerkBearerAuth` |
| `POST` | `/v1/billing/checkout` | Server-resolved checkout session (`Idempotency-Key` required, rate-limited `10/min`) | `ClerkBearerAuth` |
| `GET` | `/v1/billing/subscription` | Return normalized active subscription and remaining quotas | `ClerkBearerAuth` |
| `POST` | `/v1/webhooks/clerk` | Svix HMAC-SHA256 verified, idempotent Clerk webhook (`user.created`/`updated`/`deleted`) | Signed Webhook |
| `POST` | `/v1/webhooks/paddle` | `Paddle-Signature` verified, idempotent Paddle MoR webhook | Signed Webhook |
| `POST` | `/v1/webhooks/paystack` | `x-paystack-signature` (HMAC-SHA512) verified, idempotent Paystack webhook | Signed Webhook |
| `POST` | `/v1/webhooks/flutterwave` | `verif-hash` verified, idempotent Flutterwave webhook | Signed Webhook |
| `GET` | `/v1/observability/summary` | Pipeline funnel, unit economics (`<= $50/mo`, daily spend), NLI/geo quality, and connector health (`ObservabilitySummary`) | Tailscale Admin |

---

## 2. Pydantic v2 Schema Contracts (`src/core/schemas/`)

All schema models enforce `ConfigDict(extra="forbid")` and are mirrored in `api/openapi/openapi.yaml`.

### Core Domain Schemas
- **`JobSpec`**: `job_id` (UUID), `source_tier` (`"tier_a" | "tier_b" | "tier_c"`), `connector` (`str`), `canonical_url` (`AnyHttpUrl`), `ats_req_id` (`str | None`), `company_name` (`str`), `employer_entity` (`str`), `role_title` (`str`), `raw_description_sanitized` (`str`), `recipient_email` (`str | None`), `ats_platform` (`str | None`), `channel_checked_at` (`datetime | None`), `matched_profile_id` (`UUID | None`), `matched_keywords` (`list[str]`), `state` (one of the 21 explicit states), `missing_question` (`str | None`), `discovered_at` (`datetime`), `trace_id` (`str`).
- **`ResumeProfileSpec` / `ResumeProfileSummary` / `ResumeProfileCreate` / `ResumeProfileUpdate`**: Multi-resume profile contracts (`profile_id`, `name`, `version`, `keywords`, `resume_json: MasterResume`, `is_active`, `is_confirmed`, `archived_at`, `created_at`, `updated_at`), backed by PostgreSQL `resume_profiles` (`embedding_1536` `Vector(1536)` + `embedding_768` `Vector(768)` with HNSW cosine indexes via `0009_resume_profiles.py`, plus `jobs.matched_profile_id`, `jobs.matched_keywords`, and `jobs.matched_profile_snapshot`).
- **`GeoEvaluation`**: `eligible` (`bool`), `authorization_verdict` (`Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]`), `timezone_overlap_hours` (`float`), `evidence_span` (`str`), `confidence_method` (`str`), `calibrated_score` (`float`, `0.0..1.0`). Routing invariant: `calibrated_score < GEO_MIN_CONFIDENCE` (`0.85`, or `>= 0.90` for uncalibrated non-`NG` `raw_cloud_v1`) or `timezone_overlap_hours < GEO_MIN_TIMEZONE_OVERLAP_HOURS` (`3.0` default) $\rightarrow$ `GEO_REVIEW`.
- **`EntailmentAudit`**: `verdict` (`Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]`), `claim_text` (`str`), `source_bullet_id` (`str`), `numeric_check_passed` (`bool`), `retry_count` (`int`, `0..2`).
- **`TailoredBulletDiff`**: `bullet_id` (`str`), `original_text` (`str`), `tailored_text` (`str`), `entailment_verdict` (`Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]`), `relevance_score` (`float`).
- **`AppliedLedgerEntry`**: `ledger_id` (`UUID`), `job_id` (`UUID`), `ats_req_id` (`str | None`), `employer_entity` (`str`), `canonical_url` (`AnyHttpUrl`), `role_title` (`str`), `email_company_title_key` (`str | None`), `channel` (`Literal["playwright_ats", "resend_email", "manual_external"]`), `applied_at` (`datetime`), `expires_at` (`datetime | None`, `None` = indefinite for `ats_req_id`, `applied_at + 90d` otherwise), `description_embedding` (`list[float] | None`, 1536-dim cloud vector; `applied_ledger` and `jobs` also persist nullable `description_embedding_768` `Vector(768)` with HNSW cosine indexes for `LLM_ROUTE_MODE=local`).
- **`EmailOutboxRecord`**: `outbox_id` (`UUID`), `job_id` (`UUID`), `idempotency_key` (`str`), `message_id` (`str`), `recipient_email` (`str`), `status` (`Literal["SENDING", "SENT", "CONFIRMED", "BOUNCED", "FAILED"]`), `sent_at` (`datetime | None`). *(DB-only persistence fields in `email_outbox`: `payload_hash`, `attempt_id`, `resend_email_id`, `last_error`, `created_at`, `updated_at`.)*
- **`SpendLedgerEntry`**: `spend_id` (`UUID`), `job_id` (`UUID | None`), `service` (`Literal["llm_cloud", "llm_local", "serper", "resend", "vps_fixed", "playwright_serverless"]`), `stage` (`str`), `model_or_provider` (`str`), `cost_usd` (`float`), `recorded_at` (`datetime`). *(DB-only persistence fields in `spend_ledger`: `user_id` attributed to `job.user_id`, `status` in `{"reserved", "settled", "needs_reconciliation", "released"}`. In `serverless` mode, `reserve_playwright_serverless()` atomically reserves spend under advisory lock `748201`, releases on rollback before `SUBMITTING`, and persists elapsed `actual_cost_usd` on both `settled` and `needs_reconciliation`.)*
- **`ObservabilitySummary`**: `funnel_counts` (`dict[str, int]`), `monthly_spend_usd` (`float`), `daily_spend_usd` (`float`), `daily_tier_b_throttled` (`bool`), `cost_per_confirmed_app_usd` (`float | None`), `nli_false_rejection_rate` (`float`), `fallback_to_master_rate` (`float`), `median_dwell_seconds` (`float | None`), `connector_health` (`dict[str, dict[str, float | int]]`), `candidate_country` (`str`), `candidate_timezone` (`str`).

### Layer-5 Operational & Fixture Schemas
- **`HealthResponse`**: `status` (`Literal["ok"]`), `service` (`str`), `version` (`str`), `candidate_country` (`str`), `candidate_timezone` (`str`), `timestamp` (`datetime`).
- **`ReadyResponse`**: `status` (`Literal["ready", "draining", "degraded"]`), `postgres_ok` (`bool`), `wal_archiving_ok` (`bool`), `draining` (`bool`), `timestamp` (`datetime`).
- **`ErrorResponse`**: `error_code` (`str`), `message` (`str`), `trace_id` (`str | None`).
- **`PostTrimResumePayload` / `PostTrimRole` / `PostTrimBullet`** (`src/synthesis/renderer.py`): Exact post-trim JSON payload (`profile`, retained `roles`/`bullets` with `>= 2` bullets per `is_recent=True` role, `skills`, `education`) rendered to single-column WeasyPrint PDF and verified against `pdfminer.six` and `PyMuPDF`.
- **Seed & Benchmark Contracts**: `MasterResume` (`>= 2` bullets per recent role, unique `bullet_id`s), `CandidateFacts` (low-stakes auto-fill + `human_gated_sensitive_fields` with FX-dated USD/local compensation bands where optional `ngn_annual_min == round(usd_annual_min * fx_rate_ngn_per_usd)` and `ngn_annual_max == round(usd_annual_max * fx_rate_ngn_per_usd)` + `custom_screening_answers: dict[str, str]`), `ArchetypesConfig`, `GeoBenchmarkItem` (`4` strata), `TailoringBenchmarkItem` (`dev` / `holdout` split).

---

## 3. Isolated `juab-playwright` Internal RPC Contract (`playwright_runner/server.py`)

Called exclusively by `juab-core` over the internal Docker bridge (never exposed publicly), authenticated via request-bound HMAC-SHA256 headers (`X-Juab-Timestamp` as Unix time in integer seconds within 300 seconds of the server's clock + `X-Juab-Signature = hex(HMAC-SHA256(PLAYWRIGHT_RPC_SECRET, "{ts}.{path}.{body}"))`, required when `PLAYWRIGHT_RPC_SECRET` is configured or in `staging`/`production`):
- **`POST /rpc/render`**:
  - Request: `url` (`AnyHttpUrl`), `timeout_ms` (`int`, default `15000`), `wait_until` (`Literal["domcontentloaded", "networkidle"]`, default `"networkidle"`), `ats_platform` (`"greenhouse" | "lever" | "ashby" | "workable" | "wellfound" | "indeed" | "trulyremotework" | "trulyremote" | "myjobmag" | "jobberman" | "generic_form" | null`, optional; when `"wellfound"`, `"indeed"`, `"myjobmag"`, or `"jobberman"`, accepts optional inline `storage_state_b64` decrypted by `juab-core` from `user_ats_sessions` into an ephemeral `0600` temp file deleted in `finally:`, or falls back to `/app/sessions/<platform>_state.json` in `local` mode; returns `BOT_BLOCKED` if missing or redirected to login).
  - Response: `status` (`"OK" | "EXPIRED_OR_404" | "BOT_BLOCKED" | "SSRF_BLOCKED" | "FAILED"`), `final_url` (`AnyHttpUrl | None`), `http_status` (`int | None`), `html_sanitized` (`str | None`).
  - SSRF invariant: `juab-playwright` blocks `juab-core`, `juab-db`, `juab-web`, `juab-playwright`, `localhost`, `*.internal`, `*.local`, `*.localhost`, `*.flycast`, `127.0.0.0/8`, `0.0.0.0/8`, `::1`, `::ffff:*` (IPv6-mapped IPv4), RFC 1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), CGNAT/Tailscale (`100.64.0.0/10`), and `169.254.0.0/16` / `fc00::/7` / `fe80::/10` before navigation, on HTTP redirects, and on browser subresource requests (`context.route("**/*", ...)`).
  - Correlation headers: `juab-core` sends `X-Juab-Trace-Id` and `X-Juab-Job-Id` on every RPC call for PII-free correlated JSON logs.
- **`POST /rpc/extract-form`**:
  - Request: `target_url` (`AnyHttpUrl`), `timeout_ms` (`int`, default `15000`).
  - Response: `status` (`"OK" | "CAPTCHA_PAUSED" | "BOT_BLOCKED" | "SSRF_BLOCKED" | "FAILED"`), `final_url` (`AnyHttpUrl | None`), `fields` (`list[{field_key, label, name, id, type, required, options, is_file_upload}]`). Secret-free DOM schema extraction for `generic_form` (ADR-010); clicks an initial `"Apply"` / `"Apply Now"` CTA at most once with SSRF re-validation.
- **`POST /rpc/submit`**:
  - Request: `job_id`, `ats_platform` (`"greenhouse" | "lever" | "ashby" | "workable" | "wellfound" | "indeed" | "trulyremotework" | "trulyremote" | "myjobmag" | "jobberman" | "generic_form"`), `target_url`, `pdf_path` (`str | None`, validated under `/app/artifacts` in `local` mode), `pdf_bytes_b64` (`str | None`, stateless base64 PDF up to 10 MB for `serverless` mode), `pdf_sha256` (`str | None`, optional constant-time SHA-256 verification), `storage_state_b64` (`str | None`, optional inline base64 Playwright `storage_state` JSON up to 1 MB for authenticated boards in `serverless` mode, redacted from logs and deleted immediately after run), `return_screenshot_inline` (`bool`, default `False`), `screening_answers` (`dict[str, str]`), `auto_submit` (`bool`, default `False`; rejected when `True` for `generic_form`), `approved_sensitive_fields` (`list[str]`, default `[]`; required for any sensitive answer when `auto_submit=True`).
  - Response: `status` (`"SUBMITTED" | "SUBMIT_UNKNOWN" | "READY_TO_SUBMIT" | "PAUSED_QUESTION" | "CAPTCHA_PAUSED" | "BOT_BLOCKED" | "NO_CHANNEL" | "FAILED"`), `missing_question` (`str | None`), `handoff_url` (`str | None`, `juab-web` handoff link `/leads/{job_id}/handoff` configured via `JUAB_HANDOFF_BASE_URL` for manual CAPTCHA, expired `storage_state`, or final review when `auto_submit=False`), `confirmation_screenshot_path` (`str | None`), `confirmation_screenshot_b64` (`str | None`, bounded inline PNG up to 5 MB in `serverless` mode), `confirmation_id` (`str | None`), `redirect_url` (`str | None`, populated when an off-site external ATS or `mailto:` target triggers `NO_CHANNEL`).
  - Crash invariant: Any RPC interrupted by timeout, `502`/`503`, or `SIGTERM` MUST be marked `SUBMIT_UNKNOWN` in PostgreSQL by `juab-core` (never auto-retried; only read-only `/rpc/render` and `/rpc/extract-form` retry once on cold-start `502`/`503`). In `serverless` mode, both `juab-core` and `juab-playwright` fail fast at startup if `JUAB_HANDOFF_BASE_URL` is unset, `playwright_runner` redacts sensitive keys/paths and emits fixed artifact rejection codes, and per-tenant daily/burst cap deferrals transition to `RETRY` without incrementing `retry_count`.

---

## 4. PostgreSQL 16 State Machine & Queue Contracts (`migrations/versions/`)

- **Schema Model**: Single `jobs` table holds both state and lease columns (`lease_expires_at`, `lease_owner`, `retry_count`, `next_retry_at`) plus Milestone 4B HITL/observability columns (`archetype`, `geo_evaluation`, `pdf_path`, `pdf_page_count`, `ats_parse_accuracy`, `approve_sensitive_fields`, `dwell_seconds`, `screening_answers_override`, `missing_question`, `handoff_url`, `confirmation_id`, `reconcile_notes` via `0006_milestone_4b_hitl_fields.py`, plus `ats_platform` and `channel_checked_at` via `0013_channel_resolver_fields.py`); separate tables for `applied_ledger` (written on both `SUBMITTED` and `CONFIRMED`), `email_outbox`, `bounce_suppression`, `spend_ledger`, `tailoring_audits` (per-bullet `TailoredBulletDiff`, `EntailmentAudit`, `rejected_claim_text` for failed/fallback rewrites, `numeric_check_passed`, `retry_count`, and `fallback_to_master` records persisted by `0002_tailoring_artifacts.py` + `0005_tailoring_audit_rejected_claim.py` for `GET /v1/leads/{job_id}/diff` and `observability/summary`), `serper_cache` (`0004_serper_cache.py`, 24-hour TTL cache keyed by SHA-256 of normalized query + locale + page with indexed `expires_at`), and `telegram_interrupt_log` (`0006_milestone_4b_hitl_fields.py`, updated to `local_date` in `0011_global_candidate_profile.py` for durable `CANDIDATE_TIMEZONE` daily interrupt counter; no separate `leases` table to preserve single-transaction atomicity), plus `telegram_ingest_cursors` (`0010_telegram_group_ingestion.py`, per-chat `last_message_id` and `update_offset` for `tier_c` Telegram Bot API ingestion), `telegram_seen_messages` (`0012_telegram_durable_ingestion.py`, `(chat_id, message_id)` replay suppression without dropping unseen lower message IDs), and `telegram_pending_leads` (`0012_telegram_durable_ingestion.py`, durable queue for capped or transiently failed Telegram leads).
- **Queue Claiming**: `SELECT ... FROM jobs WHERE state = ... AND (lease_expires_at IS NULL OR lease_expires_at < NOW()) AND (next_retry_at IS NULL OR next_retry_at <= NOW()) FOR UPDATE SKIP LOCKED LIMIT ...` inside a short ACID transaction setting `lease_expires_at = NOW() + interval`.
- **Advisory Notification**: `LISTEN/NOTIFY` channel `juab_job_events` wakes idle workers without polling storms.
- **Email Outbox Transport (`src/execution/smtp_outbox.py`)**: `create_email_outbox` defaults to `ResendOutbox` (`EMAIL_TRANSPORT=resend`) and provides a temporary, easily disabled `GmailSmtpOutbox` fallback (`EMAIL_TRANSPORT=gmail_smtp`) that reuses `email_outbox` state transitions and IMAP `Message-ID` reconciliation without requiring a Resend domain.
- **21-State Machine & Transition Rules**: `DISCOVERED`, `DEDUPED`, `LIVE_VERIFIED`, `GEO_REVIEW`, `GEO_APPROVED`, `GEO_REJECTED`, `TAILORED`, `VERIFIED`, `AWAITING_APPROVAL`, `NO_CHANNEL`, `PAUSED_QUESTION`, `CAPTCHA_PAUSED`, `SUBMITTING`, `SUBMIT_UNKNOWN`, `SENDING`, `SUBMITTED`, `CONFIRMED`, `RETRY`, `FAILED`, `EXPIRED`, `DUPLICATE_APPLIED`.
  - `NO_CHANNEL`: Entered when neither an ATS playbook nor a recruiter email is found; exits via `POST /v1/leads/{job_id}/channel` $\rightarrow$ `AWAITING_APPROVAL`, `POST /v1/leads/{job_id}/reconcile` (`SUBMITTED` / `CONFIRMED`, recording `channel="manual_external"` in `applied_ledger`), or expires to `EXPIRED` after 7 days.
  - `RETRY`: Entered on transient network/LLM/SMTP errors with exponential backoff (`next_retry_at`); max `3` attempts before transitioning to `FAILED`.
  - `EXPIRED`: Entered when live-URL freshness fails (`404`/closed posting) or `GEO_REVIEW` / `AWAITING_APPROVAL` / `NO_CHANNEL` TTL (`7d`) lapses.
- **Tenant Isolation & Security Contracts**:
  - All `/v1/leads*` and `/v1/resumes*` endpoints require `ClerkBearerAuth` (`get_current_tenant`) and scope reads/writes to `user_id == tenant.user_id`.
  - `user_ats_sessions` RLS (`0018_user_ats_sessions.py`) enforces `user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid` in both `USING` and `WITH CHECK` (matching `0016_postgres_rls_policies.py`).
  - `email_outbox` rows record `user_id = job.user_id`, and `bounce_suppression` lookups are scoped by `(user_id, recipient_email)`.
  - Playwright reservation daily/burst attempt checks execute inside the `pg_advisory_xact_lock(748201)` boundary in `BudgetGovernor.reserve_playwright_serverless`, and the outer `jobs` lock uses `FOR NO KEY UPDATE` (`with_for_update(key_share=True)`).

---

## 5. Observability & Prometheus Metrics (`/metrics`)

- `juab_jobs_state_total{state}` (Gauge) — Pipeline funnel counts across `DISCOVERED` $\rightarrow$ `CONFIRMED`.
- `juab_llm_spend_usd_total{route,stage}` (Counter) — Local vs. cloud token spend tracking (`<= $50/month` Budget Governor).
- `juab_nli_gatekeeper_outcomes_total{verdict}` (Counter) — `ENTAILED`, `EXAGGERATED`, `UNSUPPORTED`, `fallback_to_master`.
- `juab_geo_gate_outcomes_total{verdict}` (Counter) — `GEO_APPROVED`, `GEO_REVIEW`, `GEO_REJECTED`.
- `juab_connector_yield_total{connector,status}` (Counter) — Tier A/B connector health, errors, and unique-lead yield.
- `juab_channel_resolver_outcomes_total{outcome}` (Counter) — Pre-`NO_CHANNEL` `ChannelResolver` outcomes (`resolved_ats`, `resolved_email`, `resolved_generic_form`, `no_channel`, `duplicate_applied`).
- `juab_human_review_dwell_seconds` (Histogram) — HITL review latency (flags `< 10s` rubber-stamping).
