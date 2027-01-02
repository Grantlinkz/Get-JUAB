# Implementation Plan — Clerk Auth, Country Selection, Multi-Tenant Global Users & Frontend BYOK API Keys

- **Status**: Proposed (awaiting user confirmation before implementation)
- **Target Version**: `get-juab` v1.2 (evolves v1.1 single-tenant Tailscale-only architecture; **explicit scope pivot** ahead of the v1.1 deferral gate in `tasks/Get JUAB Implementation Plan.pdf` p. 2 — propose **ADR-011** & **ADR-012**)
- **Primary Goals**:
  1. **Clerk Authentication** (login & register via **Email** or **Google OAuth**) in `juab-web` and cryptographic JWT verification in `juab-core`.
  2. **Country, Timezone & Working Hours Selection** during post-signup onboarding (`/onboarding`) and in account settings (`/settings`).
  3. **Multi-Tenant Global Users** with strict `user_id` isolation across database tables, queue workers, deduplication, `applied_ledger`, resume profiles, Budget Governor, and observability.
  4. **Frontend BYOK (Bring Your Own Key) API Key Vault** allowing `Flexible` tier users to securely upload, verify, rotate, and delete **benchmarked LLM** keys for **OpenAI (`OPENAI_API_KEY`), Anthropic (`ANTHROPIC_API_KEY`), and Google Gemini (`GEMINI_API_KEY`) only**. *(Unbenchmarked providers — e.g., OpenRouter, Groq, DeepSeek, Mistral — are deferred until they pass the `n = 200` adversarial suite. Serper and Resend are excluded from BYOK and remain platform-managed.)*
  5. **Global Multi-Tier Pricing, PPP & Hybrid Regional Billing** (`Free` / `Flexible` $5 BYOK / `Managed` $20) using **Paddle** (Global MoR, best fit for **Nigeria HQ**) + **Paystack / Flutterwave** (Nigeria & Africa local currency rails), with automated monthly FX drift alerts via **both Telegram and email**.

---

## 1. Architectural Shift & Core Invariants

Current state (`v1.1`) is single-tenant, Tailscale-only, and reads candidate location + LLM keys from global environment variables (`src/core/config.py`, `src/core/candidate_profile.py`, `src/core/llm_router.py`). Moving to multi-tenant Clerk auth requires the following non-negotiable invariants:

1. **Backward-Compatible Auth Mode Toggle**:
   - Add `AUTH_MODE: Literal["single_tenant", "clerk"] = "clerk"` (with `"single_tenant"` preserved for local dev/existing unit tests/Tailscale deployments).
   - Backfill existing v1.1 rows to a deterministic legacy tenant UUID during migration so zero data is lost.
2. **Egress-Only `juab-playwright` Preserved (ADR-004)**:
   - `juab-playwright` MUST remain secret-free and isolated. Never forward Clerk JWTs, session cookies, or user LLM API keys to `juab-playwright`.
3. **Zero Plaintext Key Exposure (Write-Only Vault)**:
   - User-uploaded API keys are encrypted at rest with **AES-256-GCM** using a server-only master key (`BYOK_MASTER_KEY`).
   - Keys are **never** returned by any API endpoint after saving (only `masked_preview` such as `sk-...abcd`, validation status, and timestamps).
   - Plaintext keys live only in memory for the duration of a single outbound LiteLLM call and are never written to logs, exceptions, database audit columns, or frontend state.
4. **ADR-002 Cross-Family Dual Gatekeeper & Benchmarked Provider Allowlist Preserved**:
   - Per-user `tailor_model` and `nli_judge_model` must still belong to distinct model families and be selected from the **benchmarked provider/model allowlist** backed by `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` only (preserving the `n = 200` adversarial guarantee in `tasks/Get JUAB Implementation Plan.pdf` p. 1).
   - If a `Flexible` user uploads only one provider (e.g., OpenAI only), the UI blocks tailoring with a clear warning until they add a second provider (Anthropic or Gemini) — **platform NLI fallback is NOT available on the `Flexible` tier**.
