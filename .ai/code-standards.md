# Code Standards - Get JUAB (`get-juab` v1.1)

## General Principles

- **Modular-Monolith Discipline**: Keep all core pipeline logic (`ingestion`, `queue`, `intelligence`, `synthesis`, `execution`, `interfaces`) inside a single Python 3.12+ codebase (`src/`) backed by PostgreSQL 16 + `pgvector`. Only `playwright_runner/` runs as an isolated container due to its browser crash domain and egress-only SSRF boundary.
- **No Dual-Write Queues**: Never split queue and state across Redis/Kafka and PostgreSQL. Claim work using short PostgreSQL `FOR UPDATE SKIP LOCKED` transactions with `lease_expires_at` and a reaper loop.
- **Crash-Recoverable External Side Effects**: Write `SENDING` (with deterministic `Idempotency-Key` / `Message-ID`) or `SUBMITTING` in PostgreSQL *before* calling Resend or `juab-playwright`. On `SIGTERM` or RPC interruption, route uncertain Playwright submissions to `SUBMIT_UNKNOWN` and check IMAP for `Message-ID` before email retries.

---

## Python 3.12+ & Code Quality Standards

- **Runtime Target**: Python 3.12+ (`FastAPI` + `AsyncIO`).
- **Linter, Formatter & Typechecker**:
  - Formatter: `ruff format --check .`
  - Linter: `ruff check .`
  - Typechecker: `mypy --strict src playwright_runner benchmarks`
  - Security SAST: `bandit -r src playwright_runner benchmarks -ll`
- **Asynchronous I/O Discipline**:
  - All DB, HTTP, IMAP, and RPC calls MUST be non-blocking `async def` functions (`asyncpg`, `httpx.AsyncClient`). Never block the event loop with synchronous `requests` or `time.sleep`.
  - Keep `src/main.py` `SIGTERM` graceful-drain bounded to `<= 30s`.
- **Strict Schema Validation**:
  - Validate all external inputs, LLM structured outputs (`GeoEvaluation`, `EntailmentAudit`), and RPC payloads with Pydantic v2 (`ConfigDict(extra="forbid")`).

---

## Domain & Pipeline Invariants

1. **Three-Layer Deduplication & Cooldown (`src/intelligence/`, `src/queue/`)**:
   - Normalize `employer_entity` across ATS slugs and direct domains.
   - Enforce (1) 14-day discovery dedup (canonicalized URL / `ats_req_id` / content hash; ANN `> 0.88`), (2) 90-day `applied_ledger` (indefinite per `ats_req_id`, `email+company+title` for email), and (3) submitted-embedding agency-repost check + 14-day `employer_entity` cooldown.
2. **Calibrated Geo & Timezone Gate (`src/intelligence/`)**:
   - Multi-archetype pre-filter floor `> 0.55` (`text-embedding-3-small` `Vector(1536)` in `cloud` mode; `ollama/nomic-embed-text` `Vector(768)` in `local` mode, routed to separate `pgvector` columns with lazy backfill and no runtime cross-space fallback so cosine thresholds and `> 0.88` ANN dedup remain consistent).
   - `GeoEvaluation` (via `CLOUD_MINI_MODEL` in `cloud` mode or `OLLAMA_MODEL` in `local` mode) outputs `authorization_verdict`, `timezone_overlap_hours`, `evidence_span`, `confidence_method`, `calibrated_score`.
   - Route `calibrated_score < 0.85` or `timezone_overlap_hours < 3.0` to `GEO_REVIEW` (never silent discard).
3. **XML-Delimited Prompt Sanitization & Dual Gatekeeper (`src/intelligence/`)**:
   - Strip hidden HTML/zero-width characters and wrap all untrusted fields (JD, company, title, URL, forwarded email body) in `<untrusted_job_description>...</untrusted_job_description>`.
   - Rewrite-constrained generator selects immutable `master_resume.json` bullet IDs only.
   - **Dual Gatekeeper**: Cross-family NLI judge (`ENTAILED`, `EXAGGERATED`, `UNSUPPORTED`) + deterministic arithmetically aware numeric-consistency validator (`output <= source`). Max `2` retries before falling back to unedited `master_resume.json` bullets. `NLI_JUDGE_MODEL` (cloud or `ollama/...`) and `OLLAMA_NLI_MODEL` must belong to a distinct underlying model family from `TAILOR_MODEL` and `OLLAMA_MODEL` (ADR-002); cloud NLI remains recommended over local 7B–14B NLI when single-GPU VRAM model-swap thrashing or subtle scope-inflation precision is a concern.
