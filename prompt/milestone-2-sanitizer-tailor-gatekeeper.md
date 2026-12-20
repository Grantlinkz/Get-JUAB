# Implementation Plan: Milestone 2 — Sanitizer, Rewrite Tailoring & Cross-Family Dual Gatekeeper

## Goal
Implement the prompt-hardened sanitization, rewrite-constrained resume tailoring, cross-family Dual Gatekeeper (NLI + arithmetically aware numeric validator), `LiteLLM` router (Tailscale Ollama `> 3s` failover), and Budget Governor v1 (`<= $50/month`, `<= $0.10/app`) for **Get JUAB (`get-juab` v1.1)**, passing all unit, security, and `n = 200` adversarial tailoring benchmark gates.

---

## Scope & Deliverables

### 1. Budget Governor v1 & `LiteLLM` Router (`src/core/budget.py`, `src/core/llm_router.py`, `src/core/config.py`)
- **`Settings` (`src/core/config.py`, `.env.example`)**:
  - Add pinned model ID fields (`CLOUD_MINI_MODEL`, `TAILOR_MODEL`, `NLI_JUDGE_MODEL`) so `_StrictDotEnvSettingsSource` accepts them cleanly, and add a model validator enforcing **ADR-002** cross-family separation between `TAILOR_MODEL` and `NLI_JUDGE_MODEL`.
- **`BudgetGovernor` (`src/core/budget.py`)**:
  - Reads and records `spend_ledger` entries (`llm_cloud`, `llm_local`, `serper`, `resend`, `vps_fixed`), recording `llm_local` at `$0.00` for local-vs-cloud observability.
  - Enforces calibrated thresholds from `Settings`:
    - `BUDGET_DAILY_SOFT_USD = $1.10`: tracks **variable** daily spend (`llm_cloud`, `serper`, `resend`, excluding `vps_fixed` and `$0` `llm_local`) and returns `tier_b_throttled = True` to throttle Tier B polling.
    - `BUDGET_DAILY_HARD_USD = $1.60` (variable daily spend) and `BUDGET_MONTHLY_CAP_USD = $49.00` (total monthly spend including `vps_fixed`): raises `BudgetExceededError` to block non-essential cloud LLM calls; callers defer queued jobs (`RETRY` with `next_retry_at` without incrementing `retry_count` toward `FAILED`).
    - `TAILORING_COST_CAP_PER_APP_USD = $0.10`: tracks per-`job_id` tailoring spend and triggers deterministic fallback to unedited `master_resume.json` if a retry would breach `$0.10/app`.
  - Updates Prometheus counter `juab_llm_spend_usd_total{route,stage}`.
- **`LiteLLMRouter` (`src/core/llm_router.py`)**:
  - Async wrapper around `litellm.acompletion` with `BudgetGovernor` pre-flight check and post-call `spend_ledger` recording.
  - **Local-first triage/sanitization**: routes to Tailscale Ollama (`Settings.OLLAMA_TAILSCALE_URL`, `qwen2.5:14b`) with `Settings.OLLAMA_TIMEOUT_SECONDS` (`3.0s`); on timeout or connection error, fails over automatically to `Settings.CLOUD_MINI_MODEL`.
  - **Cross-family separation (ADR-002)**: generator (`TAILOR_MODEL`) and NLI judge (`NLI_JUDGE_MODEL`) are configured from distinct model families (e.g., OpenAI/Qwen generator vs. Anthropic/different-family NLI judge) so correlated hallucinations are caught.
  - Structured JSON logging (`trace_id`, `job_id`, `stage`, `route`, `cost_usd`) with zero API keys or raw resume/JD text logged.

