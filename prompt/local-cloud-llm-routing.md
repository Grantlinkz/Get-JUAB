# Implementation Plan: Env-Controlled Local/Cloud LLM Routing & Dual-Column Embeddings

## Goal

Enable clean, predictable switching between local Tailscale Ollama (`OLLAMA_MODEL`) and cloud LLMs via `.env` (`LLM_ROUTE_MODE=local|cloud`) without circuit-breaker complexity or repeated timeout penalties, while preserving ADR-002 cross-family NLI verification and non-mixing `pgvector` vector spaces.

---

## Confirmed Design Decisions

1. **Env-Only Single Switch (`LLM_ROUTE_MODE`, default `cloud`):**
   - Add `LLM_ROUTE_MODE: Literal["local", "cloud"] = "cloud"` in `src/core/config.py` and `.env.example` (safe default for VPS-only deployments; set `LLM_ROUTE_MODE=local` in `.env` to run on Workstation Ollama).
   - `local`: Routes generator/triage/geo LLM stages (`OLLAMA_MODEL`) **and** embeddings (`OLLAMA_EMBEDDING_MODEL`, `ollama/nomic-embed-text` → `description_embedding_768` `Vector(768)`) straight to local Ollama (`$0.00` cost, zero cloud API calls, `service="llm_local"`) with **no** cloud fallback. **NLI exception:** `LLM_ROUTE_MODE=local` alone does not guarantee local NLI—when `OLLAMA_NLI_MODEL` is empty, `DualGatekeeper` uses `NLI_JUDGE_MODEL`, which may call a cloud provider and require its API key or incur charges; fully local NLI requires setting `OLLAMA_NLI_MODEL`. Unreachable/timed-out Ollama errors defer the job to `RETRY` without burning `retry_count` toward `FAILED` (matching `BudgetExceededError` deferral semantics).
   - `cloud`: Skips Ollama immediately (`0ms` wait) and routes **all** LLM stages (`CLOUD_MINI_MODEL`, `TAILOR_MODEL`, `NLI_JUDGE_MODEL`) **and** embeddings (`EMBEDDING_MODEL`, `text-embedding-3-small` → `description_embedding` `Vector(1536)`) straight to the configured cloud models.

2. **Stage-Specific Local Timeouts, Lease/Drain Budget & Single-GPU VRAM:**
   - Keep `OLLAMA_TIMEOUT_SECONDS=3.0` for fast triage/sanitization calls.
   - Add `OLLAMA_TAILOR_TIMEOUT_SECONDS=20.0` for full-resume bullet rewriting (`ResumeTailor`) so local 14B generation does not prematurely time out.
   - Because `ResumeTailor` runs up to `MAX_TAILOR_RETRIES=2` (3 tailor + 3 NLI attempts = up to `120s`, or `160s+` if `prefilter` + `geo_eval` + `tailor` run in one `PipelineRunner.process_job` pass) while `DRAIN_TIMEOUT_SECONDS` is capped at `30s`, `src/worker.py` must raise `LeaseWorker(..., lease_seconds=...)` from `120` to `>= 180` (or renew leases per stage) and `LeaseWorker.drain` (`src/queue/worker.py`) must release leases cleanly on `SIGTERM` cancellation without burning `retry_count` in `reap_expired_leases`.
   - On single-GPU workstations (8–12 GB VRAM), alternating `qwen2.5:14b` (`OLLAMA_MODEL`) and `llama3.1:8b` (`OLLAMA_NLI_MODEL`) on every tailoring retry can cause VRAM model-swap thrashing and `20s` timeouts; document keeping `NLI_JUDGE_MODEL` on cloud when single-GPU VRAM cannot hold both models resident.

3. **Local/Cloud `NLI_JUDGE_MODEL` Option & Dual-Column `pgvector` Embeddings (`1536` + `768`):**
   - `NLI_JUDGE_MODEL` (`.env:L28`) supports **both** cloud models (e.g., `anthropic/claude-3-5-haiku-latest`) and local `ollama/` models (e.g., `ollama/llama3.1:8b`), plus an optional `OLLAMA_NLI_MODEL` used when `LLM_ROUTE_MODE=local`—provided it remains a **distinct underlying model family** from `TAILOR_MODEL` and `OLLAMA_MODEL` (ADR-002).
   - `EMBEDDING_MODEL` (`.env:L25`, `text-embedding-3-small`, 1536-dim) and `OLLAMA_EMBEDDING_MODEL` (`ollama/nomic-embed-text`, 768-dim) are selected automatically by `LLM_ROUTE_MODE` (`cloud` vs `local`) inside **one** `juab-db` via dual nullable vector columns (`description_embedding` `Vector(1536)` and `description_embedding_768` `Vector(768)` on `jobs` and `applied_ledger`, each with its own vector index) plus a lazy backfill worker on toggle—preserving ADR-001 single-transaction dedup/cooldowns and ADR-006 WAL/PITR with **no** runtime/auto fallback between vector spaces.