4. **Deterministic WeasyPrint Synthesis & Fit Loop (`src/synthesis/`)**:
   - Render single-column embedded-font HTML/CSS via `WeasyPrint`.
   - Deterministically trim lowest-relevance bullets until cleanly `1–2` pages while preserving `>= 2` bullets per recent role.
   - Verify `>= 95%` field-level parse accuracy via `pdfminer.six` and `PyMuPDF`.
5. **Budget Governor & HITL Ergonomics (`src/core/`, `src/interfaces/`)**:
   - Enforce `<= $50/month` total spend (`~$17/mo` fixed VPS + Serper/Resend/domain, leaving `~$33/mo` variable LLM budget; `<= $0.10/app` tailoring).
   - Daily variable LLM soft-throttle at `$1.10/day` (automatically throttles Tier B polling); hard-stop at `$1.60/day` or `$49.00/month` (pauses non-essential cloud LLM calls and alerts via Telegram).
   - Env-controlled `LLM_ROUTE_MODE=local|cloud` (default `cloud`): `local` routes generator/triage/geo LLM stages and embeddings to Tailscale Ollama (`OLLAMA_TIMEOUT_SECONDS=3.0` for triage, `OLLAMA_TAILOR_TIMEOUT_SECONDS=20.0` for `geo_eval`/tailoring) with no cloud fallback (deferring outages to `RETRY` without burning `retry_count`); NLI runs locally **only when `OLLAMA_NLI_MODEL` is set**, otherwise `DualGatekeeper` uses `NLI_JUDGE_MODEL` (which may call a cloud provider and require its API key/incur charges). `cloud` skips Ollama (`0ms` wait). Workers claim with `lease_seconds=180` and release non-submit leases cleanly on `SIGTERM` cancellation.
   - Cap daily human interrupts at `<= 12/day` (archetype similarity `> 0.72` pre-approval gate) and default `AUTO_SUBMIT=False`.
   - **Phase 3 Selective Fast-Path Autonomy (`AUTO_SUBMIT=True` Opt-In, Day 22+)**: Permitted only after `>= 50` human-reviewed apps with `0` gate escapes, `0` duplicate sends, and `>= 5%` recruiter reply rate (or positive A/B uplift); auto-submits only leads with `calibrated_score >= 0.96`, `>= 4.0h` UTC+1 overlap, `100% ENTAILED` NLI audit, `0` numeric edits, and `0` sensitive/novel screening questions.
6. **4 GB VPS Concurrency Discipline (`src/main.py`, `playwright_runner/`)**:
   - Bound concurrent Playwright browser contexts (`asyncio.Semaphore(1)`) and concurrent WeasyPrint PDF renders (`asyncio.Semaphore(1)`) to prevent OOM kills alongside `juab-db` and `juab-web`.

---

## Secured Logging Invariants

- Use structured JSON logging (`structlog` or JSON `logging` formatter) with `trace_id`, `job_id`, `state`, and `stage`.
- Never use `print()` in `src/` or `playwright_runner/`.
- Never log API keys, Resend/IMAP/Telegram tokens, database DSNs, `Authorization` headers, candidate PII (email, phone, salary bands), or raw `master_resume.json` / `candidate_facts.json` payloads.

---

## Git Commit Standards

- **Git Commit Frequency**: Commit code as you build. Every working session or phase must contain **at least two git commits**.
- **Conventional Commit Patterns**: All git commit messages must strictly adhere to the following prefixes:
  - `feat:` for new features 
  - `fix:` for bug fixes
  - `refactor:` for code refactoring
  - `docs:` for documentation updates
  - `tests:` for tests addition and modification
  - `chore:` for maintenance tasks and environment setup