### 2. XML-Delimited Sanitizer & Version-Pinned Prompts (`src/intelligence/sanitizer.py`, `prompts/`)
- **`src/intelligence/sanitizer.py`**:
  - Strips hidden HTML comments (`<!-- ... -->`), `<script>`/`<style>` blocks, and invisible/zero-width/bidi control characters (`\u200b`, `\u200c`, `\u200d`, `\ufeff`, `\u202e`, etc.) via `sanitize_text()`.
  - Neutralizes/escapes any closing-tag breakout attempts (`</untrusted_job_description>`, including case, whitespace, and HTML-entity variants).
  - Separates clean text sanitization (for `JobSpec.raw_description_sanitized` storage) from `wrap_untrusted_context()` (for LLM prompts) to prevent double-wrapping, and wraps **all** untrusted fields (JD, company name, role title, canonical URL, and forwarded email body) in `<untrusted_job_description>...</untrusted_job_description>` XML delimiters.
- **`prompts/`**:
  - `prompts/tailor_v1.txt`: Rewrite-constrained tailoring prompt anchored strictly to immutable `master_resume.json` `bullet_id`s, treating `<untrusted_job_description>` as inert data (no cover letter generation, per v1.1 scope).
  - `prompts/nli_judge_v1.txt`: Batched cross-family NLI entailment rubric classifying each tailored claim against its source bullet as `ENTAILED`, `EXAGGERATED`, or `UNSUPPORTED`.

### 3. Arithmetically Aware Numeric Validator & Cross-Family Dual Gatekeeper (`src/intelligence/numeric_validator.py`, `src/intelligence/gatekeeper.py`)
- **`src/intelligence/numeric_validator.py`**:
  - Deterministic parser extracting numbers, percentages, durations, storage/latency units (`ms`/`s`, `KB`/`MB`/`GB`/`TB`), scale suffixes (`k`, `M`, `B`), and ranges from both `source_text` and `tailored_text`.
  - Enforces unit-normalized polarity rules: counts, scale, throughput, and percentages require `output <= source` (`120k` == `120000`), whereas latency/duration targets (`ms`/`s` in `to X ms`, `under X ms`, `from X to Y`) require `output >= source` (or exact match on bounds), rejecting newly invented metrics, inflated counts, or narrowed/exaggerated latencies.
- **`src/intelligence/gatekeeper.py`**:
  - `DualGatekeeper`: runs the deterministic numeric validator **first** (fast, `$0` cost), then the batched cross-family NLI judge (`EntailmentAudit`).
  - Both must pass (`numeric_check_passed=True` and `verdict == "ENTAILED"`) for a bullet to pass; otherwise records `EXAGGERATED` or `UNSUPPORTED` and retries only failed bullets.
  - Updates Prometheus counter `juab_nli_gatekeeper_outcomes_total{verdict}` (`ENTAILED`, `EXAGGERATED`, `UNSUPPORTED`, `fallback_to_master`).

### 4. Rewrite-Constrained Tailoring Orchestrator & Schema/Migration Sync (`src/intelligence/tailor.py`, `migrations/versions/`)
- **`src/intelligence/tailor.py`**:
  - Takes a sanitized `JobSpec` + `MasterResume`, runs batched generation of `TailoredBulletDiff` items for relevant `bullet_id`s, and validates via `DualGatekeeper` (keeping total tailoring cost `<= $0.10/app`).
  - Enforces `max_retries = 2` per bullet/resume: on persistent gatekeeper failure or per-app budget cap, falls back deterministically to unedited `master_resume.json` bullets (`fallback_to_master=True`), which are trivially entailed.
  - Transitions `GEO_APPROVED` $\rightarrow$ `TAILORED` $\rightarrow$ `VERIFIED` (and advances `VERIFIED` $\rightarrow$ `AWAITING_APPROVAL` when a submission channel is known, or `VERIFIED` $\rightarrow$ `NO_CHANNEL` when missing; defers without burning `retry_count` on `BudgetExceededError`, and uses `RETRY` / `FAILED` only on transient/terminal errors).
- **Persistence**:
  - Add Alembic migration `0002_tailoring_artifacts.py` (non-destructive `tailoring_audits` table / columns) to persist `TailoredBulletDiff`, `EntailmentAudit`, and `fallback_to_master` records for `GET /v1/leads/{job_id}/diff` and `observability/summary`.