4. **`GeoEvaluation` (`src/intelligence/geo_gate.py`) Follows `LLM_ROUTE_MODE` + Local Calibration & `AUTO_SUBMIT` Gate:**
   - Route `geo_eval` through `call_local_first(fallback_model=CLOUD_MINI_MODEL, timeout_seconds=OLLAMA_TAILOR_TIMEOUT_SECONDS)` so `LLM_ROUTE_MODE=local` runs `geo_eval` 100% locally on `OLLAMA_MODEL` (`$0.00`, zero cloud calls) and `LLM_ROUTE_MODE=cloud` runs on `CLOUD_MINI_MODEL`.
   - When `LLM_ROUTE_MODE=local`, re-run `benchmarks/eval_geo_calibration.py` on the 300-JD benchmark to fit/verify PAVA isotonic calibration on `OLLAMA_MODEL` and confirm Milestone 3's `>= 95%` auto-eligible precision gate (`GEO_MIN_CONFIDENCE=0.85`), and verify `PREFILTER_ARCHETYPE_FLOOR=0.55` / `HITL_PREAPPROVAL_GATE=0.72` recall on `ollama/nomic-embed-text`.
   - Per `Implementation Plan.pdf` §1 & §8 Phase 3, `AUTO_SUBMIT=true` remains blocked in `local` mode until both `eval_geo_calibration.py` and `eval_tailoring_gate.py` pass their release gates on the configured local models.

---

## Implementation Steps

### Step 1: Configuration & Family Classifier (`src/core/config.py`, `.env.example`, `.env`)
- Add to `Settings`:
  - `LLM_ROUTE_MODE: Literal["local", "cloud"] = "cloud"`
  - `OLLAMA_TAILOR_TIMEOUT_SECONDS: float = Field(default=20.0, gt=0.0, le=120.0)`
  - `OLLAMA_EMBEDDING_MODEL: str = "ollama/nomic-embed-text"`
  - `OLLAMA_NLI_MODEL: str = ""` (optional local Ollama NLI model for `local` mode, e.g., `ollama/llama3.1:8b`; when non-empty, validate via `extract_model_family` that it differs from `OLLAMA_MODEL` and `TAILOR_MODEL`).
- Update `extract_model_family(model_id)` so both `ollama/`-prefixed and unprefixed local models (e.g., `ollama/qwen2.5:14b`, `qwen2.5:14b`, `ollama/llama3.1:8b-instruct`) strip any `ollama/` prefix and tag suffix (`:...`) and classify by underlying base model family (e.g., `qwen*` → `"qwen"`, `llama*` → `"meta"`, `mistral*` → `"mistral"`, `gemma*` → `"google"`), rather than returning `"ollama"` for every local model.
- Also allow `NLI_JUDGE_MODEL` itself to be set to a local `ollama/` model from a distinct family (e.g., `ollama/llama3.1:8b` vs. `qwen2.5:14b`).
- Add the same keys (with defaults and brief inline comments) to `.env.example` so `test_env_example_keys_are_all_declared_in_settings` passes.
- Document in `.env.example` that `LLM_ROUTE_MODE` selects both the LLM backend and the matching embedding model/column (`cloud` → `EMBEDDING_MODEL` / `description_embedding` `Vector(1536)`; `local` → `OLLAMA_EMBEDDING_MODEL` / `description_embedding_768` `Vector(768)`, with no dynamic cross-space fallback) and `NLI_JUDGE_MODEL` / `OLLAMA_NLI_MODEL` must remain a distinct family from `TAILOR_MODEL` / `OLLAMA_MODEL`.

### Step 2: Strict Local/Cloud Router (`src/core/llm_router.py`)
- Parameterize `call_local_first(...)`:
  - Accept optional `local_model: str | None = None` (defaults to `self._settings.OLLAMA_MODEL`), `fallback_model: str | None = None` (defaults to `self._settings.CLOUD_MINI_MODEL`), and `timeout_seconds: float | None = None` (defaults to `self._settings.OLLAMA_TIMEOUT_SECONDS`).
  - Respect `LLM_ROUTE_MODE`:
    - `cloud`: call `self.call_cloud(..., model=effective_fallback, route="cloud_direct", used_fallback=False)` with `0ms` wait.
    - `local`: call local Ollama (`local_model`) with `timeout_seconds` and **no** cloud fallback (raising on error so `ResumeTailor.process_job` / queue retry handles deferral).
