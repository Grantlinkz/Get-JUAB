# Architecture Context - Get JUAB (`get-juab` v1.1)

## System Stack & Topology

| Component / Layer | Technology | Role & Operational Characteristics |
| :--- | :--- | :--- |
| **Core Monolith (`juab-core`)** | Python 3.12+ (`FastAPI` + `AsyncIO`) | Single codebase (`768 MB` Docker `mem_limit`) serving Tailscale-bound REST API, `FOR UPDATE SKIP LOCKED` lease workers, reaper, ingestion pollers, tailoring/gatekeeper, WeasyPrint synthesis (`Semaphore(1)`), and Resend/IMAP execution. |
| **Database & Queue (`juab-db`)** | PostgreSQL 16 + `pgvector` + WAL/PITR | Single source of truth (`768 MB` Docker `mem_limit`) for `jobs` (including `lease_expires_at`), `applied_ledger`, `email_outbox`, `spend_ledger`, and `pgvector` ANN embeddings. Continuous encrypted WAL archiving eliminates 24h RPO duplicate-apply risk. |
| **LLM & Embedding Router** | `LiteLLM` + Workstation Ollama (`qwen2.5:14b`) + Cloud APIs | Env-controlled `LLM_ROUTE_MODE=local\|cloud`: `local` routes generator/triage/geo stages (`OLLAMA_MODEL`, `OLLAMA_TAILOR_TIMEOUT_SECONDS=20s`) and embeddings (`OLLAMA_EMBEDDING_MODEL`, `Vector(768)`) to Tailscale Ollama at `$0.00` (deferring outages to `RETRY` without `retry_count` burn); NLI runs locally **only when `OLLAMA_NLI_MODEL` is configured**, otherwise the gatekeeper falls back to `NLI_JUDGE_MODEL` (which may call a cloud provider and require its API key/incur charges). `cloud` routes directly to `CLOUD_MINI_MODEL`/`TAILOR_MODEL`/`NLI_JUDGE_MODEL` and `EMBEDDING_MODEL` (`Vector(1536)`). Dual nullable `pgvector` columns (`description_embedding` + `description_embedding_768`) + lazy backfill keep ADR-001 single-transaction dedup intact without mixing vector spaces. |
| **PDF Synthesis & Parse QA** | `Jinja2` + `WeasyPrint` + `pdfminer.six` + `PyMuPDF` | Single-column embedded-font HTML/CSS rendered to PDF with deterministic page-budget trimming and post-trim ATS parse verification. |
| **Email Infrastructure** | `Resend` API + `IMAP` Listener | Warmed custom subdomain (`apply.yourdomain.com`, SPF/DKIM/DMARC) with deterministic `Idempotency-Key` / `Message-ID`, bounce webhooks, and IMAP reply/confirmation listener. |
| **Isolated Browser (`juab-playwright`)** | Isolated Docker Container (`1.5 GB` RAM cap) | Egress-only Docker network blocking `juab-core`, `juab-db`, `127.0.0.1`, RFC 1918, and `169.254.169.254`. Runs deterministic Greenhouse/Lever/Ashby playbooks (`Semaphore(1)`) and Tier B SPA rendering via internal RPC, plus Tailscale-bound noVNC/CDP handoff for `CAPTCHA_PAUSED`. |
| **Human-in-the-Loop UI (`juab-web`)** | `Next.js` + PII-free Telegram Bot | Tailscale/Cloudflare-Access-protected web dashboard (`384 MB` Docker `mem_limit`) for per-bullet diffs, sensitive-field approval, `SUBMIT_UNKNOWN` reconciliation, and observability charts. |

---

## Production-Grade 5-Layer Backend Architecture

Aligned with `tasks/Production Grade Backend Concepts.pdf`:

### Layer 1: API & Routing
1. **Entry Points (`src/main.py`, `playwright_runner/server.py`)**:
   - `src/main.py`: Bootstraps 12-factor config (`src/core/config.py`), database pool, LiteLLM router, FastAPI REST interface (`src/interfaces/`), AsyncIO lease worker/reaper loops, and `SIGTERM` graceful-drain handler (stops claiming new leases, drains active short tasks up to `30s`, marks uncompleted Playwright RPCs as `SUBMIT_UNKNOWN`).
   - `playwright_runner/server.py`: Isolated internal RPC server for deterministic ATS playbooks.
