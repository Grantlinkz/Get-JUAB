# Implementation Plan: Milestone 4A — Tier A/B Connectors, Playwright Playbooks & SSRF Hardening

## Goal
Implement Tier A/B job ingestion connectors with health & recall telemetry, Tier B cached Serper search + live-URL freshness verification, the isolated egress-only `juab-playwright` RPC runner (with strict browser-level & host-level SSRF blocklist and deterministic Greenhouse/Lever/Ashby playbooks), and `juab-core` ATS RPC execution + screening guard for **Get JUAB (`get-juab` v1.1)**.

---

## Scope & Deliverables

### 1. Tier A Ingestion, Polite Crawlers & Email-Forwarding Parser (`src/ingestion/`, `src/core/metrics.py`)
- **ATS Public Feed Pollers (`src/ingestion/ats_feeds.py`)**:
  - Async `httpx.AsyncClient` adapters for **Greenhouse** (`boards-api.greenhouse.io`), **Lever** (`api.lever.co`), and **Ashby** (`api.ashbyhq.com`) public JSON/XML feeds.
  - Normalizes postings into `JobSpec` (`source_tier="tier_a"`), resolving `employer_entity` via `src/queue/employer.py` and sanitizing descriptions via `src/intelligence/sanitizer.py`.
- **Polite `robots.txt`-Compliant Crawlers (`src/ingestion/polite_crawlers.py`)**:
  - Adapters for **MyJobMag**, **Jobberman**, and **TrulyRemote** that fetch and enforce `robots.txt` rules (`urllib.robotparser`), honor `Crawl-delay` / bounded per-host rate limits, parse HTML using stdlib `html.parser` (zero unpinned parser dependencies), and delegate JS-heavy pages to `juab-playwright` `POST /rpc/render` when needed.
- **Coordinated Email-Forwarding Ingestion (`src/ingestion/email_ingestion.py`, `src/execution/imap_listener.py`)**:
  - Async MIME / attachment parser for manually forwarded job-lead emails, extracting job URLs, company/role metadata, and sanitized JD text into `JobSpec` (`connector="email_forward"`).
  - Coordinates with existing `src/execution/imap_listener.py` (shared IMAP folder/UID routing) so ATS confirmation replies and forwarded job leads never race or consume each other's messages.
- **Connector Health & Recall Monitor (`src/ingestion/health.py`, `src/core/metrics.py`)**:
  - Adds `juab_connector_yield_total{connector,status}` (`Counter`) in `src/core/metrics.py` and tracks latency, HTTP/parse error rates, consecutive empty-yield alerts, and pre-filter recall telemetry for `ObservabilitySummary.connector_health`.

### 2. Tier B Cached Search & Live-URL Freshness Verifier (`src/ingestion/tier_b_search.py`, `src/ingestion/freshness.py`, `migrations/versions/`)
- **24h TTL Cached Serper Dorks (`src/ingestion/tier_b_search.py`, `migrations/versions/0004_serper_cache.py`)**:
  - Normalizes dork queries + locale/page into a SHA-256 cache key with an indexed `expires_at` column (24-hour TTL) in PostgreSQL (`0004_serper_cache.py`).
  - Checks the 24h cache **before** enforcing `daily_tier_b_throttled` (`$1.10/day`) so `$0.00` cache hits are still served when throttled, while uncached Serper API calls (`SERPER_API_KEY`) are gated by `BudgetGovernor` (`service="serper"`, `stage="tier_b_search"`).
- **Redirect Resolution & Live-URL Freshness (`src/ingestion/freshness.py`)**:
  - Resolves HTTP redirects, detects `404`/`410`/closed-posting markers, and delegates JS-rendered SPAs to `juab-playwright` `POST /rpc/render` when static HTTP checks are inconclusive.
  - Routes `DEDUPED` leads to `LIVE_VERIFIED`, or to `EXPIRED` on `EXPIRED_OR_404` / `SSRF_BLOCKED` and `RETRY` (up to `3` attempts) on `BOT_BLOCKED`.