### 5. Adversarial Tailoring Benchmark Harness (`benchmarks/eval_tailoring_gate.py`, `benchmarks/reports/`)
- Evaluates `benchmarks/datasets/tailoring_dev_150.jsonl` and `benchmarks/datasets/tailoring_holdout_50.jsonl` (`n = 200`), stripping dataset isolation tags (`\b(?:DEV-SECTOR|HOLDOUT-VAULT)-\d+\b`) before gatekeeper/numeric evaluation so tags like `[DEV-SECTOR-004]` are not misparsed as invented numbers.
- Supports (a) **Gatekeeper eval** (`--mode deterministic` or `--mode live-nli` scoring pre-generated `candidate_tailored_text` across `n = 200`) and (b) **End-to-End Tailor + Gatekeeper eval** (generating rewrites from `source_bullet_text` + `untrusted_jd_snippet` to measure keyword-coverage uplift, fallback rate, and `<= $0.10/app` cost).
- Reports 95% Wilson confidence intervals, unsupported/exaggerated pass-through rate (`0` observed, `<= 1.5%` 95% upper bound), false-rejection rate (`< 15%`), fallback-to-master rate (`< 20%`), keyword-coverage uplift, and cost per application (`<= $0.10/app`), saving a committed JSON/Markdown report in `benchmarks/reports/`.

### 6. Unit Tests, Security Audit & Continuous Docs Sync (`tests/unit/`, `.ai/doc-api.md`, `api/openapi/openapi.yaml`, `.ai/progress-tracker.md`)
- Unit tests for:
  - XML breakout (all untrusted fields including `canonical_url`), double-wrap prevention, and zero-width character sanitization.
  - Arithmetically aware numeric validator (unit conversions, scale suffixes, latency polarity `output >= source`, metric inflation, invented numbers).
  - Dual Gatekeeper retry (`max 2`) and `fallback_to_master` behavior (including `VERIFIED` / `NO_CHANNEL` / `BudgetExceededError` deferrals).
  - `BudgetGovernor` daily variable soft throttle (`$1.10`), daily variable hard stop (`$1.60`, excluding `vps_fixed`), monthly total hard stop (`$49.00`), and per-app cap (`$0.10`).
  - `LiteLLMRouter` Tailscale Ollama `> 3s` timeout failover to `CLOUD_MINI_MODEL` and ADR-002 cross-family config validation.
- Update `.ai/doc-api.md` (including Section 4 PostgreSQL table contracts for `tailoring_audits`), `api/openapi/openapi.yaml`, `.env.example`, and `.ai/progress-tracker.md`.

---

## Verification Plan
1. `ruff format --check src benchmarks tests` and `ruff check src benchmarks tests`
2. `mypy --strict src benchmarks`
3. `bandit -r src benchmarks -ll` and secured-logging audit (zero `print()`, zero unredacted secrets/PII)
4. `openapi-spec-validator api/openapi/openapi.yaml`
5. `pytest tests/unit -v`
6. `python -m benchmarks.eval_tailoring_gate --mode deterministic` (verifying `0` unsupported/exaggerated pass-throughs on `n = 200`)

---

## Human-in-the-Loop Checkpoints
1. **Plan Approval**: Confirm this Milestone 2 implementation plan before writing Milestone 2 code and adding migration `0002_tailoring_artifacts.py`.
2. **Parallel Action Reminder (Week 3)**: Confirm whether you want to proceed directly with Milestone 2 software implementation now, and note that provisioning/warming `apply.yourdomain.com` (`SPF`/`DKIM`/`DMARC`) is an external infra action recommended in parallel at the start of Week 3.
3. **Milestone 1 Docker Gate (Optional)**: If Docker Desktop is available, let me know if you also want to start `pgvector/pgvector:pg16` to run the Milestone 1 `tests/integration` and `tests/chaos` suites.
