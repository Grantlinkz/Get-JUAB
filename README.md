# Get JUAB (`get-juab` v1.1)

**Get JUAB** is a crash-recoverable, single-tenant, modular-monolith job discovery and application execution platform built for a software engineer based in Nigeria (`UTC+1`).

It automates high-signal role discovery across Tier A public ATS feeds and Tier B cached search indexers, filters geographical and timezone eligibility with calibrated confidence, tailors resume bullets without hallucinating skills or inflating metrics, synthesizes ATS-tested single-column PDFs, and executes stateful off-platform submissions via deterministic Playwright ATS playbooks or warmed custom-domain transactional email—while capping daily human interrupts at `<= 12/day` and total operating spend at `<= $50/month`.

---

## Key Capabilities

- **Tier A & B Ingestion + Health Monitoring**: Polls Greenhouse, Lever, and Ashby public feeds, `robots.txt`-compliant crawlers (MyJobMag, Jobberman, TrulyRemote), an email-forwarding inbox, and 24h-cached Serper/Tavily search dorks with live-URL freshness verification.
- **Crash-Recoverable PostgreSQL 16 Queue**: Uses `FOR UPDATE SKIP LOCKED` with `lease_expires_at` and a reaper loop inside PostgreSQL 16 (`pgvector` + WAL/PITR)—no separate Redis/Kafka/Temporal broker.
- **3-Layer Deduplication & Cooldown**: Enforces 14-day discovery dedup (canonical URL, `ats_req_id`, content hash, `pgvector` ANN `> 0.88`), a 90-day `applied_ledger`, and an agency-repost check with a 14-day `employer_entity` cooldown.
- **Calibrated Geo & Timezone Gate**: Multi-archetype embedding pre-filter (`> 0.55`) followed by cloud `GeoEvaluation` (`calibrated_score >= 0.85` and `>= 3.0h` `UTC+1` overlap → `GEO_APPROVED`; uncertain → `GEO_REVIEW`).
- **Prompt-Hardened Tailoring & Dual Gatekeeper**: Strips hidden HTML/zero-width characters, wraps untrusted JD fields in `<untrusted_job_description>` XML delimiters, rewrites only immutable [`seed/master_resume.json`](seed/master_resume.json) bullet IDs via [`prompts/tailor_v1.txt`](prompts/tailor_v1.txt), and validates every rewrite with a cross-family NLI judge + deterministic numeric validator (`output <= source`, max 2 retries before fallback).
- **Deterministic WeasyPrint PDF Synthesis**: Renders a single-column embedded-font HTML/CSS resume ([`src/synthesis/templates/resume.html.j2`](src/synthesis/templates/resume.html.j2)), trims lowest-relevance bullets to fit `1–2` pages (`>= 2` bullets per recent role), and verifies `>= 95%` field parse accuracy via `pdfminer.six` and `PyMuPDF`.
- **Volume-Capped HITL & Stateful Execution**:
  - **Human-in-the-Loop**: Tailscale-only Next.js diff/approval UI (`juab-web`) + PII-free Telegram summary bot (`<= 12` interrupts/day, `AUTO_SUBMIT=False` by default).
  - **Channel A (ATS Playbooks)**: Isolated egress-only `juab-playwright` container for Greenhouse/Lever/Ashby with `CAPTCHA_PAUSED` manual handoff and `SUBMIT_UNKNOWN` crash recovery.
  - **Channel B (Email)**: Resend API outbox with deterministic `Idempotency-Key` / `Message-ID` on a warmed custom subdomain + IMAP reply/confirmation listener.

---

## Container Topology (4 GB RAM / 2 vCPU VPS)

Defined in [`docker-compose.yml`](docker-compose.yml):

| Service | Runtime | Memory Limit | Responsibility |
| :--- | :--- | :--- | :--- |
| `juab-db` | PostgreSQL 16 + `pgvector` | `1536 MB` | State store, lease queue, `applied_ledger`, `email_outbox`, `spend_ledger`, WAL archiving |
| `juab-core` | Python 3.12+ (`FastAPI` + `AsyncIO`) | `768 MB` | REST API, webhooks, observability, and `<= 30s` `SIGTERM` graceful drain |
| `juab-worker` | Python 3.12+ (`AsyncIO` worker) | `1024 MB` | Queue workers/reaper, ingestion, geo-gate, tailoring/NLI, WeasyPrint, ATS/email execution |
| `juab-web` | `Next.js` | `384 MB` | Tailscale-bound per-bullet diff, sensitive-field approval, reconciliation & observability UI |
| `juab-playwright` *(profile: `local-playwright`)* | Isolated Chromium (`Playwright`) | `1536 MB` | Local-only egress-isolated container (`cap_drop: ALL`, `no-new-privileges:true`) for ATS playbooks & SPA rendering; disabled by default when using serverless Playwright (Fly.io) |

Optional workstation `Ollama` (`qwen2.5:14b`) connects over Tailscale for low-cost triage/sanitization with automatic `> 3s` failover to cloud-mini models.

---

## Quick Start

### 1. Environment & Database
```bash
cp .env.example .env
# Edit .env with PostgreSQL, LLM API keys, Resend/IMAP, Telegram, and Tailscale settings
```

### 2. Run with Docker Compose
```bash
# Default (serverless Playwright mode; omits local 1.5 GB Chromium container)
docker compose up -d --build

# Optional: include local isolated juab-playwright container for dev/fallback.
# When falling back from Fly.io, set PLAYWRIGHT_RPC_MODE=local and
# PLAYWRIGHT_RPC_URL=http://juab-playwright:8100 in .env first, then start/recreate
# the services so juab-core and juab-worker pick up the updated URL:
docker compose --profile local-playwright up -d --build --force-recreate juab-playwright juab-core juab-worker
```