### 3. Isolated Egress-Only `juab-playwright` Runner & SSRF Hardening (`playwright_runner/`, `docker-compose.yml`)
- **Multi-Layer SSRF Blocklist (`playwright_runner/ssrf.py`, `playwright_runner/server.py`, `docker-compose.yml`)**:
  - Validates initial URLs, resolved DNS IPs, HTTP redirect targets, **and** attaches a Playwright `context.route("**/*", ...)` network interceptor blocking all subresource fetches (`<iframe>`, `fetch()`, XHR, images, CSS) targeting denied hosts or CIDRs:
    - Internal/local hosts: `juab-core`, `juab-db`, `localhost`, `127.0.0.0/8`, `0.0.0.0/8`, `::1`, and IPv6-mapped IPv4 (`::ffff:127.0.0.0/8`, `::ffff:169.254.0.0/16`, etc.)
    - Private/Tailscale/Metadata CIDRs: RFC 1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), CGNAT/Tailscale (`100.64.0.0/10`), link-local / cloud metadata (`169.254.0.0/16`, `169.254.169.254`), and IPv6 ULA/link-local (`fc00::/7`, `fe80::/10`).
  - Updates `docker-compose.yml` to add a shared `./artifacts:/app/artifacts` volume between `juab-core` and `juab-playwright` (for `pdf_path` and `confirmation_screenshot_path`, with path-traversal validation in `server.py`), `expose: ["8100"]`, and a `juab-playwright` `healthcheck`, plus documented `DOCKER-USER` / `iptables` egress firewall rules for `juab_egress_only`.
- **Internal RPC Server (`playwright_runner/server.py`)**:
  - FastAPI internal RPC server (`GET /healthz`, `POST /rpc/render`, `POST /rpc/submit`) strictly matching `.ai/doc-api.md` Section 3 (`ConfigDict(extra="forbid")`), bounded by `asyncio.Semaphore(1)` for the 1.5 GB container RAM cap.
  - Implements bot-block detection (Cloudflare challenge / HTTP 403/429 $\rightarrow$ `BOT_BLOCKED`) and CAPTCHA detection (reCAPTCHA / hCaptcha / Turnstile $\rightarrow$ `CAPTCHA_PAUSED` with Tailscale-only `handoff_url`; never automates CAPTCHAs).
- **Deterministic ATS Playbooks (`playwright_runner/playbooks/`)**:
  - `greenhouse.py`, `lever.py`, and `ashby.py` deterministic playbooks with pre-submit existence checks, JS form validation, resume PDF attachment, low-stakes field filling, missing-question detection (`PAUSED_QUESTION`), and `auto_submit=False` default (`READY_TO_SUBMIT` + `handoff_url`).
- **Container Definition (`playwright_runner/Dockerfile`)**:
  - Non-root isolated Chromium runtime matching `docker-compose.yml` (`juab-playwright`).

### 4. Core ATS RPC Client & Screening Guard (`src/execution/ats_rpc_client.py`, `src/execution/screening_guard.py`)
- **`AtsRpcClient` (`src/execution/ats_rpc_client.py`)**:
  - Async `httpx.AsyncClient` calling `juab-playwright` (`POST /rpc/render`, `POST /rpc/submit`).
  - Enforces crash-recoverable `SUBMITTING` $\rightarrow$ `SUBMIT_UNKNOWN` discipline: commits `SUBMITTING` in PostgreSQL *before* RPC dispatch and routes any timeout, transport error, or `SIGTERM` interruption to `SUBMIT_UNKNOWN` (with `src/queue/reaper.py` recovering expired `SUBMITTING` leases on `SIGKILL` to `SUBMIT_UNKNOWN`).
  - Enforces exact `RPC status -> JobState` mapping against the 21-state machine:
    - `SUBMITTED` (only when `AUTO_SUBMIT=True`) $\rightarrow$ `SUBMITTED` + write `applied_ledger` entry
    - `READY_TO_SUBMIT` (`AUTO_SUBMIT=False` default) $\rightarrow$ `CAPTCHA_PAUSED` (manual-completion handoff with `handoff_url`; no `applied_ledger` write until human reconciliation via `POST /v1/leads/{job_id}/reconcile`)
    - `PAUSED_QUESTION` $\rightarrow$ `PAUSED_QUESTION`
    - `CAPTCHA_PAUSED` $\rightarrow$ `CAPTCHA_PAUSED`
    - `BOT_BLOCKED` $\rightarrow$ `RETRY` (exponential backoff, max `3` attempts $\rightarrow$ `FAILED`)
    - `FAILED` $\rightarrow$ `FAILED`
