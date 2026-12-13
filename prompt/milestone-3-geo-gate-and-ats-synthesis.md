# Implementation Plan: Milestone 3 — Calibrated Geo-Gate & Post-Trim ATS Parse Harness

## Goal
Implement the multi-archetype embedding pre-filter, calibrated `GeoEvaluation` gate (with isotonic regression, reliability metrics, and drift monitoring), deterministic WeasyPrint single-column resume synthesis with page-budget trimming (`>= 2` bullets per recent role), and the `eval_geo_calibration.py` + `eval_ats_parsers.py` benchmark harnesses for **Get JUAB (`get-juab` v1.1)**.

---

## Scope & Deliverables

### 1. Multi-Archetype Embedding Pre-Filter & Recall Telemetry (`src/intelligence/prefilter.py`, `src/core/config.py`)
- Add `HITL_PREAPPROVAL_GATE: float = 0.72` to `Settings` (`src/core/config.py`) alongside `PREFILTER_ARCHETYPE_FLOOR = 0.55` to match `seed/archetypes.json`.
- Load target role vectors from `seed/archetypes.json` (`backend_distributed_systems`, `ai_ml_platform`, `fullstack_python_ts`).
- Compute embeddings via `Settings.EMBEDDING_MODEL` (`text-embedding-3-small`) through `LiteLLMRouter` / `BudgetGovernor` spend tracking (`llm_cloud`, `stage="prefilter_embedding"`) and a deterministic/injectable embedder interface for offline unit testing.
- Score sanitized job descriptions by max cosine similarity across archetypes:
  - Enforce `similarity > PREFILTER_ARCHETYPE_FLOOR` (`0.55`, configurable via `Settings`).
  - Flag `hitl_preapproval_eligible = (max_similarity > Settings.HITL_PREAPPROVAL_GATE)` (`0.72`).
  - Emit structured JSON recall telemetry (`trace_id`, `job_id`, `matched_archetype`, `similarity`, `passed_floor`).

### 2. Calibrated Geo-Gate & Drift Monitor (`src/intelligence/geo_gate.py`, `prompts/geo_eval_v1.txt`, `src/core/metrics.py`)
- **`prompts/geo_eval_v1.txt`**: Version-pinned prompt evaluating Nigeria (`UTC+1`) work authorization and synchronous overlap from `<untrusted_job_description>` XML-delimited context (sanitized via `src/intelligence/sanitizer.py` before prompt rendering), returning strict `GeoEvaluation` JSON.
- **Router & Budget Enforcement**: Execute `GeoEvaluation` calls via `LiteLLMRouter` (`src/core/llm_router.py`) with `BudgetGovernor` tracking (`llm_cloud`, `stage="geo_eval"`), handling `BudgetExceededError` / transient errors cleanly (`RETRY`).
- **Isotonic Calibration (`IsotonicCalibrator`)**: Pure-Python Pool Adjacent Violators Algorithm (PAVA) mapping raw confidence scores to monotonically calibrated probabilities, with serialization/deserialization and 95% Wilson confidence intervals per reliability bin.
- **Drift Monitor**: Computes Population Stability Index (PSI) and calibration ECE (Expected Calibration Error) between baseline calibration bins and incoming batches.
- **Routing, Persistence & State Transitions**:
  - `INELIGIBLE` with `calibrated_score >= 0.85` $\rightarrow$ `GEO_REJECTED`.
  - `ELIGIBLE` with `calibrated_score >= 0.85` and `timezone_overlap_hours >= 3.0` $\rightarrow$ `GEO_APPROVED`.
  - `AMBIGUOUS` or `calibrated_score < 0.85` or `timezone_overlap_hours < 3.0` $\rightarrow$ `GEO_REVIEW` (never silent discard; compatible with `src/queue/state_machine.py` `TTL_EXPIRABLE_STATES` 7-day TTL and persisted for `GET /v1/leads/{job_id}/diff` + `POST /v1/leads/{job_id}/geo-review`).
  - Updates Prometheus counter `juab_geo_gate_outcomes_total{verdict}` in `src/core/metrics.py`.

### 3. Deterministic WeasyPrint Synthesis & Page-Budget Fit Loop (`src/synthesis/renderer.py`, `src/synthesis/templates/resume.html.j2`)
- **Single-Column Embedded-Font ATS-Friendly HTML/CSS Template (`src/synthesis/templates/resume.html.j2`)**:
  - Clean single-column layout, bundled/embedded open-source sans-serif font (`@font-face` / `Liberation Sans` or `DejaVu Sans` so WeasyPrint embeds glyphs deterministically across hosts), semantic headings, zero multi-column tables or hidden text.