### 2b. Deploy Serverless `juab-playwright` on Fly.io (Option B)
Fly.io's `fly.toml` does not support a declarative `max_machines_running` field, so set required secrets before the first deploy and enforce the 5-machine ceiling explicitly during deploy:
```bash
cd playwright_runner
fly secrets set JUAB_HANDOFF_BASE_URL=https://<your-juab-web-host> PLAYWRIGHT_RPC_SECRET=<strong-shared-secret>
fly deploy
fly scale count 5 --max-per-region 5
```
Never pass DB DSNs, LLM keys, Clerk keys, or `BYOK_MASTER_KEY` to the runner. Configure these in `.env` for `juab-core` and `juab-worker` **before** running `docker compose up`: `PLAYWRIGHT_RPC_MODE=serverless`, `PLAYWRIGHT_RPC_URL=https://<your-fly-app>.fly.dev`, the matching `PLAYWRIGHT_RPC_SECRET=<strong-shared-secret>`, `PLAYWRIGHT_MAX_CONCURRENCY=5`, and `JUAB_HANDOFF_BASE_URL`. If you edit `.env` after Compose has already started, recreate both services so `juab-worker` picks up the new RPC URL instead of retaining its cached value:
```bash
docker compose up -d --force-recreate juab-core juab-worker
```

### 3. Local Python Development
Requires Python `>= 3.12` (see [`pyproject.toml`](pyproject.toml)):
```bash
python -m venv .venv
# Activate .venv, then install editable + dev dependencies:
pip install -e ".[dev]"

# Apply database migrations
alembic upgrade head

# Start the FastAPI API server (API-only; queue workers are invoked separately)
uvicorn src.main:app --host 127.0.0.1 --port 8000
```

### 4. Temporary Gmail SMTP Email Adapter (Requires Worker Integration)
`GmailSmtpOutbox` and `create_email_outbox` in [`src/execution/smtp_outbox.py`](src/execution/smtp_outbox.py) provide an adapter for Gmail SMTP (`EMAIL_TRANSPORT=gmail_smtp`) that shares `ResendOutbox` state & IMAP reconciliation contracts. Note that the worker `SENDING` execution loop and IMAP reconciliation wiring must be connected to `create_email_outbox` before this toggle dispatches email in production; until then, `GmailSmtpOutbox` is callable programmatically via `create_email_outbox(...)`:
1. Set `EMAIL_TRANSPORT=gmail_smtp` in `.env` when integrating `create_email_outbox`.
2. Configure `IMAP_HOST=imap.gmail.com`, `IMAP_PORT=993`, `IMAP_USER=<you>@gmail.com`, and `IMAP_PASSWORD=<16-char Google App Password>` (or set `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM_EMAIL` separately).
3. To select Resend instead, set `EMAIL_TRANSPORT=resend`.

---

## Quality Gates & Verification

All code changes are expected to pass:
```bash
ruff format --check .
ruff check .
mypy --strict src playwright_runner benchmarks
bandit -r src playwright_runner benchmarks -ll
pytest
```

---

## Repository Structure

```text
get-juab/
├── api/openapi/openapi.yaml      # Authoritative OpenAPI 3.1 contract
├── benchmarks/                   # Geo (300-JD) & tailoring (200-JD) datasets, eval scripts, reports
├── docs/                         # requirements.md, architecture.md, runbooks.md
├── migrations/versions/          # Alembic PostgreSQL 16 + pgvector migrations
├── playwright_runner/            # Isolated egress-only Chromium RPC server & ATS playbooks
├── prompts/                      # Version-pinned geo, tailor, and NLI judge prompts
├── seed/                         # master_resume.json, candidate_facts.json, archetypes.json
├── src/
│   ├── core/                     # Config, Budget Governor, DB, LiteLLM router, logging, metrics, schemas
│   ├── ingestion/                # Tier A ATS/crawlers, email ingestion, Tier B cached search, freshness
│   ├── intelligence/             # 3-layer dedup, prefilter, geo-gate, sanitizer, tailor, Dual Gatekeeper
│   ├── synthesis/                # WeasyPrint HTML/CSS template & page-budget trimming loop
│   ├── execution/                # Resend outbox, temporary Gmail SMTP outbox, IMAP listener, ATS RPC client, screening guard
│   ├── interfaces/               # FastAPI REST endpoints, webhooks, observability, Telegram bot
│   ├── queue/                    # 21-state machine, employer normalizer, lease worker & reaper
│   └── main.py                   # FastAPI entrypoint with 30s SIGTERM graceful drain
├── tests/                        # Unit, integration, doubles, and SIGKILL chaos tests
├── web/                          # Next.js HITL & observability frontend
├── architecture.md               # System architecture overview
└── docker-compose.yml            # 4-container VPS deployment topology
```

---

## Documentation

- **System Architecture**: [`architecture.md`](architecture.md) and [`.ai/architecture.md`](.ai/architecture.md)
- **Scalability Guide**: [`scalability.md`](scalability.md)
- **API & Schema Contract**: [`.ai/doc-api.md`](.ai/doc-api.md) and [`api/openapi/openapi.yaml`](api/openapi/openapi.yaml)
- **Operational Runbooks**: [`docs/runbooks.md`](docs/runbooks.md)
- **Requirements & Scope**: [`docs/requirements.md`](docs/requirements.md) and [`.ai/project-overview.md`](.ai/project-overview.md)