- Support `ollama/` prefix in `call_cloud(...)`:
  - If `model` starts with `ollama/`, route to `OLLAMA_TAILSCALE_URL` at `$0.00` cost (`service="llm_local"`, `route="local_ollama"`) without cloud pricing lookup or cloud API key resolution.
- Update `embed_cloud(...)` (or rename/alias cleanly while keeping `embed_cloud` backwards-compatible) to respect `LLM_ROUTE_MODE`:
  - When `LLM_ROUTE_MODE == "local"` (or explicit `model` starts with `ollama/`), use `OLLAMA_EMBEDDING_MODEL` via `litellm.aembedding(..., api_base=self._settings.OLLAMA_TAILSCALE_URL)` and record `$0.00` under `service="llm_local"`, `route="local_ollama"` (no fallback to cloud).
  - When `LLM_ROUTE_MODE == "cloud"`, run the existing cloud embedding path using `EMBEDDING_MODEL`.

### Step 2B: Dual-Column `pgvector` Schema, Embedder Wiring & Lazy Backfill (`migrations/`, `src/core/db.py`, `src/intelligence/prefilter.py`, `src/intelligence/dedup.py`, `src/worker.py`)
- Add an Alembic migration + ORM columns in `src/core/db.py` for `description_embedding_768: Vector(768)` (nullable + ANN index, and ensure `description_embedding` also has an ANN index) alongside `description_embedding: Vector(1536)` on both `jobs` and `applied_ledger` inside the single `juab-db`.
- Update `LiteLLMEmbedder.embed` (`src/intelligence/prefilter.py`) to pass `model=None` (letting `embed_cloud` select `OLLAMA_EMBEDDING_MODEL` vs `EMBEDDING_MODEL` from `LLM_ROUTE_MODE`) instead of hardcoding `self._settings.EMBEDDING_MODEL`.
- Wire embedding computation and dual-column persistence into `ingest_job_specs` (`src/worker.py`) so `DedupCandidate.description_embedding` and `JobRow` active embedding column are populated, and update `ThreeLayerDeduplicator._check_agency_and_cooldown` (`src/intelligence/dedup.py`) to query the active `pgvector` column via ANN cosine distance instead of scanning all embeddings in Python.
- Route `seed/archetypes.json` vector cache strictly to the active `LLM_ROUTE_MODE` embedding space (`description_embedding_768` for `local`, `description_embedding` for `cloud`).
- Add a lazy backfill task/hook on toggle or startup: embed any `applied_ledger` (90-day window) and `jobs` (14-day window) rows where the active embedding column `IS NULL` so Layer 3 dedup has 100% coverage in the active vector space with zero blind spot.

### Step 3: Wire Tailoring, Dual Gatekeeper, Geo-Gate & `RETRY` Re-Entry (`src/intelligence/tailor.py`, `src/intelligence/gatekeeper.py`, `src/intelligence/geo_gate.py`, `src/worker.py`)
- Update `ResumeTailor._generate_rewrites` to call `self._router.call_local_first(...)` with:
  - `fallback_model=self._settings.TAILOR_MODEL`
  - `timeout_seconds=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS`
- Update pre-call per-app cost check & deferral in `ResumeTailor`:
  - When `LLM_ROUTE_MODE == "local"` (or `NLI_JUDGE_MODEL` starts with `ollama/`), skip cloud cost estimation (`0.0`) for that stage.
  - When `LLM_ROUTE_MODE == "cloud"`, estimate against the configured cloud model (`TAILOR_MODEL` / `NLI_JUDGE_MODEL`) as the conservative upper bound.
  - In `ResumeTailor.process_job`, when `LLM_ROUTE_MODE == "local"` and Ollama is unreachable or times out (`_LOCAL_FAILOVER_EXCEPTIONS` plus LiteLLM connection/timeout errors), defer the job to `RETRY` with a backoff (`next_retry_at`) without incrementing `retry_count` toward `FAILED` (matching `BudgetExceededError` deferral semantics).
