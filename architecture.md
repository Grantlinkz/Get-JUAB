# System Architecture — Get JUAB (`get-juab` v1.1)

**Get JUAB** is a crash-recoverable, single-tenant, modular-monolith platform designed to run within a **4 GB RAM / 2 vCPU VPS** (`<= $50/month` total operating cost) for a software engineer based in Nigeria (`UTC+1`).

---

## End-to-End Pipeline

```text
1. INGESTION & FRESHNESS
   ├── Tier A: Greenhouse / Lever / Ashby public feeds, polite crawlers (Jobberman, MyJobMag, TrulyRemote),
   │           and Email-Forwarding Inbox (MIME/attachment parser)
   └── Tier B: 24h-cached Serper/Tavily dorks -> redirect resolution -> live-URL freshness check
                                        │
                                        ▼
2. POSTGRESQL 16 QUEUE, 3-LAYER DEDUP & GEO-GATE
   ├── Single-transaction queue: FOR UPDATE SKIP LOCKED + lease_expires_at + reaper
   ├── 3-Layer Dedup: 14-day discovery dedup, 90-day applied_ledger, agency-repost ANN + 14-day cooldown
   └── Pre-filter (> 0.55) -> Cloud GeoEvaluation (>= 0.85, >= 3.0h UTC+1 overlap -> GEO_APPROVED; else GEO_REVIEW)
                                        │
                                        ▼
3. PROMPT-HARDENED TAILORING & DUAL GATEKEEPER
   ├── XML Sanitizer: strips hidden HTML/zero-width chars, wraps JD in <untrusted_job_description>
   ├── Rewrite-constrained generator anchored to immutable master_resume.json bullet IDs (prompts/tailor_v1.txt)
   └── Dual Gatekeeper: Cross-family NLI judge + numeric validator (output <= source; max 2 retries -> master fallback)
                                        │
                                        ▼
4. DETERMINISTIC WEASYPRINT SYNTHESIS
   └── Single-column HTML/CSS -> WeasyPrint PDF (Semaphore(1)) -> page-budget trim (1-2 pages, >= 2 recent bullets)
       -> post-trim ATS parse check (>= 95% accuracy via pdfminer.six & PyMuPDF)
                                        │
                                        ▼
5. VOLUME-CAPPED HITL & STATEFUL EXECUTION
   ├── Tailscale-only Next.js diff/approval UI (juab-web) + PII-free Telegram bot (<= 12 interrupts/day)
   ├── Channel A: Isolated egress-only juab-playwright (Greenhouse/Lever/Ashby) -> CAPTCHA_PAUSED / SUBMIT_UNKNOWN
   └── Channel B: Resend outbox (Idempotency-Key / Message-ID) + IMAP confirmation listener -> CONFIRMED
```

---

## Container Topology & Resource Budget

Defined in [`docker-compose.yml`](docker-compose.yml):

| Container | Stack | Memory Cap | Network Exposure | Role |
| :--- | :--- | :--- | :--- | :--- |
| **`juab-db`** | PostgreSQL 16 + `pgvector` | `1536 MB` | `juab_internal` (internal only) | Single source of truth for jobs, leases, `applied_ledger`, `email_outbox`, `spend_ledger`, `user_ats_sessions` (AES-256-GCM), embeddings, and continuous WAL archiving. |
| **`juab-core`** | Python 3.12+ (`FastAPI` + `AsyncIO`) | `768 MB` | `juab_internal`, `juab_playwright_bridge`, `juab_core_egress`, Tailscale-bound `:8000` | Modular monolith serving REST API, webhooks, observability, and `<= 30s` `SIGTERM` drain handler. |
| **`juab-worker`** | Python 3.12+ (`AsyncIO` worker) | `1024 MB` | `juab_internal`, `juab_playwright_bridge`, `juab_core_egress` | Queue workers/reaper, ingestion, geo-gate, tailoring/NLI, WeasyPrint (`Semaphore(1)`), Playwright RPC (`Semaphore(PLAYWRIGHT_MAX_CONCURRENCY)`), and Resend/IMAP execution. |
| **`juab-web`** | `Next.js` | `384 MB` | `juab_internal`, Tailscale-bound `:3000` | Per-bullet diff review, sensitive screening-question approval, `SUBMIT_UNKNOWN` reconciliation, and observability dashboard. |
| **`juab-playwright`** *(profile: `local-playwright`)* | Isolated Chromium (`Playwright`) | `1536 MB` (local) / Fly.io `2048 MB` | `juab_playwright_bridge` + `juab_egress_only` (`:8100`) | Hardened zero-secret browser runtime (`cap_drop: ALL`, `no-new-privileges:true`) blocked from reaching `juab-core`, `juab-db`, localhost, `.flycast`, RFC 1918, and cloud metadata IPs. Runs ATS playbooks (`Semaphore(1)`), Tier B SPA rendering, and ephemeral inline `storage_state_b64` sessions (`0600` temp file deleted in `finally:`). |

- **Workstation Ollama**: `qwen2.5:14b` reachable over Tailscale for low-cost triage/sanitization, with automatic `> 3s` timeout failover to cloud-mini models via `LiteLLM`.

---

## 5-Layer Backend Architecture