2. **Endpoints & Routing (`src/interfaces/`)**:
   - Operational probes (`/healthz`, `/ready`, `/metrics`, `/openapi.yaml`, `/docs`) and Tailscale-only admin endpoints (`/v1/leads`, `/v1/leads/{id}/diff`, `/v1/leads/{id}/approve`, `/v1/leads/{id}/geo-review`, `/v1/leads/{id}/reconcile`, `/v1/webhooks/resend`, `/v1/observability/summary`).
3. **Middleware**:
   - Attaches `trace_id` / request IDs, records latency/funnel metrics, sanitizes unexpected exceptions before returning responses, and enforces Tailscale/webhook signature checks.
4. **Input Validation & Sanitization**:
   - Strict Pydantic v2 schemas (`extra="forbid"`) validate all API payloads, scraped `JobSpec` records, `GeoEvaluation`, `EntailmentAudit`, and `CandidateFacts`.
   - XML-delimited first-pass sanitizer strips hidden HTML/zero-width characters from untrusted JDs before LLM processing.
5. **Rate Limiting & Throttling**:
   - Polite `robots.txt`-compliant connector pacing, 24h TTL Serper/Tavily cache, 14-day per-`employer_entity` cooldown, `<= 12/day` human interrupt cap, and Budget Governor throttling of Tier B polling when daily spend caps are reached.
6. **Idempotency**:
   - Deterministic `Idempotency-Key` and `Message-ID` on Resend outbox dispatches, plus IMAP `Message-ID` pre-retry check to surface rare duplicates rather than hiding them.

### Layer 2: Data Persistence & State
7. **Database Migrations (`migrations/versions/`)**:
   - Version-controlled Alembic SQL migrations for `jobs` (including `lease_expires_at`, `lease_owner`, `retry_count`, `next_retry_at`), `applied_ledger`, `email_outbox`, `spend_ledger`, and `pgvector` indices.
8. **Database Transactions (ACID)**:
   - Short claim transactions (`FOR UPDATE SKIP LOCKED`) set `lease_expires_at` and transition states atomically inside PostgreSQL, eliminating dual-write gaps between queue and state.
9. **Connection Pooling**:
   - Shared async `SQLAlchemy` / `asyncpg` connection pool in `juab-core` plus pooled `httpx` clients for ATS feeds and Resend API calls.
10. **Caching**:
    - 24-hour TTL cache for Tier B Serper/Tavily search dorks and precomputed multi-archetype role embeddings (`archetypes.json`).
11. **Pagination & Query Limits**:
    - Cursor/limit-bounded queries on `/v1/leads` and reaper batches to bound memory on the 4 GB RAM VPS.
12. **Resource Identification Strategies**:
    - High-entropy UUIDs/ULIDs for `job_id`, `delivery_id`, and `trace_id`; canonicalized `employer_entity` slugs and `ats_req_id` keys for deduplication.

### Layer 3: Architecture & Scale
13. **Asynchronous Task Queues & Workers (`src/queue/`)**:
    - PostgreSQL `FOR UPDATE SKIP LOCKED` + advisory `LISTEN/NOTIFY` replaces separate Redis/Kafka/Temporal brokers.
14. **Concurrency Control (Deadlocks & Race Conditions)**:
    - Explicit 21-state machine with lease expiry (`lease_expires_at`) and reaper recovery; deterministic lock ordering; zero dual-write event loops; transactional outbox (`SENDING` written before external dispatch).
15. **High Availability & Redundancy**:
    - Crash-recoverable single-tenant design with continuous PostgreSQL WAL archiving (PITR) and post-restore `applied_ledger` reconciliation.
16. **Creational Design Patterns**:
    - Coordinated process-level singletons for structured JSON logger, DB connection pool, Budget Governor, and LiteLLM router initialized in `src/main.py`.

### Layer 4: Security & Identity
17. **Authentication vs. Authorization**:
    - `juab-web` and FastAPI admin API are bound exclusively to Tailscale / Cloudflare Access (zero public internet exposure); Resend bounce webhooks verify cryptographic webhook signatures.
18. **Configuration & Secrets Management**:
    - 12-Factor environment variables (`.env.example` tracked; `.env` gitignored) for API keys, Tailscale Ollama URL, `AUTO_SUBMIT` flag (default `False`), and per-service spend caps.
19. **Data Protection**:
    - TLS for external APIs, isolated egress-only Docker network for `juab-playwright`, client-side encrypted (`AES-256` / `age`) off-host PostgreSQL WAL/PITR backups, and strict PII/secret redaction in logs and Telegram notifications.