- Update `DualGatekeeper` (`src/intelligence/gatekeeper.py`):
  - If `LLM_ROUTE_MODE == "local"` and `OLLAMA_NLI_MODEL` is set, route via `call_local_first(local_model=OLLAMA_NLI_MODEL, fallback_model=NLI_JUDGE_MODEL, timeout_seconds=OLLAMA_TAILOR_TIMEOUT_SECONDS)` so NLI runs locally without cloud fallback.
  - Otherwise (or when `LLM_ROUTE_MODE == "cloud"`), call `self._llm_router.call_cloud(model=self._settings.NLI_JUDGE_MODEL, ...)` (which also supports `NLI_JUDGE_MODEL=ollama/...` directly).
- Update `GeoGate` (`src/intelligence/geo_gate.py`):
  - Replace direct `self._llm_router.call_cloud(model=self._settings.CLOUD_MINI_MODEL, stage="geo_eval", ...)` with `self._llm_router.call_local_first(..., fallback_model=self._settings.CLOUD_MINI_MODEL, timeout_seconds=self._settings.OLLAMA_TAILOR_TIMEOUT_SECONDS, stage="geo_eval")` so `local` mode runs `geo_eval` 100% locally at `$0.00`.
  - When `LLM_ROUTE_MODE == "local"` and Ollama fails with `_LOCAL_FAILOVER_EXCEPTIONS` / LiteLLM transport/timeout errors, defer to `RETRY` with `next_retry_at` **without** calling `retry_or_fail_job` (avoiding `retry_count` burn).
- Fix `PipelineRunner` (`src/worker.py`):
  - Instantiate `LiteLLMEmbedder` whenever `LLM_ROUTE_MODE == "local"` even if `OPENAI_API_KEY` is empty, and remove the silent `DeterministicHashEmbedder` exception fallback in `PipelineRunner.process_job` so Ollama embedding outages defer to `RETRY` without mixing vector spaces.
  - Fix `JobState.RETRY` re-entry in `PipelineRunner.process_job`: do not blindly restart `RETRY` jobs from `DISCOVERED`; resume from the stage prior to deferral (e.g., skip prefilter/geo_eval when `geo_evaluation` / `GEO_APPROVED` is already recorded).
  - Align `ResumeTailor.process_job` and `PipelineRunner.process_job` around `tailor_res.final_state` so `ResumeSynthesizer` PDF generation still runs before transitioning to `AWAITING_APPROVAL` / `NO_CHANNEL`.

### Step 3B: Worker Lease & `SIGTERM` Drain Safety (`src/worker.py`, `src/queue/worker.py`)
- Increase `LeaseWorker(..., lease_seconds=...)` in `src/worker.py` from `120` to `>= 180` (exceeding worst-case `prefilter + geo_eval + 3x tailor + 3x NLI` local latency) or add per-stage lease renewal.
- In `LeaseWorker.drain` / `_run_job` (`src/queue/worker.py`), handle `asyncio.CancelledError` during `SIGTERM` shutdown by releasing the job's lease (`lease_owner = None`, `lease_expires_at = None`) cleanly without `reap_expired_leases` incrementing `retry_count` toward `FAILED`.

