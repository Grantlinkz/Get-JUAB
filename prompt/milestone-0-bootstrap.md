# Implementation Plan: Milestone 0 — Benchmarks, Fixtures & Infrastructure Bootstrap

## Goal
Establish the foundational fixtures, benchmark datasets, 12-factor configuration, Docker topology, core Pydantic v2 contracts, structured JSON logging, and CI-verified test scaffolding for **Get JUAB (`get-juab` v1.1)**, unlocking Milestone 1 (PostgreSQL queue, 21-state machine, and Resend outbox).

## Scope & Deliverables

### 1. Project & Infrastructure Bootstrap (Verify & Align Existing Scaffolding)
- **`pyproject.toml`**: Verify Python 3.12+ project metadata, pinned runtime dependencies (`fastapi`, `pydantic>=2.0`, `pydantic-settings`, `sqlalchemy`, `asyncpg`, `alembic`, `httpx`, `structlog`, `prometheus-client`, `pdfminer.six`, `pymupdf`, `weasyprint`, `litellm`, `pyyaml`) and dev/audit dependencies (`pytest`, `pytest-asyncio`, `ruff`, `mypy`, `bandit`, `pip-audit`, `openapi-spec-validator`), with `pydantic.mypy` strict plugin enabled.
- **`.env.example`**: Verify 12-factor environment template (`DATABASE_URL`, `OLLAMA_TAILSCALE_URL`, `OLLAMA_MODEL`, `OLLAMA_TIMEOUT_SECONDS`, `EMBEDDING_MODEL`, `AUTO_SUBMIT=false`, `DRAIN_TIMEOUT_SECONDS`, `BUDGET_MONTHLY_CAP_USD=49.00`, `BUDGET_DAILY_SOFT_USD=1.10`, `BUDGET_DAILY_HARD_USD=1.60`, `TAILORING_COST_CAP_PER_APP_USD=0.10`, `GEO_MIN_CONFIDENCE`, `GEO_MIN_UTC1_OVERLAP_HOURS`, `PREFILTER_ARCHETYPE_FLOOR`, `EMPLOYER_COOLDOWN_DAYS`, `RESEND_*`, `IMAP_*`, `SERPER_API_KEY`, `TELEGRAM_*`, `TAILSCALE_BIND_HOST`).
- **`docker-compose.yml` & `.gitignore`**:
  - `juab-db` (`pgvector/pgvector:pg16`, `768m` mem limit, WAL archiving enabled for PITR; ensure `wal_archive/` is in `.gitignore`, create `./wal_archive` and set PostgreSQL ownership `mkdir -p ./wal_archive && chown 999:999 ./wal_archive` on a fresh Linux host before first `docker compose up`, and document off-host encrypted base-backup + WAL/PITR sync in `docs/runbooks.md`).
  - `juab-core` (`768m` mem limit, Tailscale-bound admin API, internal bridge to `juab-db` & `juab-playwright`).
  - `juab-web` (`384m` mem limit, Tailscale-bound Next.js UI).
  - `juab-playwright` (`1536m` mem limit, `juab_playwright_bridge` + `juab_egress_only` networks; note: Docker `bridge` alone does not block RFC1918/loopback/metadata IPs—container firewall rules and `server.py` pre-navigation SSRF checks will enforce `127.0.0.0/8`, RFC1918, and `169.254.0.0/16` blocking in Milestone 4A; on a fresh Linux host before first `docker compose up`, provision `./artifacts` so it is writable by `pwuser`, e.g., `mkdir -p ./artifacts && chown 1000:1000 ./artifacts` or matching `pwuser` UID/GID).
  - Note: `Dockerfile.core`, `web/Dockerfile`, and `playwright_runner/Dockerfile` are deferred to Milestones 1/4A/4B; Milestone 0 validates `docker compose config`.
- **`docs/`**: Verify `docs/requirements.md`, `docs/architecture.md`, and `docs/runbooks.md` are aligned with `.ai/` and `tasks/Get JUAB Implementation Plan.pdf` (including off-host WAL/PITR sync).

### 2. Candidate Seed Fixtures (`seed/`)
- **`seed/master_resume.json`**: Synthetic, PII-free Nigeria (`UTC+1`) software engineer master resume with immutable atomic `bullet_id`s, structured ground-truth `metrics` and `skills`, role metadata, and `>= 2` bullets per recent role (supporting Milestone 3 page-budget trimming).
- **`seed/candidate_facts.json`**: Low-stakes auto-fill facts and human-gated sensitive fields: `work_authorization_by_country`, `visa_sponsorship_required`, `desired_salary_range` (FX-dated USD/NGN bands), `notice_period`, `willingness_to_relocate`, and `years_of_experience_per_technology`.
- **`seed/archetypes.json`**: Target role archetypes (e.g., Backend/Distributed Systems, AI/ML Platform, Full-Stack Python/TypeScript) for multi-archetype pre-filtering (`> 0.55` floor, `> 0.72` pre-approval relevance gate).