### Layer 1: API & Routing
- **Entrypoints**: [`src/main.py`](src/main.py) bootstraps 12-factor config ([`src/core/config.py`](src/core/config.py)), DB pool, FastAPI routes ([`src/interfaces/`](src/interfaces/)), drain coordinator, and a `<= 30s` `SIGTERM` graceful-drain handler (queue workers and the lease reaper run in separate worker processes or maintenance tasks). [`playwright_runner/server.py`](playwright_runner/server.py) serves internal RPC calls for ATS playbooks.
- **Validation & Sanitization**: Strict Pydantic v2 models (`ConfigDict(extra="forbid")`) validate all API payloads, LLM outputs (`GeoEvaluation`, `EntailmentAudit`), and RPC contracts. Untrusted JD fields are sanitized and XML-delimited before any LLM call.
- **Rate Limiting & Idempotency**: Polite `robots.txt` pacing, 24h Serper/Tavily cache, 14-day `employer_entity` cooldown, `<= 12/day` human interrupt cap, Budget Governor daily/monthly hard stops, and deterministic `Idempotency-Key` / `Message-ID` on email dispatches.

### Layer 2: Data Persistence & State
- **Single-Transaction Queue**: PostgreSQL `FOR UPDATE SKIP LOCKED` claims work and sets `lease_expires_at` atomically in the same transaction as state updates—eliminating dual-write drift between queue and database.
- **Migrations**: Versioned Alembic migrations in [`migrations/versions/`](migrations/versions/) manage `jobs`, `applied_ledger`, `email_outbox`, `spend_ledger`, `tailoring_audits`, `serper_cache`, and `pgvector` indices.
- **PITR & Backups**: `juab-db` enables `wal_level=replica` and `archive_mode=on` for continuous WAL archiving and post-restore `applied_ledger` reconciliation.

### Layer 3: Architecture & Scale
- **21-State Machine** ([`src/queue/state_machine.py`](src/queue/state_machine.py)):
  `DISCOVERED` → `DEDUPED` → `LIVE_VERIFIED` → `GEO_REVIEW` / `GEO_APPROVED` / `GEO_REJECTED` → `TAILORED` → `VERIFIED` → `AWAITING_APPROVAL` → `NO_CHANNEL` / `PAUSED_QUESTION` / `CAPTCHA_PAUSED` → `SUBMITTING` / `SUBMIT_UNKNOWN` / `SENDING` → `SUBMITTED` → `CONFIRMED` (plus `RETRY`, `FAILED`, `EXPIRED`, `DUPLICATE_APPLIED`).
- **Crash-Safe External Side Effects**:
  - Writes `SENDING` (before Resend dispatch) or `SUBMITTING` (before Playwright RPC) to PostgreSQL first.
  - On `SIGTERM` or RPC interruption, uncertain Playwright submissions transition to `SUBMIT_UNKNOWN` for human reconciliation; email retries check IMAP for `Message-ID` first.
- **Three-Layer Deduplication** ([`src/intelligence/dedup.py`](src/intelligence/dedup.py)):
  1. **14-day discovery dedup**: canonicalized URL, `ats_req_id`, content hash, and `pgvector` ANN (`> 0.88`).
  2. **90-day `applied_ledger`**: indefinite per `ats_req_id`, and `email + company + title` for email applications.
  3. **Agency-repost & cooldown**: submitted-embedding similarity check plus a 14-day `employer_entity` cooldown.

### Layer 4: Security & Identity
- **Network & Access**: `juab-core` admin endpoints and `juab-web` bind exclusively to `TAILSCALE_BIND_HOST` (default `127.0.0.1`). Resend webhooks verify cryptographic signatures.
- **Egress-Only Browser**: `juab-playwright` runs with `cap_drop: ALL`, `no-new-privileges:true`, and an SSRF blocklist preventing access to internal containers, loopback, RFC 1918 ranges, and `169.254.169.254`.
- **No CAPTCHA Bypass**: CAPTCHAs route directly to `CAPTCHA_PAUSED` for manual human completion.
- **Secured Logging**: Structured JSON logging (`structlog`) with `trace_id`, `job_id`, `state`, and `stage`; API keys, tokens, DSNs, `Authorization` headers, candidate PII, and raw `master_resume.json` / `candidate_facts.json` payloads are redacted.

### Layer 5: Observability & Quality
- **Metrics & Probes**: `/healthz`, `/ready`, `/metrics` (Prometheus funnel, unit economics, NLI gatekeeper outcomes, connector health), and `/v1/observability/summary`.
- **Benchmarks**: Reproducible evaluation suites in [`benchmarks/`](benchmarks/) covering Geo calibration (300 JDs), adversarial tailoring/Dual Gatekeeper (200 cases), and post-trim ATS PDF parsing.

---

## Authoritative References

- [`.ai/architecture.md`](.ai/architecture.md) — Detailed architectural specification & component contracts
- [`scalability.md`](scalability.md) — Staged capacity guide and upgrade triggers (`1` → `500,000+` users)
- [`.ai/doc-api.md`](.ai/doc-api.md) & [`api/openapi/openapi.yaml`](api/openapi/openapi.yaml) — REST, RPC, and state/outbox contracts
- [`.ai/security.md`](.ai/security.md) — Threat model, SSRF controls, and logging redaction rules
- [`docs/runbooks.md`](docs/runbooks.md) — Operational and incident-recovery procedures