### Step 4: Documentation Updates (`.ai/` & `docs/`)
Update [`.ai/architecture.md`](../.ai/architecture.md), [`.ai/code-standards.md`](../.ai/code-standards.md), [`.ai/project-overview.md`](../.ai/project-overview.md), [`.ai/progress-tracker.md`](../.ai/progress-tracker.md), and [`.ai/doc-api.md`](../.ai/doc-api.md) (required unconditionally by `GEMINI.md` Invariant #1 because `description_embedding_768` modifies the `jobs` and `applied_ledger` PostgreSQL contracts; update `api/openapi/openapi.yaml` too if any API schemas change) to explicitly document:
1. **Why `EMBEDDING_MODEL` (`.env:L25`) must NOT mix vector spaces at runtime (and how dual-column + lazy backfill solves toggling):**
   - `text-embedding-3-small` (1536-dim) and `ollama/nomic-embed-text` (768-dim) have incompatible `pgvector` dimensions and incompatible vector spaces.
   - Mixing models in one column or failing over mid-stream breaks cosine-similarity thresholds (`PREFILTER_ARCHETYPE_FLOOR=0.55`, `HITL_PREAPPROVAL_GATE=0.72`) and creates an ANN deduplication (`> 0.88`) blind spot between local-only and cloud-only jobs.
   - Splitting into two separate Postgres databases would break ADR-001 (single-transaction queue + `applied_ledger` + 14-day `employer_entity` cooldown) and ADR-006 (WAL/PITR), while exhausting VPS RAM.
   - Instead, `juab-db` stores `description_embedding` (`Vector(1536)`) and `description_embedding_768` (`Vector(768)`) in **one** database, queries only the active space, and runs a lazy backfill on toggle over the active 14-day `jobs` / 90-day `applied_ledger` windows (plus `seed/archetypes.json`) so dedup coverage stays at 100%.
2. **Why `NLI_JUDGE_MODEL` (`.env:L28`) must be a different model family from `TAILOR_MODEL` / `OLLAMA_MODEL`:**
   - **ADR-002 Cross-Family Integrity:** `_validate_cross_family_models` prevents the generator and NLI verifier from sharing a model family, avoiding correlated hallucinations and self-confirmation bias—whether `NLI_JUDGE_MODEL` is cloud (e.g., `anthropic/claude-3-5-haiku-latest`) or local (e.g., `ollama/llama3.1:8b` vs. `qwen2.5:14b`).
   - **Trade-offs of Local vs. Cloud NLI:** Local 7B–14B models exhibit higher false-negative/false-positive rates on subtle scope/seniority inflation (`"led"` vs `"contributed to"`), and swapping a second local model family into VRAM alongside `qwen2.5:14b` can cause timeouts on single-GPU workstations, so cloud NLI remains recommended when maximum audit precision is needed.

### Step 5: Tests & Verification
- Add unit/integration tests in `tests/unit/test_budget_and_router.py`, `tests/unit/test_config.py`, and worker/queue tests covering:
  - `extract_model_family` classifying `ollama/qwen2.5:14b` and unprefixed `qwen2.5:14b` (`"qwen"`) vs. `ollama/llama3.1:8b-instruct` (`"meta"`) as distinct families, and rejecting same-family local pairs.
  - `LLM_ROUTE_MODE="cloud"` (skips Ollama, `0ms` wait, `route="cloud_direct"`).
  - `LLM_ROUTE_MODE="local"` (calls Ollama, raises on failure without cloud fallback; `ResumeTailor.process_job` and `GeoGate.evaluate_job` defer to `RETRY` without incrementing `retry_count`, even when `OPENAI_API_KEY` is empty, and `PipelineRunner` does not fall back to `DeterministicHashEmbedder`).
  - `RETRY` re-entry resuming from the deferred stage rather than restarting from `DISCOVERED`, and `SIGTERM` drain releasing active leases cleanly without burning `retry_count`.
  - `ResumeTailor` using `OLLAMA_TAILOR_TIMEOUT_SECONDS=20.0` in `local` mode and `TAILOR_MODEL` in `cloud` mode while `DualGatekeeper` uses `OLLAMA_NLI_MODEL` / `NLI_JUDGE_MODEL`.
  - `embed_cloud` and `LiteLLMEmbedder` routing `LLM_ROUTE_MODE="local"` to `OLLAMA_EMBEDDING_MODEL` at `$0.00` and `LLM_ROUTE_MODE="cloud"` to `EMBEDDING_MODEL`.
  - Dual-column vector routing & lazy backfill: `LLM_ROUTE_MODE` reads/writes only its matching column (`description_embedding_768` for `local` vs `description_embedding` for `cloud`), and toggling backfills `NULL` rows in the active 14-day `jobs` / 90-day `applied_ledger` windows.
- Benchmark gate verification (when running `LLM_ROUTE_MODE="local"` or `OLLAMA_NLI_MODEL`, required before enabling `AUTO_SUBMIT=true`):
  - Re-run `benchmarks/eval_tailoring_gate.py` against the `n = 200` adversarial suite to confirm Milestone 2 gates (`0` unsupported/exaggerated pass-throughs, `< 15%` false-rejection rate, `< 20%` fallback-to-master rate).
  - Run a live-model geo calibration harness against the 300-JD benchmark on `OLLAMA_MODEL` (note: `benchmarks/eval_geo_calibration.py` currently uses `deterministic_geo_predict` and must be extended with live-model support before treating its output as local-model calibration evidence) to confirm Milestone 3's `>= 95%` auto-eligible precision gate (`>= 0.85` calibrated confidence, `>= 3h` UTC+1 overlap), and verify `PREFILTER_ARCHETYPE_FLOOR=0.55` / `HITL_PREAPPROVAL_GATE=0.72` recall on `ollama/nomic-embed-text`.
- Run full quality gates:
  - `ruff format --check .`
  - `ruff check .`
  - `mypy --strict src playwright_runner benchmarks`
  - `bandit -r src playwright_runner benchmarks -ll`
  - `pytest`