### 3. Benchmark Datasets & Validation (`benchmarks/`)
- **`benchmarks/datasets/geo_300.jsonl`**: 300-JD geo/timezone benchmark dataset stratified across **4 strata** (`explicit_lockout`, `implicit_legal_tax`, `silent_ambiguous`, `eligible`) with dual-annotator labels and inter-annotator Cohen's $\kappa$ report (Milestone 0 uses synthetic seed labels to validate the $\kappa$ pipeline; real human adjudication is required prior to Milestone 3 calibration).
- **`benchmarks/datasets/tailoring_dev_150.jsonl` & `benchmarks/datasets/tailoring_holdout_50.jsonl`**: 200-JD adversarial tailoring set (150 dev + 50 strictly held-out) testing prompt injection, metric inflation, unsupported skill traps, and clean rewrites. *(Note: Prior to the Milestone 2 acceptance gate, expand the strictly held-out suite to $n = 200$ to satisfy the $\le 1.5\%$ 95% statistical upper bound at 0 observed failures.)*
- **`benchmarks/validate_datasets.py`**: Deterministic schema & 4-stratum validator computing per-stratum Cohen's $\kappa$ and verifying zero overlap between dev and held-out sets.

### 4. Core Contracts, Secured Logging & OpenAPI Sync (`src/core/`, `api/openapi/`)
- **`src/core/config.py`**: Pydantic `BaseSettings` declaring **all** environment variables from `.env.example` with CI-safe defaults (compatible with `mypy --strict` + `pydantic.mypy` when `.env` is absent), enforcing calibrated defaults (`AUTO_SUBMIT=False`, `GEO_MIN_CONFIDENCE=0.85`, `GEO_MIN_UTC1_OVERLAP_HOURS=3.0`, `HITL_MAX_DAILY_INTERRUPTS=12`, `BUDGET_MONTHLY_CAP_USD=49.00`).
- **`src/core/logging.py`**: Structured JSON logger (`structlog`) with `trace_id`/`job_id`/`state`/`stage` context, runtime redaction of secrets/tokens/DSNs/PII, and compliance with the `ci.yml` static secured-logging regex (never pass `api_key=`, `password=`, `secret=`, `token=`, `authorization=`, `dsn=`, `master_resume=`, or `candidate_facts=` as logger kwargs in `src/`).
- **`src/core/schemas/`**: Strict Pydantic v2 (`ConfigDict(extra="forbid")`) models for `JobSpec` (21-state enum), `GeoEvaluation`, `EntailmentAudit`, `TailoredBulletDiff`, `AppliedLedgerEntry`, `EmailOutboxRecord`, `SpendLedgerEntry`, `ObservabilitySummary`, operational/Layer-5 schemas (`HealthResponse`, `ReadyResponse`, `ErrorResponse`), and seed/benchmark schemas.
- **`api/openapi/openapi.yaml` & `.ai/doc-api.md`**: Initial OpenAPI `3.1.0` contract covering all 15 endpoints and schemas, synchronized with `.ai/doc-api.md`.

### 5. Verification & Quality Gates
- Unit tests in `tests/unit/` validating:
  - `Settings` loading from defaults and `.env.example` keys.
  - All Pydantic v2 schemas (`extra="forbid"`, 21-state enum, `GeoEvaluation`/`EntailmentAudit` invariants, operational health/error schemas).
  - Secured JSON logging redaction (no secrets, tokens, DSNs, or PII emitted; zero `print()`).
  - Seed fixture integrity (`master_resume.json` `>= 2` bullets per recent role, `candidate_facts.json` required screening fields, `archetypes.json`).
  - Benchmark dataset 4-stratum validation, held-out isolation, and Cohen's $\kappa$ calculation.
- Full CI gate verification: `ruff format --check src benchmarks tests`, `ruff check src benchmarks tests`, `mypy --strict src benchmarks`, `bandit -r src benchmarks -ll`, `pip-audit`, `openapi-spec-validator` (`3.1.x`), `ci.yml` static secured-logging check, `docker compose config`, and `pytest tests/unit`.

## Human-in-the-Loop Checkpoints
1. Confirm the Milestone 0 plan and scope before implementation.
2. Confirm whether `seed/master_resume.json` and `seed/candidate_facts.json` should use a synthetic, PII-free Nigeria (`UTC+1`) software engineer profile (recommended for git safety) or custom role/compensation parameters.
3. Note: Live VPS + Tailscale + Ollama provisioning is an external infra step; this repo deliverable prepares `docker-compose.yml`, `.env.example`, and local/CI verification.