- **Input Contract & Page-Budget Trimming Loop (`src/synthesis/renderer.py`)**:
  - Accepts `MasterResume` + `list[TailoredBulletDiff]` (supplying `tailored_text` and `relevance_score` per `bullet_id`), guarded by `asyncio.Semaphore(1)` to respect the 4 GB VPS memory budget.
  - Deterministically trims the lowest-relevance bullet (`relevance_score`, tie-breaking deterministically) across non-recent roles first, then recent roles until the rendered PDF fits within `1–2` pages, while **strictly preserving `>= 2` bullets per recent role** (`is_recent=True` in `MasterRole`).
  - **Floor Termination**: If all recent roles are at `2` bullets and non-recent roles are exhausted while still `> 2` pages, terminate cleanly without violating the `>= 2` floor and emit a structured `page_budget_floor_reached` warning.
  - Returns `SynthesizedResume` metadata (rendered PDF bytes/path, page count, retained/trimmed `bullet_id`s, and exact post-trim JSON payload for ATS parse verification).

### 4. Geo Calibration & Post-Trim ATS Parse Benchmarks (`benchmarks/eval_geo_calibration.py`, `benchmarks/eval_ats_parsers.py`, `benchmarks/reports/`)
- **`benchmarks/eval_geo_calibration.py`**:
  - Evaluates `benchmarks/datasets/geo_300.jsonl` across all 4 strata (`explicit_lockout`, `implicit_legal_tax`, `silent_ambiguous`, `eligible`), supporting both deterministic offline mode and `--live-llm` mode.
  - Uses **out-of-fold / stratified k-fold PAVA calibration** to prevent in-sample overfitting when measuring auto-path precision (`>= 95%` on auto-eligible subset), reliability diagram bins with 95% Wilson CIs, ECE, and drift metrics.
  - Reports per-stratum inter-annotator Cohen's $\kappa$, confusion matrices, and `timezone_overlap_hours` checks against `expected_min_overlap_hours`, writing committed JSON and Markdown reports to `benchmarks/reports/`.
- **`benchmarks/eval_ats_parsers.py`**:
  - Extracts text from post-trim PDFs using both `pdfminer.six` and `PyMuPDF` (`fitz`) and scores field-level extraction accuracy (`>= 95%` target) against the exact post-trim tailored JSON (profile contact/name, role titles, companies, dates, retained bullets, skills).
  - Includes a **25-document informational Affinda spot-check** hook (`--affinda` / `AFFINDA_API_KEY` + 25-doc manifest export), gracefully skipped with an informational note when running offline without an Affinda key.

### 5. Unit Tests & Continuous Documentation Sync (`tests/unit/`, `.ai/doc-api.md`, `api/openapi/openapi.yaml`, `.ai/progress-tracker.md`)
- Add unit tests for:
  - Multi-archetype pre-filter (`> 0.55` floor, `> 0.72` pre-approval flag, recall telemetry).
  - Isotonic calibrator (monotonicity, Wilson CIs, drift PSI/ECE) and `GeoGate` 3-way routing (`GEO_APPROVED`, `GEO_REVIEW`, `GEO_REJECTED`).
  - Page-budget trimming loop (`1–2` page convergence, strict `>= 2` bullets per recent role invariant).
  - ATS field-level parse scorer (`pdfminer.six` + `PyMuPDF` against tailored JSON).
- Sync `.ai/doc-api.md`, `api/openapi/openapi.yaml`, and `.ai/progress-tracker.md`.

---

## Verification Plan
1. `ruff format --check .` and `ruff check .`
2. `mypy --strict src benchmarks`
3. `bandit -r src benchmarks -ll` and secured-logging audit
4. `openapi-spec-validator api/openapi/openapi.yaml`
5. `pytest tests/unit -v`
6. `python -m benchmarks.eval_geo_calibration` (verifying `>= 95%` out-of-fold auto-path precision across reliable strata and committed report)
7. `python -m benchmarks.eval_ats_parsers` (verifying `>= 95%` field-level extraction accuracy via `pdfminer.six` and `PyMuPDF` in Docker/Linux or with GTK3/Pango on `PATH`, plus optional `--affinda` 25-doc informational spot-check)

---

## Human-in-the-Loop Checkpoints
1. **Plan Approval**: Confirm this Milestone 3 implementation plan before writing Milestone 3 source code.
2. **Windows WeasyPrint Runtime Note**: Locally on Windows, `.venv` has `weasyprint`, `pdfminer.six`, and `pymupdf` installed, but `weasyprint` raises `OSError: cannot load library 'libgobject-2.0-0'` without GTK3/Pango DLLs on `PATH` (whereas `pdfminer.six` and `PyMuPDF` import natively, and Docker/Linux has full WeasyPrint support). Confirm if you want us to proceed with Milestone 3 implementation (keeping WeasyPrint isolated behind a clean renderer interface so unit tests pass on Windows and full PDF rendering runs in Docker/Linux or once GTK3 is on `PATH`).