### Layer 5: Observability & Quality
20. **Observability (Logging, Metrics, & Tracing)**:
    - Structured JSON logs (`trace_id`, `job_id`, `state`, `stage`), Pipeline Funnel metrics (`DISCOVERED` $\rightarrow$ `CONFIRMED`), Unit Economics (local vs. cloud token spend, cost/stage, cost/confirmed app), Quality & Safety metrics (NLI false-rejection, fallback-to-master, human dwell time), and Connector Health metrics.
21. **Health Checks & Graceful Error Handling**:
    - `/healthz` and `/ready` probes, `SIGTERM` 30s drain handler routing in-flight Playwright RPCs to `SUBMIT_UNKNOWN`, and sanitized client error responses.

---

## Complete 21-State Machine & Three-Layer Dedup

- **States**: `DISCOVERED`, `DEDUPED`, `LIVE_VERIFIED`, `GEO_REVIEW`, `GEO_APPROVED`, `GEO_REJECTED`, `TAILORED`, `VERIFIED`, `AWAITING_APPROVAL`, `NO_CHANNEL`, `PAUSED_QUESTION`, `CAPTCHA_PAUSED`, `SUBMITTING`, `SUBMIT_UNKNOWN`, `SENDING`, `SUBMITTED`, `CONFIRMED`, `RETRY`, `FAILED`, `EXPIRED`, `DUPLICATE_APPLIED`.
- **Three-Layer Dedup**:
  1. **14-day discovery dedup**: canonicalized URL / `ats_req_id` / content hash (`canonical_company_domain + normalized_role_title + ANN > 0.88`; borderline `0.80–0.88` flagged).
  2. **90-day `applied_ledger`**: indefinite per `ats_req_id`, and `email + company + title` key for email channel.
  3. **Agency-repost & cooldown**: calibrated submitted-embedding agency-repost check + 14-day `employer_entity` cooldown (max 1 application per canonical company domain every 14 days).

---

## Repository Folder Structure

```text
get-juab/
├── .github/workflows/ci.yml      # lint-and-typecheck, security-and-logging-audit, OpenAPI/Doc API sync, test-suites
├── api/openapi/openapi.yaml      # OpenAPI 3.1 contract (kept in continuous sync with .ai/doc-api.md)
├── docker-compose.yml            # juab-core, juab-db (WAL-enabled), juab-web, egress-only juab-playwright
├── .env.example                  # API keys, Tailscale Ollama URL, AUTO_SUBMIT, per-service caps
├── pyproject.toml                # Pinned Python 3.12+ dependencies (incl. pdfminer.six, PyMuPDF, WeasyPrint)
├── docs/                         # requirements.md, architecture.md, runbooks.md
├── migrations/versions/          # Alembic SQL migrations (jobs, leases, applied_ledger, outbox, spend)
├── seed/                         # master_resume.json, candidate_facts.json, archetypes.json
├── prompts/                      # Version-pinned XML sanitizer, geo, tailor & cross-family NLI rubrics
├── benchmarks/                   # datasets/ (300-JD geo, 200-JD tailoring), reports/, eval_*.py
├── src/
│   ├── core/                     # Config, Budget Governor, DB/WAL health, Pydantic schemas, LiteLLM router
│   ├── queue/                    # 21-state machine, employer_entity normalizer, lease worker & reaper
│   ├── ingestion/                # Tier A ATS/polite crawlers, MIME email parser, Tier B cached Serper + freshness
│   ├── intelligence/             # 3-layer dedup, pinned embeddings, geo-gate, sanitizer, tailor, dual gatekeeper
│   ├── synthesis/                # Single-column WeasyPrint HTML/CSS + coherence-preserving page-budget loop
│   ├── execution/                # Resend outbox (Idempotency-Key), IMAP/webhook listener, ATS RPC client, screening guard
│   ├── interfaces/               # FastAPI REST API (per-bullet diffs, graceful drain) & PII-free Telegram bot
│   └── main.py                   # FastAPI + worker entrypoint with SIGTERM drain handler
├── playwright_runner/            # Isolated Chromium runtime (egress-only network, SSRF blocklist), server.py, playbooks/
├── web/                          # Next.js per-bullet diff UI, sensitive-field approval & observability dashboard
└── tests/                        # doubles/, unit/, integration/, chaos/
```
