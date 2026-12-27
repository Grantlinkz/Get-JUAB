# Plan: Multi-Resume Profiles & Hybrid Keyword + Embedding Routing

## Goal
Allow the user to upload and manage **up to 5 base resumes** (e.g., *Software Engineer* vs. *AI/ML Engineer*), each tagged with manual or auto-generated **keywords**. When a job is discovered, Get JUAB keeps its calibrated eligibility gate, selects the best-matching confirmed resume profile using **hybrid keyword + embedding ranking**, snapshots that profile onto the job, and tailors **only** that resume's verified bullets through the existing XML sanitizer, `ResumeTailor`, and `DualGatekeeper` so personalization never introduces hallucinations.

---

## Non-Negotiable Invariants
- **Concurrency-Safe Hard Cap**: Maximum of `5` active (non-archived) resume profiles per tenant (`400 Bad Request` / `422` if exceeded), enforced atomically in PostgreSQL using `pg_advisory_xact_lock` during `POST /v1/resumes` to prevent concurrent check-then-act races.
- **Profile Immutability & Snapshot Safety**: Never hard-delete a `resume_profiles` row referenced by `jobs` or `applied_ledger` (soft-delete via `archived_at` instead of `ON DELETE SET NULL` silent fallback). Snapshot the selected `MasterResume` (`matched_profile_snapshot`) onto `jobs` at tailoring time so mid-HITL profile edits or archival never swap the base resume during `POST /v1/leads/{job_id}/approve`.
- **Upload Hardening & Budget Governor**: Enforce `<= 5 MB` file size limits, magic-byte/MIME validation, DOCX ZIP-decompression caps (`<= 20 MB` uncompressed), PDF page caps (`<= 10` pages), `asyncio.Semaphore(1)` parser concurrency bounds (protecting the `768 MB` `juab-core` VPS `mem_limit`), and parser timeouts on uploads. Route all parsing, keyword generation, and embedding calls through `LiteLLMRouter` + `BudgetGovernor` (`resume_parse`, `resume_keywords`, `resume_embed` stages) with a daily parse/keyword call limit and budget warning so repeated uploads cannot silently trip the `$1.10/day` Tier B soft throttle.
- **Zero-Hallucination & Metric Integrity**: Keyword matching only *selects* among confirmed profiles; auto-generated keywords must be strictly entailed by the profile's `skills`, `roles[].title`, and `bullets[].text`; an explicit `extract_bullet_metrics()` helper in `src/intelligence/numeric_validator.py` populates `BulletMetric`s (normalizing unitless counts to `unit="count"` so `min_length=1` always holds) before `DualGatekeeper` (`max_retries=2` + master fallback); and `NFKC` + `sanitize_text` normalization strips PDF/DOCX ligatures and zero-width characters to protect the `>= 95%` WeasyPrint ATS parse gate.
- **Secured Logging**: Never log raw uploaded resume text, parsed `MasterResume` payloads, or candidate PII (`email`, `phone`, `address`). Add `"resume_json"`, `"matched_profile_snapshot"`, `"parsed_resume"`, and `"raw_resume"` to `_SENSITIVE_KEY_FRAGMENTS` in `src/core/logging.py`. Log only `profile_id`, `bullet_count`, `matched_keywords`, and similarity scores.
- **Continuous Doc Sync**: Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` alongside every schema, endpoint, or DB contract change.
- **Fallback Compatibility**: If no active, confirmed custom profiles exist in `resume_profiles`, the pipeline seamlessly falls back to `seed/master_resume.json`.

---

## Architecture & Implementation Steps

### 1. Database Schema & Migration (`migrations/versions/0009_resume_profiles.py`, `src/core/db.py`)
- Create `resume_profiles` table:
  - `profile_id` (`UUID`, PK)
  - `name` (`String(120)`, e.g., `"Software Engineer"`)
  - `version` (`Integer`, default `1`)
  - `keywords` (`JSONB`, list of normalized lowercase keyword/phrase strings)
  - `resume_json` (`JSONB`, validated `MasterResume` schema with immutable `bullet_id`s)
  - `is_active` (`Boolean`, default `True`)
  - `is_confirmed` (`Boolean`, default `False` — user confirms parsed bullets & keywords before production routing/tailoring)
  - `archived_at` (`DateTime(timezone=True)`, nullable — soft-delete timestamp)
  - `embedding_1536` (`Vector(1536)`, nullable) & `embedding_768` (`Vector(768)`, nullable) for dual-mode `cloud`/`local` embedding routing
  - `created_at`, `updated_at` (`DateTime(timezone=True)`)
- Alter `jobs` table:
  - Add `matched_profile_id` (`UUID`, nullable FK -> `resume_profiles.profile_id`, `ON DELETE RESTRICT`)
  - Add `matched_keywords` (`JSONB`, default `[]`)
  - Add `matched_profile_snapshot` (`JSONB`, nullable — frozen `MasterResume` snapshot captured at tailoring time for crash-safe HITL PDF re-renders)
- Add SQLAlchemy ORM model `ResumeProfileRow` and update `JobRow` in `src/core/db.py`.

### 2. Pydantic Schemas (`src/core/schemas/domain.py`, `src/core/schemas/fixtures.py`, `src/interfaces/leads.py`)
- Add `ResumeProfileSpec`, `ResumeProfileCreate`, `ResumeProfileUpdate`, and `ResumeProfileSummary` (`StrictModel`, `extra="forbid"`).
- Extend `JobSpec` with optional `matched_profile_id: UUID | None = None` and `matched_keywords: list[str] = Field(default_factory=list)`.
- Extend `LeadDiffResponse` with `matched_profile_name: str | None = None`, `matched_keywords: list[str] = Field(default_factory=list)`, and `matched_profile_snapshot: MasterResume | None = None` (full base resume used for that job, preserved even if the profile is later replaced or archived).

### 3. Resume Upload Parser & Keyword Auto-Generator (`src/intelligence/resume_parser.py`, `src/intelligence/numeric_validator.py`, `src/core/logging.py`, `pyproject.toml`)
- Add `python-docx` to `pyproject.toml` alongside `PyMuPDF` / `pdfminer.six`.
- Support uploading `.pdf`, `.docx`, `.txt`, or `.json` (`MasterResume`) with strict input hardening (`<= 5 MB` max size, magic-byte/MIME verification, `asyncio.Semaphore(1)` concurrency guard, and `asyncio.wait_for` extraction timeout):
  - **PDF**: Reject files with `> 10` pages, then extract text via `PyMuPDF` / `pdfminer.six`.
  - **DOCX**: Inspect `zipfile.ZipFile.infolist()` and reject malformed or oversized ZIP payloads (`> 20 MB` total uncompressed size) before extracting text via `python-docx`.
  - **JSON**: Validate directly as `MasterResume`.
  - **Unstructured text (PDF/DOCX/TXT)**: Apply Unicode `NFKC` + `sanitize_text` normalization (stripping ligatures/control/zero-width characters), parse into `MasterResume` JSON via `LiteLLMRouter` (`CLOUD_MINI_MODEL` / `OLLAMA_MODEL`) with `BudgetGovernor` tracking (`stage="resume_parse"`) and daily parse-rate guard, assign deterministic `bullet_id`s (`prof_<short>_b01`, etc.), and run `extract_bullet_metrics()` in `src/intelligence/numeric_validator.py` (reusing `_NUMBER_UNIT_RE` / `_extract_metric_tokens` and normalizing unitless counts to `unit="count"`) to populate `BulletMetric`s before `MasterResume` Pydantic validation.
  - **Recent-Role Bullet Guard**: If a parsed recent role has `< 2` bullets (which `MasterRole._validate_recent_role_bullets` rejects), downgrade `is_recent=False` with a UI warning or require the user to split/add bullets in `/resumes` before setting `is_confirmed=True`.
  - **Identity Consistency Check**: Compare parsed `MasterResume.profile` (`email`, `utc_offset_hours`) against `seed/candidate_facts.json` and return a non-blocking warning if mismatched.
- **Secured Logging Redaction**: Add `"resume_json"`, `"matched_profile_snapshot"`, `"parsed_resume"`, and `"raw_resume"` to `_SENSITIVE_KEY_FRAGMENTS` in `src/core/logging.py`.
- **Entailed Keyword Auto-Generation**:
  - Extract skills/titles deterministically and optionally enrich with up to 10–15 concise search keywords via `LiteLLMRouter` (`stage="resume_keywords"`), constrained to terms explicitly entailed by the resume's `skills`, `roles[].title`, and `bullets[].text`, merged with any user-supplied manual keywords.
- Mark uploaded non-JSON resumes `is_confirmed=False` until the user reviews/confirms the parsed bullets and keywords in `juab-web`.

### 4. Gate vs. Rank Separation & Hybrid Profile Router (`src/intelligence/prefilter.py`, `src/intelligence/embedding_backfill.py`)
- **Separate Eligibility Gating from Profile Selection**:
  - Keep `MultiArchetypePrefilter` (`PREFILTER_ARCHETYPE_FLOOR`, `HITL_PREAPPROVAL_GATE`, and `JobRow.archetype` for `RETRY` recovery and `GET /v1/leads?archetype=...`) as the calibrated eligibility gate so the hybrid blend does not distort calibrated thresholds.
  - Add `ResumeProfileRouter` to **rank and select** the best active, confirmed, non-archived profile (`is_active=True`, `is_confirmed=True`, `archived_at IS NULL`) for jobs that pass the pre-filter:
    - **Keyword Score**: Case-insensitive word/phrase boundary matching of JD title + sanitized description against `profile.keywords` (weighted higher for title hits).
    - **Semantic Score**: Cosine similarity between the JD embedding (reusing `PrefilterResult.job_embedding` / persisted `JobRow` active embedding so **zero extra per-job embedding calls** are made) and the profile's active embedding (`embedding_1536` / `embedding_768`, built from `name` + `keywords` + `profile.headline` + `skills`).
    - **Combined Score**: Weighted blend (`0.65 * semantic_score + 0.35 * keyword_score`) used solely to rank candidate profiles and record `matched_profile_id` + `matched_keywords`.
- **Dual-Mode Embedding Lifecycle**:
  - Compute the active embedding at upload/update time via `LiteLLMRouter` (`stage="resume_embed"`). If `LLM_ROUTE_MODE=local` and Workstation Ollama is offline, save the profile with `embedding_768=None` (or fail over to cloud per `LLM_ROUTE_MODE` policy) and backfill asynchronously.
  - Re-compute embeddings whenever `PATCH /v1/resumes/{profile_id}` or `POST /v1/resumes/{profile_id}/keywords` modifies `name`, `keywords`, or `resume_json`.
  - Extend `backfill_active_embeddings` in `src/intelligence/embedding_backfill.py` to cover `resume_profiles` alongside `jobs` and `applied_ledger`.
- Retain `seed/archetypes.json` + `seed/master_resume.json` fallback when no active, confirmed `resume_profiles` exist.

### 5. Pipeline & HITL Integration (`src/worker.py`, `src/interfaces/leads.py`, `src/interfaces/telegram_bot.py`)
- **`src/worker.py`**:
  - During pre-filter/triage, run `ResumeProfileRouter` (after `MultiArchetypePrefilter` eligibility passes, reusing `pre.job_embedding`) and persist `matched_profile_id` and `matched_keywords` on `JobRow`.
  - In `TAILORED` / `VERIFIED` stages, load `MasterResume` from `matched_profile_id` (or `seed/master_resume.json` if `None`), persist `matched_profile_snapshot` on `JobRow`, and pass it to `ResumeTailor` and `ResumeSynthesizer`.
  - In `VERIFIED` / `RETRY` Playwright submission, resolve `email` and `phone` for `build_screening_answers()` from `job.matched_profile_snapshot.profile` first (falling back to `seed/master_resume.json`).
- **`src/interfaces/leads.py`**:
  - In `GET /v1/leads/{job_id}/diff` and `POST /v1/leads/{job_id}/approve` (`_rerender_pdf_for_job`), resolve `MasterResume` from `job.matched_profile_snapshot` first (falling back to `job.matched_profile_id`, then `seed/master_resume.json`), normalize `job.pdf_path` to stay relative to `artifacts_dir` (matching `worker.py` and `playwright_runner` `/app/artifacts` contract), and include `matched_profile_name`, `matched_keywords`, and `matched_profile_snapshot` in `LeadDiffResponse`.
  - Add `GET /v1/leads/{job_id}/pdf` (Tailscale-only `FileResponse` / streaming endpoint serving `job.pdf_path`, resolving `(artifacts_dir / job.pdf_path).resolve()` and asserting `.is_relative_to(artifacts_dir.resolve())` with `Content-Disposition: inline; filename="resume.pdf"` and `X-Content-Type-Options: nosniff`) so the user can view/download the exact tailored PDF safely.
- **`src/interfaces/telegram_bot.py`**:
  - Include `matched_profile_name` and `matched_keywords` (PII-free) in `TelegramLeadSummary`.

### 6. Resume Management REST API (`src/interfaces/resumes.py`, `src/main.py`)
- `GET /v1/resumes`: List all non-archived resume profiles (max 5), their keywords, `version`, `is_confirmed`, `is_active`, and bullet counts.
- `POST /v1/resumes`: Multipart upload (`.pdf`/`.docx`/`.txt`/`.json`, `<= 5 MB`) + `name` + optional `keywords` + `auto_generate_keywords: bool = True`. Uses `pg_advisory_xact_lock` to enforce max-5 active profile cap.
- `PUT /v1/resumes/{profile_id}`: In-place multipart file replacement (`.pdf`/`.docx`/`.txt`/`.json`, `<= 5 MB`) with optional `name`, `keywords`, and `auto_generate_keywords`. Keeps `profile_id`, increments `version`, runs the same parser/metric-extraction/hardeners, resets `is_confirmed=False` for non-JSON uploads, and re-computes the active embedding (historical `jobs.matched_profile_snapshot` remains untouched).
- `POST /v1/resumes/{profile_id}/keywords`: Regenerate or update entailed keywords and re-compute active profile embedding.
- `PATCH /v1/resumes/{profile_id}`: Update `name`, `keywords`, `is_active`, `is_confirmed`, or edited `resume_json` bullets; increments `version` and re-computes embedding.
- `DELETE /v1/resumes/{profile_id}`: Soft-delete (`archived_at = now()`, `is_active = False`) if referenced by `jobs` or `applied_ledger` (freeing its slot in the 5-profile cap); hard-delete only if unreferenced.
- Register router in `src/main.py` and sync `.ai/doc-api.md` + `api/openapi/openapi.yaml`.

### 7. `juab-web` Dashboard UI (`web/src/app/resumes/page.tsx`, `web/src/app/leads/[job_id]/page.tsx`)
- Add **`/resumes`** route (dark `slate`/`emerald`/`amber`/`rose` tokens per `.ai/ui-context.md`):
  - Upload form (up to 5 active slots shown, e.g., `2 / 5 profiles used`).
  - Per-profile **Replace Resume** (in-place file re-upload via `PUT /v1/resumes/{profile_id}`) and **Delete** (`DELETE /v1/resumes/{profile_id}`) actions.
  - Editable keyword chip input + "Auto-generate keywords" action.
  - Parsed bullet review, recent-role `< 2` bullet / `candidate_facts.json` mismatch warnings, and "Confirm Ground Truth" button before activating a profile.
  - Visible warning banner on `/resumes` and `/` when unconfirmed profiles exist (`is_confirmed=False`) and `seed/master_resume.json` fallback is active.
- Update **`/leads/[job_id]`** diff view to display:
  - Which resume profile was matched and which keywords triggered it.
  - Tabs / side-by-side preview for the **Base Resume Used** (`matched_profile_snapshot`), the **Per-Bullet Tailored Diff**, and the **Rendered Tailored PDF** (`GET /v1/leads/{job_id}/pdf`).

---

## Verification Plan
1. **Unit & Integration Tests (`tests/unit/test_resume_profiles.py`, `tests/unit/test_profile_routing.py`)**:
   - Enforce max-5 active profile cap including concurrent `POST /v1/resumes` race (`422`/`400` on 6th).
   - Reject oversized (`> 5 MB`), invalid magic-byte, DOCX ZIP-bomb (`> 20 MB` uncompressed), or `> 10`-page PDF uploads; verify `BudgetGovernor` records `resume_parse`, `resume_keywords`, and `resume_embed` spend and enforces daily parse-rate limits.
   - Verify `extract_bullet_metrics()` populates non-empty `BulletMetric.unit` (`"count"` for unitless integers) on parsed text, `NFKC` + `sanitize_text` strips ligatures, and `MasterRole` recent-role bullet handling works as specified.
   - Verify `MultiArchetypePrefilter` eligibility gating + `ResumeProfileRouter` ranking reuses `PrefilterResult.job_embedding` (zero extra per-job embedding calls) and selects the AI resume for AI/ML JDs and the SWE resume for web/backend JDs.
   - Verify `PipelineRunner.process_job` uses `matched_profile_snapshot.profile` `email`/`phone` in `build_screening_answers()`, and `src/core/logging.py` redacts `resume_json` and `matched_profile_snapshot`.
   - Verify `matched_profile_snapshot` preserves the exact base `MasterResume` on `POST /v1/leads/{job_id}/approve` and `GET /v1/leads/{job_id}/diff` even if the source profile is later replaced (`PUT`), edited (`PATCH`), or archived (`DELETE`).
  - Verify `DELETE /v1/resumes/{profile_id}` frees the 5-profile slot for subsequent `POST /v1/resumes` uploads, and `PUT /v1/resumes/{profile_id}` replaces the resume in-place while incrementing `version`.
  - Verify `GET /v1/leads/{job_id}/pdf` serves the rendered tailored PDF and rejects path-traversal outside `artifacts_dir`.
   - Verify `ResumeTailor` + `DualGatekeeper` anchor strictly to the selected profile's `bullet_id`s and block hallucinated skills/metrics.
   - Verify `backfill_active_embeddings` on `resume_profiles` and `seed/master_resume.json` fallback when no profiles exist.
2. **Quality Gates**:
   - `ruff format --check .`
   - `ruff check .`
   - `mypy --strict src playwright_runner benchmarks`
   - `bandit -r src playwright_runner benchmarks -ll`
   - `pytest`
   - `npm run build` in `web/`