5. **Continuous Doc API & OpenAPI Sync**:
   - Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` alongside every endpoint, schema, DB contract, and metric change.
6. **Public vs. Internal Network Boundary Split (Two Listeners Recommended)**:
   - v1.1 mandated Tailscale-only exposure for `juab-web` and FastAPI (`tasks/Get JUAB Implementation Plan.pdf` p. 8). Moving to Clerk + global billing requires **public internet exposure** for `juab-web` (OAuth callbacks, Cloudflare `CF-IPCountry`) and public webhook routes (`/v1/webhooks/clerk`, `/paddle`, `/paystack`, `/flutterwave`, `/resend`).
   - Run **two separate listeners/ports** (or enforce a strict reverse-proxy allowlist + middleware guard): public ingress serves only `/v1/*` authenticated APIs and webhooks, while operational/admin routes (`/metrics`, `/ready`, operator ingest triggers, system health/FX drift admin actions, `juab-db`, and `juab-playwright` RPC) remain bound exclusively to the internal Docker network or Tailscale.
7. **Globally Pinned Embedding Model (`text-embedding-3-small`, 1536 dims)**:
   - Do **not** allow arbitrary per-tenant `embedding_model` overrides. `pgvector` column dimensions, the calibrated pre-filter floor (`> 0.55`), and 3-layer dedup cosine threshold (`> 0.88`) depend on a single pinned embedder across all tenants.
   - **Existing `768`-dim column (`0008_dual_column_embeddings.py`)**: `description_embedding_768` (`Vector(768)` + HNSW indexes) is retained strictly for `single_tenant` / local Ollama fallback (`LLM_ROUTE_MODE=local`). Multi-tenant `archetypes` and `canonical_jobs` use pinned `Vector(1536)` only.
8. **Regional Geo-Gate Calibration Honesty & Per-Tenant `auto_submit` Gate**:
   - The v1.1 `≥ 95%` auto-path geo precision guarantee (`tasks/Get JUAB Implementation Plan.pdf` p. 1, 5–6) is calibrated specifically on the **Nigeria (`UTC+1`)** 300-JD benchmark. Non-`NG` / non-`UTC+1` tenants route borderline geo evaluations to `GEO_REVIEW`.
   - Lock `auto_submit = false` for **all new tenants** (not just non-NG regions) until they pass their own review threshold (mirroring `Implementation Plan.pdf` p. 9's 50-reviewed-apps gate) **and** their region is calibrated.
9. **Playwright Compute Fairness, VPS Sizing & Safe `CAPTCHA_PAUSED` Handoff**:
   - Single-tenant v1.1 allocates `1.5 GB RAM` on a `4 GB / 2 vCPU` VPS (`~1` concurrent Chromium context). Multi-tenant execution requires a **global concurrency semaphore** plus per-tenant fairness — and `PLAYWRIGHT_MAX_CONCURRENCY = 1` will bottleneck quickly once `8–10+` paid users are active (`30–120` runs/day). Scale VPS RAM/CPU before raising `PLAYWRIGHT_MAX_CONCURRENCY > 1` or onboarding large paid cohorts.
   - Never expose a shared live browser/VNC session across tenants for `CAPTCHA_PAUSED`. Use either a short-lived, single-tenant tokenized handoff or screenshot + direct application link manual fallback.

---

## 2. Database Schema & Split Migrations

Split schema evolution into **two migrations** for safer rollback and lower lock risk:
- **`migrations/versions/0014_clerk_multitenancy_and_byok.py`**: Creates new tables (`users`, `user_api_keys`, `pricing_matrix`, `subscriptions`, `billing_webhook_events`, `candidate_facts`, `archetypes`, `canonical_jobs`, `global_hard_bounces`).
- **`migrations/versions/0015_tenant_scope_existing_tables.py`**: Backfills existing v1.1 rows to `DEFAULT_LEGACY_TENANT_ID`, adds `user_id NOT NULL` FKs and composite indexes across existing tables, and updates uniqueness constraints.

### 2.1 New Table: `users` (Tenant Root)

| Column                                           | Type                                               | Notes                                                                                                                          |
| :----------------------------------------------- | :------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------- |
| `user_id`                                      | `UUID` PK                                        | Internal immutable tenant ID                                                                                                   |
| `clerk_user_id`                                | `VARCHAR(128)` UNIQUE NOT NULL                   | Clerk `sub` claim (`user_...`)                                                                                             |
| `email`                                        | `VARCHAR(320)` NOT NULL                          | Synced from Clerk JWT/webhook (redacted in logs)                                                                               |
| `full_name`                                    | `VARCHAR(200)` NULL                              | Display name from Clerk                                                                                                        |
| `avatar_url`                                   | `TEXT` NULL                                      | Profile image URL                                                                                                              |
| `country`                                      | `CHAR(2)` NULL                                   | ISO 3166-1 alpha-2 (set during `/onboarding`)                                                                                |
| `preferred_currency`                           | `CHAR(3)` NOT NULL DEFAULT `'USD'`             | Auto-suggested from `country` (e.g. `NG → NGN`, `GB → GBP`, `US → USD`)                                             |
| `plan`                                         | `VARCHAR(24)` NOT NULL DEFAULT `'free'`        | `'free' \| 'flexible' \| 'managed'` (transactional cache updated strictly inside the same DB transaction as `subscriptions`) |
| `timezone`                                     | `VARCHAR(64)` NOT NULL DEFAULT `'UTC'`         | Validated IANA timezone (`ZoneInfo`)                                                                                         |
| `working_hours`                                | `VARCHAR(16)` NOT NULL DEFAULT `'09:00-18:00'` | `HH:MM-HH:MM` format                                                                                                         |
| `min_timezone_overlap_hours`                   | `DOUBLE PRECISION` NOT NULL DEFAULT `3.0`      | Per-tenant GeoGate threshold                                                                                                   |
| `enabled_niche_boards`                         | `JSONB` NOT NULL DEFAULT `'[]'`                | Regional boards enabled for tenant                                                                                             |
| `visa_sponsorship_required`                    | `BOOLEAN` NOT NULL DEFAULT `true`              | Non-PII GeoGate default                                                                                                        |
| `llm_route_mode` | `VARCHAR(16)` NOT NULL DEFAULT `'cloud'` | `'local' \| 'cloud'` (`'local'` rejected server-side for non-admin tenants) |
| `cloud_mini_model` | `VARCHAR(128)` NULL | Optional per-user override (allowlisted OpenAI/Anthropic/Gemini model IDs only) |
| `tailor_model` | `VARCHAR(128)` NULL | Optional per-user override (allowlisted OpenAI/Anthropic/Gemini model IDs only) |
| `nli_judge_model` | `VARCHAR(128)` NULL | Optional per-user override (allowlisted OpenAI/Anthropic/Gemini model IDs only) |
| `telegram_chat_id` | `VARCHAR(64)` NULL | Optional paired chat ID for PII-free HITL alerts (web-only if `NULL`) |
| `auto_submit` | `BOOLEAN` NOT NULL DEFAULT `false` | Per-tenant safety default (locked `false` until per-tenant review gate is met & region calibrated) |
| `hitl_max_daily_interrupts` | `INTEGER` NOT NULL DEFAULT `12` | Per-tenant cap (`1..50`) |
| `budget_monthly_cap_usd` | `DOUBLE PRECISION` NOT NULL DEFAULT `0.0` | **Plan-derived** per-tenant Budget Governor cap (never defaults to v1.1's global `$49.0` cap; e.g., `free` uses the global free-tier pool, `flexible` caps platform spend near `$0` for non-BYOK tasks, `managed` derives from `amount_paid_usd_equiv`) |
| `budget_daily_soft_usd` | `DOUBLE PRECISION` NOT NULL DEFAULT `0.0` | Plan-derived per-tenant soft throttle |
| `budget_daily_hard_usd` | `DOUBLE PRECISION` NOT NULL DEFAULT `0.0` | Plan-derived per-tenant hard stop |
| `onboarding_completed_at`                      | `TIMESTAMPTZ` NULL                               | `NULL` triggers `/onboarding` redirect                                                                                     |
| `status`                                       | `VARCHAR(24)` NOT NULL DEFAULT `'active'`      | `'active' \| 'suspended' \| 'deleted'`                                                                                         |
| `created_at` / `updated_at` / `deleted_at` | `TIMESTAMPTZ`                                    | Audit timestamps                                                                                                               |

### 2.2 New Table: `user_api_keys` (Encrypted BYOK Vault)

| Column                          | Type                                               | Notes                                                                                                                                           |
| :------------------------------ | :------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------- |
| `key_id`                      | `UUID` PK                                        | Key record ID                                                                                                                                   |
| `user_id`                     | `UUID` FK → `users.user_id` ON DELETE CASCADE | Tenant owner                                                                                                                                    |
| `provider` | `VARCHAR(32)` NOT NULL | **`openai`, `anthropic`, `gemini` only** *(maps to `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`; unbenchmarked providers deferred; Serper & Resend are platform-managed)* |
| `label`                       | `VARCHAR(80)` NOT NULL DEFAULT `''`            | Optional user label                                                                                                                             |
| `key_ciphertext`              | `BYTEA` NOT NULL                                 | AES-256-GCM ciphertext (+ tag)                                                                                                                  |
| `key_nonce`                   | `BYTEA` NOT NULL                                 | Unique 12-byte random nonce per write                                                                                                           |
| `key_version`                 | `INTEGER` NOT NULL DEFAULT `1`                 | Supports master KEK rotation                                                                                                                    |
| `key_fingerprint_last4`       | `VARCHAR(8)` NOT NULL                            | Last 4 chars for UI display only                                                                                                                |
| `is_active`                   | `BOOLEAN` NOT NULL DEFAULT `true`              | Soft disable without deleting                                                                                                                   |
| `validation_status`           | `VARCHAR(24)` NOT NULL DEFAULT `'unverified'`  | `'unverified' \| 'valid' \| 'invalid'`                                                                                                          |
| `last_validation_error`       | `VARCHAR(255)` NULL                              | Sanitized message (never contains key)                                                                                                          |
| `last_validated_at`           | `TIMESTAMPTZ` NULL                               | Last verification check                                                                                                                         |
| `last_used_at`                | `TIMESTAMPTZ` NULL                               | Updated on runtime use                                                                                                                          |
| `created_at` / `updated_at` | `TIMESTAMPTZ`                                    | Audit timestamps                                                                                                                                |

- **Constraint**: `UNIQUE (user_id, provider)` (one active key slot per provider per user in v1.2).

### 2.3 New Billing Tables: `pricing_matrix` & `subscriptions`

**`pricing_matrix`** (single source of truth for global & PPP pricing — never hardcoded in frontend):

| Column                  | Type                                  | Notes                                                                                            |
| :---------------------- | :------------------------------------ | :----------------------------------------------------------------------------------------------- |
| `price_id`            | `UUID` PK                           | Internal price record ID                                                                         |
| `plan`                | `VARCHAR(24)` NOT NULL              | `'flexible' \| 'managed'`                                                                       |
| `currency`            | `CHAR(3)` NOT NULL                  | ISO 4217 (`USD`, `NGN`, `GHS`, `KES`, `ZAR`, `INR`, `BRL`, `EUR`, `GBP`, etc.) |
| `ppp_tier`            | `VARCHAR(16)` NOT NULL              | `'tier_1' \| 'tier_2' \| 'tier_3'`                                                               |
| `gateway`             | `VARCHAR(24)` NOT NULL              | `'paddle' \| 'paystack' \| 'flutterwave'`                                                        |
| `gateway_plan_id`     | `VARCHAR(128)` NOT NULL             | Active provider plan/price ID for **new** signups                                          |
| `base_usd`            | `NUMERIC(10,2)` NOT NULL            | Anchor price (`5.00` for `flexible`, `20.00` for `managed`)                              |
| `ppp_multiplier`      | `NUMERIC(4,2)` NOT NULL             | `1.00` (Tier 1), `0.65` (Tier 2, 35% off), `0.40` (Tier 3, 60% off)                        |
| `active_local_amount` | `NUMERIC(12,2)` NOT NULL            | Rounded current local price charged to new signups                                               |
| `last_fx_rate`        | `NUMERIC(18,6)` NULL                | FX rate at last review/sync                                                                      |
| `is_active`           | `BOOLEAN` NOT NULL DEFAULT `true` | Old plan IDs deactivated for new signups (existing users grandfathered)                          |
| `updated_at`          | `TIMESTAMPTZ` NOT NULL              | Last price update                                                                                |

**`subscriptions`** (normalized across Paddle, Paystack, and Flutterwave):

| Column                                            | Type                                               | Notes                                                           |
| :------------------------------------------------ | :------------------------------------------------- | :-------------------------------------------------------------- |
| `subscription_id`                               | `UUID` PK                                        | Internal subscription record ID                                 |
| `user_id` | `UUID` FK → `users.user_id` ON DELETE SET NULL | Nullable after `user.deleted` so financial/tax/chargeback audit records are retained |
| `plan`                                          | `VARCHAR(24)` NOT NULL                           | `'free' \| 'flexible' \| 'managed'`                             |
| `gateway`                                       | `VARCHAR(24)` NOT NULL                           | `'paddle' \| 'paystack' \| 'flutterwave'`                       |
| `gateway_subscription_id`                       | `VARCHAR(128)` UNIQUE NOT NULL                   | External subscription reference                                 |
| `gateway_customer_id`                           | `VARCHAR(128)` NULL                              | External customer reference                                     |
| `currency`                                      | `CHAR(3)` NOT NULL                               | Actual currency billed                                          |
| `amount_paid_local`                             | `NUMERIC(12,2)` NOT NULL                         | Amount paid in `currency`                                     |
| `amount_paid_usd_equiv`                         | `NUMERIC(10,2)` NOT NULL                         | USD value at payment time (used to scale `Managed` app quota) |
| `billing_country`                               | `CHAR(2)` NULL                                   | Card BIN / payment rail country used for PPP verification       |
| `ip_country`                                    | `CHAR(2)` NULL                                   | `CF-IPCountry` captured at checkout                           |
| `status`                                        | `VARCHAR(24)` NOT NULL                           | `'active' \| 'past_due' \| 'canceled' \| 'expired'`              |
| `daily_playwright_limit`                        | `INTEGER` NOT NULL DEFAULT `0`                 | `0` on `free`, capped on `flexible`/`managed`           |
| `monthly_app_quota`                             | `INTEGER` NULL                                   | `Managed` quota scaled to `amount_paid_usd_equiv`           |
| `current_period_start` / `current_period_end` | `TIMESTAMPTZ`                                    | Billing window                                                  |
| `created_at` / `updated_at`                   | `TIMESTAMPTZ`                                    | Audit timestamps                                                |

**`billing_webhook_events`** (transactional inbox for idempotent webhook processing across Paddle, Paystack, and Flutterwave):

| Column           | Type                      | Notes                                                             |
| :--------------- | :------------------------ | :---------------------------------------------------------------- |
| `event_pk`     | `UUID` PK               | Internal event record ID                                          |
| `gateway`      | `VARCHAR(24)` NOT NULL  | `'paddle' \| 'paystack' \| 'flutterwave' \| 'clerk'`               |
| `event_id`     | `VARCHAR(128)` NOT NULL | Provider event/delivery ID                                        |
| `event_type`   | `VARCHAR(80)` NOT NULL  | e.g., `subscription.updated`, `charge.success`                |
| `processed_at` | `TIMESTAMPTZ` NOT NULL  | Set when handled inside the same DB transaction as state mutation |

- **Constraint**: `UNIQUE (gateway, event_id)` (prevents duplicate or replayed webhook mutations).

### 2.3b New Tenant Ground-Truth Tables: `candidate_facts` & `archetypes`

Replaces single-tenant seed files (`seed/candidate_facts.json` and `seed/archetypes.json`) for multi-tenant execution:

**`candidate_facts`**:

- `user_id UUID PK REFERENCES users(user_id) ON DELETE CASCADE`
- `low_stakes_facts JSONB NOT NULL DEFAULT '{}'` (e.g., stack years, links, city/country, work preferences)
- `sensitive_facts_ciphertext BYTEA NULL` + `sensitive_facts_nonce BYTEA NULL` + `key_version INTEGER NOT NULL DEFAULT 1` (AES-256-GCM encrypted using the same KEK keyring with AAD `f"{user_id}:candidate_facts:v{key_version}"`; stores comp bands, visa/work-auth answers, notice period, relocation)
- `fx_dated_at TIMESTAMPTZ NULL`, `updated_at TIMESTAMPTZ NOT NULL`

**`archetypes`**:

- `archetype_id UUID PK`, `user_id UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE`
- `name VARCHAR(80) NOT NULL`, `description TEXT NOT NULL`
- `embedding VECTOR(1536) NOT NULL` (pinned `text-embedding-3-small`)
- `is_active BOOLEAN NOT NULL DEFAULT true`, `created_at` / `updated_at TIMESTAMPTZ`

### 2.4 Tenant-Scoping Existing Tables (`0015_tenant_scope_existing_tables.py`)

Add `user_id UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE` (after backfilling existing rows to legacy tenant UUID) to:

- `jobs` — add `canonical_job_id UUID NULL REFERENCES canonical_jobs(canonical_job_id)` and composite index `(user_id, state, lease_expires_at, next_retry_at)`
- `applied_ledger` — scope 90-day ledger, `ats_req_id`, and `employer_entity` cooldown per `user_id`
- `email_outbox` — tenant-scoped outbox; keep existing global `UNIQUE (idempotency_key)` and `UNIQUE (message_id)` constraints (`0001_initial_schema.py`) and **include `user_id`** in deterministic key generation so two users applying to the same job never collide
- `bounce_suppression` — replace `UNIQUE (recipient_email)` with `UNIQUE (user_id, recipient_email)` for **per-tenant complaints/unsubscribes only** (see `global_hard_bounces` below for shared domain protection)
- `spend_ledger` — per-tenant daily/monthly spend tracking for Budget Governor
- `tailoring_audits` — add `user_id` for RLS (`UNIQUE (job_id, bullet_id)` remains safe because `job_id` is globally unique UUID)
- `telegram_interrupt_log` — per-tenant daily interrupt cap keyed by `(user_id, local_date)`
- `resume_profiles` — enforce max 5 active slots **per `user_id`**
- `telegram_ingest_cursors`, `telegram_seen_messages`, `telegram_pending_leads` — scope ingestion per `user_id`

**New Shared Global Tables (Intentionally NOT tenant-scoped)**:

- `canonical_jobs` — single global copy of Tier A/B raw sanitized JDs (`canonical_url`, `ats_req_id`, `content_hash`, `company_name`, `role_title`, `raw_description_sanitized`, `description_embedding VECTOR(1536)` pinned to `text-embedding-3-small`, `first_seen_at`, `last_verified_at`). Feeds ingest & embed **once globally**, then fan out lightweight per-tenant `jobs` rows referencing `canonical_job_id` (eliminating `N×` storage and embedding API costs).
- `global_hard_bounces` — `recipient_email VARCHAR(320) PRIMARY KEY`, `bounce_code`, `reason`, `first_bounced_at`. Any SMTP `550 User Unknown` / hard bounce on the shared sending domain suppresses outbound sends **for all tenants**, protecting global deliverability.
- `serper_cache` — stores public, non-PII search results keyed by query hash + 24h TTL to reduce API spend across all users.

### 2.5 Defense-in-Depth Row-Level Security (RLS)

- **Phase 1 (Required)**: Every repository/query method takes an explicit `user_id: UUID` and applies `WHERE user_id = :user_id`.
- **Phase 2 (Hardening)**: Enable PostgreSQL RLS policies on tenant-owned tables using `current_setting('app.current_user_id', true)::uuid`, set via `SET LOCAL app.current_user_id = ...` inside request-scoped DB transactions (workers bypass or set per-job `user_id` explicitly).

---

## 3. Backend Implementation (`src/`)

### 3.1 Configuration (`src/core/config.py`)

Add settings:

- `AUTH_MODE: Literal["single_tenant", "clerk"] = "clerk"`
- `CLERK_ISSUER: str = ""` (e.g., `https://<instance>.clerk.accounts.dev`)
- `CLERK_JWKS_URL: str = ""` (defaults to `{CLERK_ISSUER}/.well-known/jwks.json`)
- `CLERK_AUTHORIZED_PARTIES: str = ""` (comma-separated frontend origins for `azp` validation)
- `CLERK_WEBHOOK_SECRET: str = ""` (Svix signing secret `whsec_...`)
- `BYOK_MASTER_KEY: str = ""` (base64-encoded 32-byte AES-256 key; required in `clerk` mode)
- `BYOK_PREVIOUS_MASTER_KEYS: str = ""` (optional comma-separated `version:base64_key` for rotation; add a CLI re-encryption script to migrate rows and retire old keys)
- `ALLOW_PLATFORM_KEY_FALLBACK: bool = False` (when `False`, tenants must upload their own key for cloud providers)
- `PLATFORM_MONTHLY_BUDGET_CAP_USD: float = 50.0` (global platform spend ceiling; decouple from existing single-tenant `BUDGET_MONTHLY_CAP_USD <= 50.0` validator in `src/core/config.py` so multi-tenant paid growth is not blocked, while individual tenants remain strictly capped by their plan)
- `BYOK_ALLOWED_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "gemini")` (maps strictly to `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` — the benchmarked provider set)
- `DEFAULT_LEGACY_TENANT_ID: str = "00000000-0000-0000-0000-000000000001"`
- `PLAYWRIGHT_MAX_CONCURRENCY: int = 1` (global semaphore matching `4 GB / 2 vCPU` VPS RAM budget; scale VPS before raising)
- **Startup Fail-Fast & `/ready` Probe**: When `AUTH_MODE == "clerk"`, validate at boot that `CLERK_ISSUER` is non-empty and `BYOK_MASTER_KEY` decodes to exactly 32 bytes (do not wait for the first request to fail). Extend `/ready` to verify DB connectivity and JWKS cache readiness.

### 3.2 Encryption Vault (`src/core/crypto.py`)

- Add explicit dependencies to `pyproject.toml`: `PyJWT[crypto]>=2.9.0`, `cryptography>=43.0.0`, `svix>=1.40.0` (or verify HMAC with stdlib `hmac` if avoiding extra dependency; `svix` is Clerk's official verifier).
- Functions:
  - `encrypt_api_key(plaintext: str, *, user_id: UUID, provider: str, master_key: bytes, key_version: int) -> EncryptedKeyBlob`
    - Generates random 12-byte nonce (`os.urandom(12)`).
    - Uses `AESGCM(master_key).encrypt(nonce, plaintext.encode("utf-8"), aad)`.
    - **AAD binding**: `aad = f"{user_id}:{provider}:v{key_version}".encode("utf-8")` prevents cross-tenant or cross-provider ciphertext swapping.
  - `decrypt_api_key(blob: EncryptedKeyBlob, *, user_id: UUID, provider: str, keyring: dict[int, bytes]) -> str`
  - `mask_api_key(plaintext: str) -> str` (returns e.g. `sk-...a9f2`, never exposing prefix beyond standard 2–3 chars + last 4).
  - `validate_key_format(provider: str, plaintext: str) -> None` (rejects empty, whitespace, or suspiciously short strings).
  - `scrub_secret_from_error(message: str, plaintext: str) -> str` (strips any exact plaintext key substring from outbound HTTP/LiteLLM exceptions before persisting `last_validation_error` or emitting logs).

### 3.3 Clerk JWT Verification & Tenant Dependency (`src/core/auth.py`)

- `ClerkJWKSClient`: async HTTP fetch with in-memory TTL cache (e.g., `1h`) + unknown-`kid` refresh (debounced to prevent DoS).
- `AuthenticatedTenant` dataclass: `user_id: UUID`, `clerk_user_id: str`, `email: str`, `country: str | None`, `timezone: str`, `working_hours: str`, `onboarding_completed: bool`.
- `get_current_tenant(request, session)` FastAPI dependency:
  - If `AUTH_MODE == "single_tenant"`: resolves legacy tenant row (or synthetic config tenant in test mode).
  - If `AUTH_MODE == "clerk"`:
    - Extracts `Authorization: Bearer <token>`.
    - Verifies RS256 signature against Clerk JWKS, `exp`, `nbf`, `iss`, and `azp` (if configured).
    - Looks up `users` row by `clerk_user_id == claims["sub"]`.
    - If missing (e.g., webhook slightly delayed on first login), lazily provisions the `users` row idempotently using `INSERT ... ON CONFLICT (clerk_user_id) DO NOTHING`, then re-selects and checks `status` — **never resurrecting a `status = 'deleted'` user** if a stale JWT arrives after `user.deleted`.
    - Rejects `status != 'active'` with HTTP `403`.
    - Binds `user_id` into `structlog.contextvars` for correlated, tenant-aware logs (never logging `email` or raw JWT).

### 3.4 New API Routers (`src/interfaces/`)

- `src/interfaces/me.py`:
  - `GET /v1/me` — returns tenant profile, country, timezone, working hours, onboarding status, and model/budget preferences.
  - `POST /v1/me/onboarding` — validates ISO alpha-2 `country`, IANA `timezone`, `working_hours`, `min_timezone_overlap_hours`, `enabled_niche_boards`; sets `onboarding_completed_at = now()`.
  - `PATCH /v1/me` — updates profile, region, niche boards, model choices (validating ADR-002 cross-family constraint and **allowlisted OpenAI/Anthropic/Gemini model IDs only**; `embedding_model` stays globally pinned; reject `llm_route_mode='local'` for non-admin tenants; keep `auto_submit=false` until per-tenant review gate is met), and budget caps (bounded by plan ceiling).
  - `GET /v1/me/facts` & `PUT /v1/me/facts` — read/update tenant-scoped `candidate_facts` (encrypting sensitive fields at rest; masking/redacting in logs).
  - `GET /v1/me/archetypes` & `PUT /v1/me/archetypes` — manage per-tenant target role archetypes embedded via pinned `text-embedding-3-small`.
- `src/interfaces/api_keys.py`:
  - `GET /v1/api-keys` — lists masked metadata only (`provider`, `label`, `masked_preview`, `is_active`, `validation_status`, `last_validated_at`, `last_used_at`).
  - `PUT /v1/api-keys/{provider}` — encrypts and upserts the LLM provider key; write-only response with metadata, no plaintext.
  - `POST /v1/api-keys/{provider}/verify` — rate-limited per tenant (`e.g., 5/min`); rejects any provider outside `("openai", "anthropic", "gemini")` and **never accepts a user-supplied `base_url`** (SSRF protection). Decrypts in memory and calls a fixed, lightweight provider health endpoint (`<= 10s` timeout; e.g., `GET https://api.openai.com/v1/models`, Anthropic minimal check, Gemini models list). Scrubs key from errors via `scrub_secret_from_error()` and updates `validation_status`.
  - `DELETE /v1/api-keys/{provider}` — deletes key row from `user_api_keys`.
- `src/interfaces/clerk_webhook.py`:
  - `POST /v1/webhooks/clerk` — verifies Svix headers (`svix-id`, `svix-timestamp`, `svix-signature`) against `CLERK_WEBHOOK_SECRET`, deduplicates via `billing_webhook_events` (`gateway='clerk'`).
  - Handles:
    - `user.created`: idempotent upsert into `users`.
    - `user.updated`: syncs email/name/avatar.
    - `user.deleted`: marks `status = 'deleted'`, sets `deleted_at`, deletes `user_api_keys` and `candidate_facts` immediately (and queues purge of tenant data).
- **Rate Limiting, Idempotency & CORS/CSP (Backend Concepts Layer 1)**:
  - Apply per-tenant / per-IP token-bucket rate limits on `POST /v1/api-keys/{provider}/verify`, `POST /v1/billing/checkout`, and all public webhook endpoints.
  - Require `Idempotency-Key` header on `POST /v1/billing/checkout` so double-clicks never spawn duplicate Paddle/Paystack checkout sessions.
  - Configure explicit CORS allowlist (`juab-web` origin only) and CSP frame/script allowances for Clerk and Paddle checkout overlays.

### 3.5 Tenant-Scoped Existing Routers & Handlers

Update every handler in:

- `src/interfaces/leads.py`
- `src/interfaces/resumes.py`
- `src/interfaces/observability.py` (keep global `/metrics` and operator connector health Tailscale/admin-only)
- `src/interfaces/ingest.py` (separate operator global feed triggers from tenant-scoped manual lead submission)
- `src/interfaces/webhooks.py` (existing Resend bounce webhook — resolve `user_id` via `email_outbox.message_id` / verified sending domain before writing `bounce_suppression`)
- `src/interfaces/telegram_bot.py` (pair optional `users.telegram_chat_id` via short-lived token, keeping messages PII-free; keep operator Telegram chat strictly for system/FX drift alerts)

To inject `tenant: AuthenticatedTenant = Depends(get_current_tenant)` and strictly scope all reads, writes, counts, PDF downloads, and state transitions by `tenant.user_id`.

### 3.6 Per-Tenant `CandidateGeoProfile`, `LiteLLMRouter`, `BudgetGovernor` & Workers

- **`src/core/candidate_profile.py`**:
  - Update `resolve_candidate_geo_profile(settings, facts=None, *, user_profile=None)` so per-tenant `country`, `timezone`, `working_hours`, `min_timezone_overlap_hours`, and `visa_sponsorship_required` override global `Settings`.
- **`src/core/llm_router.py`**:
  - Keep `embedding_model` globally pinned (`text-embedding-3-small`, 1536 dims).
  - Extend `_resolve_cloud_api_key(settings, model, tenant_keys=None)` with plan-aware precedence:
    - **`flexible` (BYOK required)**: Use tenant BYOK key from `user_api_keys` (decrypted for the call). Raise sanitized `MissingProviderKeyError(provider)` if missing—never silently fall back to platform keys unless `ALLOW_PLATFORM_KEY_FALLBACK=True`.
    - **`managed` (platform keys included)**: Use platform keys from `Settings` up to the tenant's USD-scaled `monthly_app_quota` and Budget Governor cap (no API key setup required from the user).
    - **`free` (managed-like, hard-capped at `15`/year)**: Use platform keys from `Settings` (same Geo-Eval + Dual Gatekeeper tailoring + ATS PDF pipeline as `managed`, **no BYOK required**), strictly capped at `annual_app_quota = 15` (one-time allowance resetting once every 12 months, not monthly) and protected by a global free-tier Budget Governor ceiling. No `juab-playwright` (`daily_playwright_limit = 0`), no Resend sends (`0`/mo), and read-only `serper_cache` / shared Tier A feeds only.
  - Restrict BYOK providers strictly to **`openai` (`OPENAI_API_KEY`), `anthropic` (`ANTHROPIC_API_KEY`), and `gemini` (`GEMINI_API_KEY`)** with an allowlist of benchmarked model IDs (no unbenchmarked OpenRouter/Groq/DeepSeek/Mistral models in v1.2).
- **`src/core/budget.py`**:
  - Scope all `spend_ledger` aggregations and daily/monthly cap checks by `user_id`.
- **`src/execution/screening_guard.py`**:
  - Load per-tenant `candidate_facts` (decrypting sensitive fields only in memory during form fill/approval) instead of reading the global `seed/candidate_facts.json` file.
- **`src/execution/imap_listener.py`** (platform-managed warmed domain `apply.yourdomain.com`):
  - Send with deterministic per-job `Reply-To` alias (e.g., `apply+<outbox_token>@apply.yourdomain.com`) and explicit candidate display name; correlate inbound replies by (1) `In-Reply-To`/`References` matching `email_outbox.message_id`, falling back to (2) the `<outbox_token>` alias when ATS servers strip threading headers.
  - Route SMTP `550 User Unknown` / hard bounces to **`global_hard_bounces`** (suppressing sends for all tenants), while keeping spam complaints/unsubscribes tenant-scoped in `bounce_suppression`.
- **`src/queue/worker.py`, `src/queue/reaper.py` & `src/worker.py`**:
  - Claim jobs with `FOR UPDATE SKIP LOCKED` across active users (`users.status = 'active'`) using **explicit per-tenant fair scheduling** (e.g., `ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY discovered_at ASC)` plus a max in-flight lease cap per `user_id`) so one heavy user cannot starve others.
  - Size the SQLAlchemy async **connection pool** explicitly across FastAPI public/internal listeners, queue workers, reaper, IMAP listener, and FX cron to stay within PostgreSQL `max_connections`.
  - Gate `juab-playwright` RPC calls behind a global `asyncio.Semaphore(settings.PLAYWRIGHT_MAX_CONCURRENCY)` to respect VPS RAM limits.
  - Preserve `user_id` context inside `reaper.py` on lease expiry recovery, `SUBMIT_UNKNOWN` routing, and dead-letter alerts.
  - Load per-job `user` profile + decrypted `user_api_keys` + `candidate_facts` inside `process_job()`.
  - Ensure `dedup`, `applied_ledger`, `employer_entity` cooldown, `resume_profiles` routing, and `telegram_interrupt_log` all pass `user_id`.

### 3.7 Secured Logging Hardening (`src/core/logging.py`)

Extend `_SENSITIVE_KEY_FRAGMENTS` and `_KEY_PREFIX_RE`:

- Add fragments: `key_ciphertext`, `key_nonce`, `plaintext_key`, `byok`, `master_key`, `svix_signature`, `sensitive_facts_ciphertext`, `sensitive_facts_nonce`.
- Extend prefix regex to match `sk-proj-`, `sk-ant-`, `AIza`, `re_`, `whsec_`.
- Confirm `users.email` is redacted from all logs, traces, and operator alerts.
- **Prometheus Label Cardinality & PII Ban**: Never attach `user_id`, `clerk_user_id`, or `email` as Prometheus metric labels.

---

## 4. Frontend Implementation (`web/`)

### 4.1 Dependencies & Clerk Middleware

- Install `@clerk/nextjs` in `web/package.json`.
- Add env vars to `web/.env.local.example` and `.env.example`:
  - `NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY`
  - `CLERK_SECRET_KEY`
  - `NEXT_PUBLIC_CLERK_SIGN_IN_URL=/sign-in`
  - `NEXT_PUBLIC_CLERK_SIGN_UP_URL=/sign-up`
  - `NEXT_PUBLIC_CLERK_AFTER_SIGN_IN_URL=/`
  - `NEXT_PUBLIC_CLERK_AFTER_SIGN_UP_URL=/onboarding`
- Create `web/src/middleware.ts`:
  - Public routes: `/sign-in(.*)`, `/sign-up(.*)`, `/api/healthz`.
  - Protected routes: `/`, `/leads(.*)`, `/resumes(.*)`, `/observability(.*)`, `/settings(.*)`, `/onboarding(.*)`.
  - Calls `await auth.protect()` for protected routes.

### 4.2 Auth Proxy Update (`web/src/app/api/[...path]/route.ts`)

- Call `const { getToken } = await auth(); const token = await getToken();`.
- If unauthenticated on non-public API paths, return HTTP `401` immediately.
- Attach `Authorization: Bearer ${token}` header on the server-side request to `juab-core`.
- Keep backend URL (`INTERNAL_API_BASE_URL`) and secrets strictly server-side.

### 4.3 New Pages & Components (Dark-Only Tailwind v4 Theme)

Match `.ai/ui-context.md` tokens (`bg-slate-950`, `bg-slate-900/60`, `border-slate-800`, `emerald-400`, `amber-300`, `rose-300`):

1. **`web/src/app/sign-in/[[...sign-in]]/page.tsx`**:
   - Centered dark card hosting `<SignIn />` with Email + Google OAuth enabled and dark Tailwind appearance variables.
2. **`web/src/app/sign-up/[[...sign-up]]/page.tsx`**:
   - Centered dark card hosting `<SignUp />` with Email + Google OAuth enabled and dark Tailwind appearance variables.
3. **`web/src/app/onboarding/page.tsx`**:
   - Step 1: Searchable **Country selector** (ISO 3166-1 alpha-2, e.g. Nigeria `NG`, United States `US`, United Kingdom `GB`, Canada `CA`, Germany `DE`, India `IN`, etc.).
   - Step 2: Auto-suggested **IANA Timezone** & **Working Hours** (`HH:MM-HH:MM`) + minimum overlap slider (`0–8h`).
   - Step 3: Regional **Niche Boards** toggle (e.g., `jobberman`/`myjobmag` auto-suggested for `NG`).
   - Step 4 (Optional shortcut): Link to add your first AI API key (OpenAI / Anthropic / Gemini) or skip to dashboard.
   - Submits `POST /v1/me/onboarding` → redirects to `/`.
4. **`web/src/app/settings/page.tsx`**:
   - **Tab 1 — Profile, Region & Screening Facts**: Country, timezone, working hours, overlap hours, enabled niche boards, visa sponsorship default, and tenant `candidate_facts` editor (low-stakes + sensitive fields).
   - **Tab 2 — API Keys (BYOK)**:
     - Provider cards: **OpenAI, Anthropic, Google Gemini** *(the benchmarked v1.2 key set: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`; other providers deferred until benchmarked; Serper search & Resend email are platform-managed)*.
     - Each card shows status pill (`Not Set` / `Unverified` / `Valid` / `Invalid`), masked fingerprint (`sk-...a9f2`), password-type input to save/replace, **Verify** button, and **Delete** button.
     - Clear **ADR-002 Cross-Family Status Banner** indicating whether the user's configured keys cover 2 distinct model families for tailoring + NLI verification.
   - **Tab 3 — Models & Budget**: Per-user `tailor_model`, `nli_judge_model`, monthly/daily budget caps, plus read-only badge indicating embeddings are globally pinned (`text-embedding-3-small`).
   - **Tab 4 — Plan & Billing**: Current tier, PPP currency, remaining `monthly_app_quota` / `daily_playwright_limit`, upgrade/manage checkout.
5. **Layout & Navigation (`web/src/app/layout.tsx` & `web/src/components/CandidateTimezoneBadge.tsx`)**:
   - Wrap root layout in `<ClerkProvider appearance={...}>`.
   - Add **Settings** (`/settings`) nav link and Clerk `<UserButton />`.
   - Update `CandidateTimezoneBadge` to fetch `GET /v1/me` and display `<COUNTRY> · <IANA_TIMEZONE>` (falling back to `/healthz` in `single_tenant` mode).
   - Add an `OnboardingGuard` check in the app shell (or Server Component layout) redirecting users with `onboarding_completed_at === null` to `/onboarding`.

---

## 5. Multi-Tier Pricing, PPP, Billing & Hybrid Regional Router

> **Auth vs. Billing Split:** Because **Nigeria is the HQ** for now, **Clerk** is used for **Authentication only** (`email` + `Google OAuth` + JWT verification). Billing runs through a **Hybrid Regional Router** so Nigerian/African users can pay reliably in local currency without FX card declines while global users get seamless multi-currency checkout and tax compliance.

### 5.1 Recommended 3-Tier Pricing Structure

| Tier               | Base Price (`USD`) | API Keys (BYOK)                                                                               | Limits & Features                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| :----------------- | :------------------- | :-------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Free**     | **$0**         | **Not required** — platform API keys included                                          | • Behaves like **Managed**, hard-capped at **`15` leads/apps once per year (exact max — resets every 12 months, not monthly)**• `1` resume profile• Geo-Eval, Dual Gatekeeper tailoring & ATS PDF synthesis (downloadable for manual apply / `NO_CHANNEL`)• **No** `juab-playwright` auto-fill (`daily_playwright_limit = 0`)• **No** platform Resend sends (`0`/mo) & read-only `serper_cache` / shared Tier A feeds only |
| **Flexible** | **$5/mo**      | **Required (BYOK LLM keys)** — user brings own OpenAI / Anthropic / Gemini / etc. keys | • Up to `5` resume profiles• Unlimited Tier A/B discovery + Geo-Gate• Dual Gatekeeper tailoring + ATS PDF synthesis• Up to `12` HITL reviews/day + capped `juab-playwright` ATS playbooks• Platform-managed Serper cache & email outbox (rate-limited, bounce-guarded)                                                                                                                                                                                      |
| **Managed**  | **$20/mo**     | **Not required** — platform API keys included                                          | • Everything in **Flexible**, zero API key setup• Managed LLM tailoring, GeoEval & cross-family NLI• Managed Serper search + sending domain• Budget Governor enforced (`<= $0.10/app`); monthly tailored-app quota scales dynamically to `amount_paid_usd_equiv`                                                                                                                                                                                         |

- **Cost Guardrail (Playwright Compute):** Keep `juab-playwright` execution **strictly gated behind paid tiers (`Flexible` & `Managed`)**, guarded by the global `PLAYWRIGHT_MAX_CONCURRENCY` semaphore, and capped via per-user `daily_playwright_limit` enforced server-side before dispatching `/rpc/submit`. Keep `Flexible` Tier 3 limits conservative so Chromium RAM/CPU stays margin-positive on `$2.00/mo` net revenue (scale VPS beyond `4 GB / 2 vCPU` once concurrent paid demand grows).
- **Email Deliverability & Reputation Isolation (Platform-Managed Resend):**
  - Both `Flexible` and `Managed` send through the platform warmed domain (`apply.yourdomain.com`) using tenant-tagged `email_outbox` aliases and IMAP reply correlation (`Free` has `0` Resend sends/mo).
  - Enforce a **per-tenant bounce/complaint circuit breaker** so one abusive or misconfigured tenant cannot degrade GlockApps inbox placement for everyone else.
- **Free-Tier Cost & Abuse Guardrails:**
  - At `~$0.14–$0.16` all-in cost/app (`≤ $0.10` tailoring + Geo-Eval + NLI + embeddings), a fully utilized Free account costs up to **`~$2.10–$2.40`** in platform LLM spend (may be used in a single month; only resets once per year).
  - Enforce: exact hard cap of `15` leads/apps per 12-month cycle (does **not** reset monthly), Clerk verified email required (block disposable domains **plus email canonicalization** stripping Gmail dots/`+tags` for free-quota tracking + per-IP signup throttle), **global monthly free-tier Budget Governor pool** (gracefully pauses new free-tier LLM jobs when exhausted rather than blowing the VPS/LLM bill), and strict `0` Playwright / `0` Resend / `0` live Serper queries on `free`.

### 5.2 Hybrid Regional Router (Global + Local) — HQ: Nigeria

| Region                                      | Provider                                                                                       | Currencies / Rails                                                           | Why Chosen                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| :------------------------------------------ | :--------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Global (US, UK, EU, CA, AU, etc.)** | **Paddle** *(Merchant of Record — **recommended** over Stripe & Lemon Squeezy)* | `USD`, `EUR`, `GBP`, `CAD`, `AUD`, etc. (cards, PayPal, Apple Pay) | Direct **Stripe** is not natively available to Nigerian-domiciled entities (requires forming a US/UK entity via Stripe Atlas first). **Paddle** works globally as a Merchant of Record—handling **VAT/GST/sales tax compliance**, invoicing, and local currency display automatically. *(Lemon Squeezy is a secondary MoR alternative, now owned by Stripe; verify Nigeria payout support before choosing it. Direct Stripe remains a future option only if a US/UK entity is formed.)* |
| **Local (Nigeria & Africa)**          | **Paystack** *(primary)* / **Flutterwave** *(secondary)*                       | `NGN`, `GHS`, `KES`, `ZAR` (local debit cards, bank transfers, USSD) | Eliminates international FX card declines common with Nigerian debit cards and naturally enforces local banking rails for PPP pricing.                                                                                                                                                                                                                                                                                                                                                                       |

- All webhooks deduplicate via `billing_webhook_events` (`(gateway, event_id) UNIQUE`) and normalize into `subscriptions` (updating `users.plan` inside the **same DB transaction**); FastAPI routes check `plan` (`free` / `flexible` / `managed`) and quotas (`monthly_app_quota`, `daily_playwright_limit`).

### 5.3 Three Simple PPP Tiers

| PPP Tier                       | Discount          | `ppp_multiplier` | Example Countries                                                             |
| :----------------------------- | :---------------- | :----------------- | :---------------------------------------------------------------------------- |
| **Tier 1 — Full Price** | `0%` off        | `1.00`           | US, UK, Canada, Western/Northern Europe, Australia, NZ, Singapore, UAE, Japan |
| **Tier 2 — Mid-Income** | **35% off** | `0.65`           | Brazil, Mexico, Poland, South Africa, Turkey, Malaysia, Eastern Europe        |
| **Tier 3 — Emerging**   | **60% off** | `0.40`           | Nigeria, Ghana, Kenya, India, Pakistan, Philippines, Bangladesh, Egypt        |

- Any unlisted country defaults conservatively to **`1.00`** until reviewed.
- `target_local = round_nicely(base_usd * ppp_multiplier * fx_rate)` (e.g., round `NGN` to nearest `₦500`, `INR` to nearest `₹50`, `BRL` to nearest `R$5`).
- Launch with **Global `USD`** + top 1–3 priority emerging markets (starting with `NGN`) and add currencies as traffic grows.

### 5.4 Verify Who Qualifies (Don't Trust Only the Dropdown)

During onboarding, the user selects their `country` for job matching & timezone (`GeoGate`). That dropdown alone MUST NOT unlock a 35% or 60% discount. Checkout verifies eligibility using **3 signals**:

1. **IP Country**: Free via Cloudflare's `CF-IPCountry` header (no extra API required).
2. **Card BIN / Payment Rail Country** *(strongest signal)*:
   - Local **Paystack / Flutterwave** bank transfer or local card naturally proves local banking access.
   - **Paddle** returns the payment method / billing country in checkout & webhook payloads.
3. **Onboarding Country**: The country declared by the user during `/onboarding`.

**Enforcement Rule (`PPP / Region Switching` Defense):**

- Grant the PPP price **only when the payment method / billing country matches the discounted tier** (and IP country is not clearly in Tier 1).
- On a mismatch, fall back cleanly to the standard **USD** price rather than blocking checkout (so legitimate expats/travelers can still subscribe).
- The frontend never sends the final price or discount—the backend resolves `price_id` / `active_local_amount` strictly from `pricing_matrix`.

### 5.5 FX Volatility Strategy & Managed Tier Quota Shortcut

- **Apply full PPP discounts freely to `Flexible` ($5 BYOK):** Users bring their own API keys, so platform AI cost is `$0.00`.
- **Protect `Managed` ($20) margins against USD API costs:** OpenAI/Anthropic always bill in **USD**. To avoid losing money during sharp local FX swings (e.g., `NGN`, `ARS`, `TRY`) — **including after Tier 3 PPP discounts**:
  - **Primary safeguard (All-In Quota Scaling Formula):** Store `amount_paid_usd_equiv` on `subscriptions` at every payment/renewal, and compute `monthly_app_quota` using **all-in** cost per app (not tailoring alone):
    ```text
    monthly_app_quota = floor(
      max(0, amount_paid_usd_equiv - payment_fees_usd - infra_floor_usd)
      / all_in_cost_per_app_usd
    )
    ```

    where `all_in_cost_per_app_usd` includes tailoring (`≤ $0.10`) **plus** Geo-Eval, cross-family NLI, pinned embeddings, and Serper/Resend share (e.g., `~$0.14–$0.16/app` using the v1.1 cost model in `tasks/Get JUAB Implementation Plan.pdf` p. 7). On Tier 3 (`$8.00` paid), after fees (`~$0.40`) and infra floor (`~$1.60`), `$6.00 / $0.15 = 40` tailored apps/mo — margin-positive by construction.
  - **Periodic sync:** Periodically re-align local prices to the target USD floor on renewal if a currency depreciates significantly.

### 5.6 Monthly FX Drift Check (Telegram + Email Alerts)

Implement a lightweight scheduled task (`src/billing/fx_drift.py`) running **once per month** inside `juab-core`:

1. Fetch live FX rates from a free endpoint (e.g., `open.er-api.com` or `frankfurter.app`).
2. For each active row in `pricing_matrix`, compute:
   - `target_local = round_nicely(base_usd * ppp_multiplier * fx_rate)`
   - `drift_pct = (active_local_amount - target_local) / target_local`
3. If `abs(drift_pct) < 0.15` (within `±15%`), do nothing.
4. If `abs(drift_pct) >= 0.15`, **do NOT silently auto-overwrite prices**—emit a structured JSON log and send an operator alert via **BOTH**:
   - **Telegram alert** (using existing PII-free Telegram bot), e.g.:
     `FX drift: NGN flexible is ₦3,200 (~$1.85 vs $2.00 target, -7.5%).` / `Suggested: ₦3,500`
   - **Email alert** (via existing Resend/SMTP outbox to `OPERATOR_ALERT_EMAIL`).
5. **Grandfather existing subscribers:** When the operator approves a price update, create/activate a new `gateway_plan_id` + `active_local_amount` in `pricing_matrix` for **new signups only**; existing subscribers keep their current rate until renewal (or 30-day advance notice).

---

## 6. API Contract & Documentation Updates

Endpoints to document in both `.ai/doc-api.md` and `api/openapi/openapi.yaml`:

- `GET /v1/me` (includes `plan`, `preferred_currency`, `monthly_app_quota`, `daily_playwright_limit`)
- `PATCH /v1/me`
- `POST /v1/me/onboarding`
- `GET /v1/me/facts` & `PUT /v1/me/facts` *(tenant-scoped `candidate_facts`)*
- `GET /v1/me/archetypes` & `PUT /v1/me/archetypes` *(pinned 1536-dim role vectors)*
- `GET /v1/api-keys` *(required for `Flexible` BYOK tier)*
- `PUT /v1/api-keys/{provider}`
- `POST /v1/api-keys/{provider}/verify` *(rate-limited)*
- `DELETE /v1/api-keys/{provider}`
- `GET /v1/billing/plans` *(resolves eligible PPP tier, currency & active prices using verified signals)*
- `POST /v1/billing/checkout` *(rate-limited; creates Paddle or Paystack/Flutterwave checkout session server-side)*
- `GET /v1/billing/subscription` *(current user's normalized subscription status & remaining quotas)*
- `POST /v1/webhooks/clerk` *(idempotent via `billing_webhook_events`)*
- `POST /v1/webhooks/paddle` *(signature-verified MoR webhook; idempotent)*
- `POST /v1/webhooks/paystack` *(HMAC `x-paystack-signature` verified webhook; idempotent)*
- `POST /v1/webhooks/flutterwave` *(optional `verif-hash` verified webhook; idempotent)*
- `POST /v1/webhooks/resend` *(existing bounce webhook updated for tenant lookup & bounce circuit breaker)*
- Security scheme `ClerkBearerAuth` (`http` / `bearer` / `JWT`) applied to all `/v1/*` routes except webhooks and health probes.
- Keep `/metrics` and operator ingest/admin routes restricted to Tailscale / internal Docker network.
- Add **ADR-011** (Clerk Auth + AES-256-GCM BYOK Vault) and **ADR-012** (Hybrid Regional Billing Router: Paddle + Paystack/Flutterwave with PPP Verification & FX Drift Alerts) to `.ai/progress-tracker.md`.

---

## 7. Phased Rollout Plan (`v1.2a` Isolation First → `v1.2b` Billing Second)

Ship **Auth + Multi-Tenancy + BYOK (`v1.2a`)** and verify cross-tenant isolation & Playwright throughput **before** activating real payments across Paddle, Paystack, and Flutterwave (**`v1.2b`**):

| Phase | Track | Scope | Key Deliverables |
| :--- | :--- | :--- | :--- |
| **Phase 1: Schema & Crypto Vault** | `v1.2a` | DB + Encryption | Split migrations `0014_clerk_multitenancy_and_byok.py` (new tables incl. `canonical_jobs`, `global_hard_bounces`) and `0015_tenant_scope_existing_tables.py` (backfill + tenant-scope existing tables), `src/core/crypto.py` (incl. `scrub_secret_from_error` + rotation CLI), `src/core/logging.py` redaction updates, startup fail-fast validation, unit tests for AES-256-GCM + AAD tamper detection. |
| **Phase 2: Backend Auth & Profile/Keys APIs** | `v1.2a` | Auth + REST | `src/core/auth.py` (JWKS + `get_current_tenant` with deleted-user guard), `src/interfaces/me.py` (incl. facts/archetypes, admin-only `local` guard), `src/interfaces/api_keys.py` (OpenAI/Anthropic/Gemini only, no custom `base_url`, rate-limited verify), `src/interfaces/clerk_webhook.py`, `src/main.py` two-listener/boundary split, OpenAPI & `.ai/doc-api.md` sync. |
| **Phase 3: Multi-Tenant Pipeline & BYOK Routing** | `v1.2a` | Isolation + Workers | Tenant-scope `leads`, `resumes`, `observability`, `ingest`, `webhooks`, `telegram_bot`, `imap_listener` (alias correlation + `global_hard_bounces`), `screening_guard`, `dedup`, `budget` (global vs. plan-derived caps), `candidate_profile`, `llm_router` (pinned 1536-dim embeddings, benchmarked 3-provider allowlist), `reaper`, and `worker` (SQL fair claiming + Playwright global semaphore + pool sizing). Include `user_id` in `email_outbox` idempotency keys. Cross-tenant isolation tests. |
| **Phase 4: Frontend Clerk UI, Onboarding & Settings** | `v1.2a` | `juab-web` | `@clerk/nextjs`, `middleware.ts`, `/sign-in`, `/sign-up`, `/onboarding`, `/settings` (Profile & Region, BYOK API Keys for OpenAI/Anthropic/Gemini, Models & Budget). Verify `v1.2a` end-to-end before turning on billing. |
| **Phase 5: Billing Router, PPP & FX Drift Alerts** | `v1.2b` | Payments + FX | `src/billing/pricing.py` (3-tier PPP resolver + 3-signal verification), `src/billing/router.py` (Paddle global + Paystack/Flutterwave local, `Idempotency-Key` on checkout), `src/billing/fx_drift.py` (monthly FX drift check → **Telegram + email**), billing webhooks (`subscriptions` retained on `user.deleted`), quota scaling for `Managed`, and Settings Tab 4 (Plan & Billing). |
| **Phase 6: Verification, Security Audit & Docs** | `v1.2b` | QA & Release Gate | Full `ruff`, `mypy --strict`, `bandit`, `pytest`, cross-tenant IDOR, PPP spoof, FX drift, & key-leakage tests, Prometheus PII label audit, `.ai/progress-tracker.md`, ADR-011 & ADR-012 updates. |

---

## 8. Verification & Test Matrix

- **Unit Tests**:
  - `tests/unit/test_crypto_vault.py`: encrypt/decrypt round-trip, unique nonce, AAD mismatch fails closed (wrong `user_id` or `provider`), key rotation with `BYOK_PREVIOUS_MASTER_KEYS`, masking format, `scrub_secret_from_error()` strips plaintext key substrings.
  - `tests/unit/test_clerk_auth.py`: valid JWT, expired JWT, wrong `iss`, wrong `azp`, missing token, unknown `kid` JWKS refresh, lazy user provisioning, **stale JWT does not resurrect `status='deleted'` user**, suspended/deleted user returns `403`, startup fail-fast on invalid `BYOK_MASTER_KEY`.
  - `tests/unit/test_api_keys_api.py`: write-only responses (plaintext never returned), **unbenchmarked providers rejected (`openrouter`/`groq`/`deepseek`/`mistral` → `422`)**, custom `base_url` rejected, verify endpoint mocks (valid/401/timeout), rate limit (`429`), delete removes row.
  - `tests/unit/test_me_onboarding.py`: ISO country validation, invalid IANA timezone rejected, working hours start >= end rejected, ADR-002 same-family model override rejected, **non-admin `llm_route_mode='local'` rejected**, `auto_submit` locked `false` for **all new tenants** until review gate is met.
  - `tests/unit/test_pricing_and_ppp.py`: Tier 1 (`1.00`), Tier 2 (`0.65` — 35% off), Tier 3 (`0.40` — 60% off), unlisted defaults to `1.00`, nice rounding (`NGN`/`INR`/`BRL`), 3-signal PPP mismatch falls back to standard USD, `Idempotency-Key` deduplicates checkout retries, `Managed` all-in quota formula (`fees` + `infra_floor` + `all_in_cost_per_app`), `free` tier uses platform keys with exact `15` leads/apps per 12-month cap (does not reset monthly), Gmail dot/`+tag` canonicalization prevents duplicate free-tier quota abuse, and blocks `juab-playwright`, Resend sends, and live Serper queries, and paid tiers cap `daily_playwright_limit`.
  - `tests/unit/test_fx_drift.py`: drift `< 15%` emits zero alerts; drift `>= 15%` triggers **both** Telegram and email alerts without mutating `active_local_amount`.
- **Integration / Isolation Tests**:
  - **Cross-Tenant IDOR Suite**: User A cannot read/approve/reject/download PDF for User B's `job_id`, cannot list/edit/delete User B's `resume_profiles`, `candidate_facts`, `archetypes`, or `user_api_keys`, and User A's `spend_ledger` / `applied_ledger` / `employer_entity` cooldown never leak into or block User B.
  - **Queue Fairness & Concurrency**: Heavy user queueing 100 jobs does not starve another tenant's job; Playwright RPC respects `PLAYWRIGHT_MAX_CONCURRENCY`; two users applying to the same job produce distinct `email_outbox` `idempotency_key`/`message_id` values.
  - **Shared Fan-Out & Bounce Safety**: Tier A feed ingested once into `canonical_jobs` embeds once globally across multiple tenant `jobs` rows; a hard bounce (`550 User Unknown`) inserts into `global_hard_bounces` and blocks sends from all tenants.
  - **Webhook Security & Idempotency**: invalid Svix/Paddle/Paystack/Flutterwave signatures rejected (`401`); replayed `event_id` is ignored via `billing_webhook_events`; `user.deleted` immediately purges `user_api_keys` and `candidate_facts` while **retaining anonymized `subscriptions` audit rows (`user_id = NULL`)**; spoofed checkout price rejected (backend resolves from `pricing_matrix`).
- **Logging & Metrics Audit**:
  - Verify `structlog` redacts `sk-proj-...`, `sk-ant-...`, `AIza...`, `re_...`, `whsec_...`, raw JWTs, and user emails.
  - Verify Prometheus `/metrics` exposes **zero** `user_id`, `clerk_user_id`, or `email` labels.
- **Quality Gates**:
  - `ruff format --check .`
  - `ruff check .`
  - `mypy --strict src benchmarks` (include `playwright_runner` if strict-typed)
  - `bandit -r src benchmarks -ll`
  - `pytest`
  - `cd web && npm run lint && npm run build`

---

## 9. Confirmed Design Decisions (Pre-Implementation Lock)

1. **ADR-002 Single-Provider Case (`Flexible` BYOK)** *(Confirmed)*: Platform NLI fallback is **NOT** available on `Flexible`; users must add keys for two distinct model families (from `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`) before tailoring runs.
2. **Playwright Daily Caps & `Managed` Quota Constants** *(Confirmed — Option B scale-to-zero target)*:
   - See companion plan [`prompt/serverless-playwright-option-b.md`](serverless-playwright-option-b.md) for the serverless scale-to-zero architecture (Fly.io Machines recommended; Cloud Run alternative).
   - **Option B daily caps** (when `PLAYWRIGHT_RPC_MODE=serverless`, plus `max 3 submits / 10 min` burst cap): `Free = 0/day`, `Flexible Tier 3 = 8/day`, `Flexible Tier 1–2 = 15/day`, `Managed = 20/day` (still bounded by `monthly_app_quota`). *While running on the single `4 GB` VPS (`PLAYWRIGHT_RPC_MODE=local`), keep conservative caps (`3/day` Tier 3, `5/day` Tier 1–2, `12/day` Managed).*
   - **`Managed` all-in quota formula constants:** `payment_fees_usd = 0.40`, `infra_floor_usd = 1.60`, `all_in_cost_per_app_usd = 0.15` (so Tier 3 `$8.00` = `floor(($8.00 - $0.40 - $1.60) / $0.15) = 40` tailored apps/mo).
3. **Platform Bounce / Complaint Circuit Breaker Thresholds** *(Confirmed — Best Industry Default)*:
   - On the shared `apply.yourdomain.com` domain, auto-pause outbound email sending **for the offending tenant only** (and alert the operator) when over a rolling **7-day window** (minimum **`10` sends** to avoid freezing on a single typo):
     - **Hard bounce rate `> 5%`** *OR*
     - **Spam complaint rate `> 0.1%`** (industry Gmail/Yahoo deliverability threshold).
4. **`CAPTCHA_PAUSED` Handoff Model** *(Confirmed)*: **Screenshot + direct ATS link manual completion** (safest for multi-tenant isolation in v1.2; zero shared live browser/VNC exposure).
5. **Public Hosting vs. Tailscale Admin Split** *(Confirmed)*: **Cloudflare (`CF-IPCountry` + TLS)** fronts `juab-web` and public webhooks, with a **two-listener private/Tailscale split** keeping admin/metrics routes, `juab-db`, and `juab-playwright` RPC private.
6. **PostgreSQL RLS Timing** *(Confirmed)*: Start with **application-layer `WHERE user_id = ...` in Phase 3**, then add **PostgreSQL RLS policies in a dedicated hardening migration** right after.
7. **Operator Alert Email (`OPERATOR_ALERT_EMAIL`)** *(Env Var)*: Configured via `OPERATOR_ALERT_EMAIL` in `.env` at deploy time for monthly FX drift alerts alongside Telegram.
