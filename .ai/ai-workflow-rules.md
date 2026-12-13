# AI Workflow Rules - Get JUAB (`get-juab` v1.1)

## Development Approach

Build Get JUAB incrementally following a spec-driven, milestone-gated workflow:
- The version-controlled specification and context files in [`.ai/`](.) define system invariants, data structures, and operational boundaries (local planning PDFs in `tasks/` are gitignored and distilled into `.ai/`).
- Adhere strictly to the 5-layer backend architecture documented in [`.ai/architecture.md`](architecture.md) and the scope/cost boundaries in [`.ai/project-overview.md`](project-overview.md).
- Implement against [`.ai/doc-api.md`](doc-api.md), [`.ai/code-standards.md`](code-standards.md), [`.ai/security.md`](security.md), and [`.ai/progress-tracker.md`](progress-tracker.md) without deviating from architecture decision records (ADR-001 through ADR-006).

---

## Human-in-the-Loop Rules

- **Plan First**: Write the implementation plan in the `prompt/` directory (e.g., `prompt/<milestone-or-feature>.md`) before making substantial code changes, and await confirmation when requirements are ambiguous.
- **Ambiguity Escalation**: Calibrated defaults are documented in [`.ai/project-overview.md`](project-overview.md) and [`.ai/code-standards.md`](code-standards.md) (`AUTO_SUBMIT=False`, `calibrated_score >= 0.85`, `>= 3h` UTC+1 overlap, `<= 12` daily interrupts, `<= $50/month` Budget Governor, `14-day` `employer_entity` cooldown). Prompt for clarification before overriding calibrated thresholds.
- **Destructive Action Guards**: Always request human confirmation before running destructive DB migrations, enabling `AUTO_SUBMIT=True`, modifying `applied_ledger` history, or weakening `juab-playwright` SSRF egress rules.
- **Demonstrate & Verify**: Provide clear verification steps, unit/integration/chaos test output, and linting/typecheck results after completing any unit.

---

## Non-Negotiable Invariants

1. **Continuous Doc API & OpenAPI Maintenance**: [`.ai/doc-api.md`](doc-api.md) and `api/openapi/openapi.yaml` MUST be updated on **every code change or addition**, regardless of how small the modification is, whenever any endpoint, Pydantic schema, PostgreSQL state/outbox contract, `juab-playwright` RPC contract, or metric changes.
2. **Secured Logging**: All logs emitted by `juab-core` and `juab-playwright` must be structured JSON. Strictly redact API keys, Resend/IMAP/Telegram tokens, DB DSNs, `Authorization` headers, and candidate PII before emission. Never use `print()`.
3. **Single-Transaction Postgres Queue**: Use PostgreSQL 16 `FOR UPDATE SKIP LOCKED` + `lease_expires_at` + reaper; never introduce dual-write queues.
4. **Prompt Sanitization & Dual Gatekeeper**: Wrap untrusted inputs in `<untrusted_job_description>` XML tags and enforce both cross-family NLI and numeric-consistency validation (`max 2` retries before master fallback).
5. **Egress-Only Playwright & No CAPTCHA Bypass**: Isolate `juab-playwright` from internal containers and private/metadata IPs; route CAPTCHAs to `CAPTCHA_PAUSED` and interrupted submits to `SUBMIT_UNKNOWN`.
6. **Git Commit Standards**:
   - **Git Commit Frequency**: Commit code as you build. Every working session or phase must contain **at least two git commits**.
   - **Conventional Commit Patterns**: All git commit messages must strictly adhere to the following prefixes:
     - `feat:` for new features 
     - `fix:` for bug fixes
     - `refactor:` for code refactoring
     - `docs:` for documentation updates
     - `tests:` for tests addition and modification
     - `chore:` for maintenance tasks and environment setup
7. **Quality Gates**: `ruff format --check .`, `ruff check .`, `mypy --strict`, `bandit`, and `pytest` must pass cleanly before any commit.

---

## Pre-Commit Verification Checklist

Before committing code, submitting changes, or marking a task complete:

1. **Formatting & Linting**: Run `ruff format --check .` and `ruff check .`.
2. **Type Checking**: Run `mypy --strict` on existing target directories (matching CI: `for dir in src playwright_runner benchmarks; do [ -d "$dir" ] && TARGETS="$TARGETS $dir"; done; mypy --strict $TARGETS`).
3. **Security & Secured Logging Audit**: Run `bandit -r src playwright_runner benchmarks -ll`, verify `tasks/` is gitignored and untracked, and verify no `print()`, API keys, tokens, DSNs, or candidate PII are logged.
4. **Automated Tests**: Ensure unit, integration, and chaos tests pass (`pytest`).
5. **Doc API & OpenAPI Sync**: Confirm [`.ai/doc-api.md`](doc-api.md) and `api/openapi/openapi.yaml` reflect any new or modified endpoints, schemas, state transitions, RPCs, or metrics.
6. **Progress Tracker**: Update [`.ai/progress-tracker.md`](progress-tracker.md) with session notes and completed items.
