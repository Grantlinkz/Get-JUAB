# GEMINI.MD — Get JUAB (`get-juab` v1.1)

Welcome to **Get JUAB**, a crash-recoverable, single-tenant modular-monolith job discovery and application execution platform for a software engineer based in Nigeria (`UTC+1`).

Before planning, writing, or modifying any code, you MUST read and follow the agent persona and specification context in [`.ai/agents.md`](.ai/agents.md), [`.ai.md`](.ai.md), and the remaining files in [`.ai/`](.ai/):

1. [`.ai/agents.md`](.ai/agents.md) — Principal Distributed Systems & AI Pipeline Security Engineer persona, system role, core operational invariants, and implementation workflow.
2. [`.ai/project-overview.md`](.ai/project-overview.md) — Product framing, Nigeria (`UTC+1`) user persona, release gates, v1.1 scope/exclusions, and reconciled $\le \$50$/month cost model.
3. [`.ai/architecture.md`](.ai/architecture.md) — 5-layer backend architecture (`Production Grade Backend Concepts.pdf`), Python 3.12+ FastAPI + AsyncIO modular-monolith stack, PostgreSQL 16 (`pgvector`, `FOR UPDATE SKIP LOCKED` + `lease_expires_at` + reaper), 21-state machine, 3-layer dedup, folder structure, and isolated `juab-playwright` topology.
4. [`.ai/doc-api.md`](.ai/doc-api.md) — Authoritative OpenAPI 3.1 REST endpoints, Pydantic v2 schemas, `juab-playwright` internal RPC contract, PostgreSQL state/outbox contracts, and Prometheus metrics.
5. [`.ai/code-standards.md`](.ai/code-standards.md) — Python 3.12+ async conventions, PostgreSQL single-transaction queue discipline, XML-delimited prompt sanitization, Dual Gatekeeper (NLI + numeric validator), WeasyPrint page-budget fit loop, and Budget Governor caps.
6. [`.ai/security.md`](.ai/security.md) — Prompt-injection & hallucination defense, `juab-playwright` egress-only SSRF blocklist, Tailscale-only admin UI/API, PII-free Telegram notifications, warmed custom-domain email (`SPF`/`DKIM`/`DMARC`), and secured logging invariants.
7. [`.ai/ai-workflow-rules.md`](.ai/ai-workflow-rules.md) — Spec-driven workflow, Plan-First (`prompt/`), Human-in-the-Loop rules, and Pre-Commit Verification Checklist.
8. [`.ai/progress-tracker.md`](.ai/progress-tracker.md) — Calibrated implementation milestones (Milestone 0 through Milestone 4B), ADRs (ADR-001 to ADR-006), and operational runbooks.
9. [`.ai/ui-context.md`](.ai/ui-context.md) — `juab-web` v1.1 UI design context (dark-only Tailscale HITL workspace, Tailwind CSS v4 `slate`/`emerald`/`amber`/`rose` tokens, Next.js 15 App Router + React 19 layout patterns, and route structure).

---

## Non-Negotiable Invariants

1. **Continuous Doc API & OpenAPI 3.1 Maintenance**: [`.ai/doc-api.md`](.ai/doc-api.md) and `api/openapi/openapi.yaml` MUST be updated on **every code change or addition**, no matter how small, whenever any endpoint, Pydantic schema, PostgreSQL state/outbox contract, `juab-playwright` RPC contract, or metric is created or modified.
2. **Secured Logging**: All logs MUST be structured JSON (`structlog` / Python JSON `logging`) with correlated `trace_id` and `job_id`. Strictly redact API keys, Resend/IMAP/Telegram tokens, database DSNs, `Authorization` headers, candidate PII (email, phone, address, salary bands), and raw `master_resume.json` / `candidate_facts.json` payloads before emission. Never use `print()`.
3. **Crash-Recoverable PostgreSQL Queue & Ledger**: Use PostgreSQL 16 `FOR UPDATE SKIP LOCKED` + `lease_expires_at` + reaper; write `SENDING` / `SUBMITTING` before external dispatch; route interrupted Playwright RPCs to `SUBMIT_UNKNOWN` and check IMAP before email retries.
4. **Prompt Sanitization & Dual Gatekeeper**: Strip hidden HTML/zero-width characters, wrap untrusted inputs in `<untrusted_job_description>` XML delimiters, and enforce both cross-family NLI entailment and deterministic numeric-consistency validation (`output <= source`).
5. **Egress-Only Playwright & No CAPTCHA Bypass**: Isolate `juab-playwright` from internal containers and private/metadata IPs; route CAPTCHAs to `CAPTCHA_PAUSED` for manual human completion.
6. **Quality Gates**: All code must pass `ruff format --check .`, `ruff check .`, `mypy --strict src benchmarks`, `bandit -r src benchmarks -ll`, and `pytest`.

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