- **`ScreeningGuard` (`src/execution/screening_guard.py`)**:
  - Merges per-`job_id` ephemeral answers (from `POST /v1/leads/{job_id}/screening-answer` when `persist_to_facts=False`) with `CandidateFacts.custom_screening_answers` and `low_stakes_autofill`.
  - Requires explicit per-job human approval for sensitive fields (`comp`, `visa`, `notice`, `relocation`)—blocking `AUTO_SUBMIT=True` if unapproved—and routes unknown/missing questions to `PAUSED_QUESTION`.

### 5. Mock ATS Doubles, Integration & Chaos Tests (`tests/`)
- **Mock ATS Endpoints (`tests/doubles/mock_ats.py`)**:
  - Local HTTP/HTML mock servers for Greenhouse, Lever, and Ashby replicating JS validation, pre-submit existence checks, CAPTCHA triggers, and Cloudflare block pages.
- **Unit & Integration Tests (`tests/unit/`, `tests/integration/`)**:
  - Unit tests for ATS feed normalization, `robots.txt` polite crawler pacing, MIME forwarded-email parsing & IMAP coordination, Tier B 24h cache (including cache-hit behavior under `tier_b_throttled`) & freshness verifier, SSRF blocklist (`127.0.0.1`, `::ffff:127.0.0.1`, `100.64.0.0/10`, RFC 1918, `169.254.169.254`, `juab-core`, `juab-db`), `ScreeningGuard`, and `AtsRpcClient` state transitions.
  - Integration tests verifying all 3 mock ATS playbooks with `AUTO_SUBMIT=False` and browser-level `context.route` SSRF blocking.
- **Extend Chaos Test (`tests/chaos/test_sigkill_recovery.py`)**:
  - Extend the existing `tests/chaos/test_sigkill_recovery.py` (preserving Milestone 1 mid-DB and mid-Resend tests) with a mid-Playwright-submit `SIGKILL` chaos test verifying `src/queue/reaper.py` routes expired `SUBMITTING` leases to `SUBMIT_UNKNOWN` with zero duplicate `applied_ledger` entries.

### 6. Continuous Doc API, OpenAPI & Progress Tracker Sync
- Keep `.ai/doc-api.md`, `api/openapi/openapi.yaml`, `docs/architecture.md`, and `.ai/progress-tracker.md` synchronized with any schema, metric, RPC, or migration additions (required by CI `openapi-and-doc-api-sync` when touching `playwright_runner/server.py` or `migrations/`).

---

## Verification Plan
1. `ruff format --check .` and `ruff check .`
2. `mypy --strict src playwright_runner benchmarks`
3. `bandit -r src playwright_runner benchmarks -ll` and secured-logging audit
4. `openapi-spec-validator api/openapi/openapi.yaml`
5. `pytest tests/unit tests/integration -v` (with `tests/chaos` where Postgres/process environment is available)

---

## Human-in-the-Loop Checkpoints
1. **Plan Approval**: Confirm this updated Milestone 4A implementation plan before writing Milestone 4A source code.
2. **Calibrated Safety Defaults**: Confirm keeping `AUTO_SUBMIT=False`, strict `juab-playwright` browser + host SSRF egress blocklist (`127.0.0.0/8`, `::1`, `::ffff:*`, `100.64.0.0/10`, RFC 1918, `169.254.0.0/16`, `juab-core`, `juab-db`), and `CAPTCHA_PAUSED` manual handoff (no automated CAPTCHA solving).
3. **Database Migration**: Confirm adding `migrations/versions/0004_serper_cache.py` (non-destructive additive table for Tier B 24h Serper cache).
