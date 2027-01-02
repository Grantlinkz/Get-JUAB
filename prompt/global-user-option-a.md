# Plan: Global User Configuration (Option A — Single-Tenant)

## Goal
Remove Nigeria / `UTC+1` (`Africa/Lagos`) hardcoding so any single-tenant user anywhere in the world can configure their own country, IANA timezone, working hours, work authorization map, currency/salary expectations, and optional regional job-board connectors via `.env` and `seed/candidate_facts.json`—without breaking existing defaults or security invariants.

---

## Non-Negotiable Invariants
- **Backward-Compatible Defaults**: Default values preserve current behavior (`CANDIDATE_TIMEZONE="Africa/Lagos"`, `CANDIDATE_COUNTRY="NG"`, `GEO_MIN_TIMEZONE_OVERLAP_HOURS=3.0`) unless overridden in `.env` or `candidate_facts.json`.
- **Prompt-Injection Defense**: Candidate profile parameters interpolated into `prompts/geo_eval_v1.txt` come strictly from trusted config / `candidate_facts.json`; untrusted job descriptions remain isolated inside `<untrusted_job_description>...</untrusted_job_description>`.
- **Calibrated Geo-Gate Awareness**: `IsotonicCalibrator` is calibrated on a `UTC+1`/Nigeria benchmark. When `CANDIDATE_TIMEZONE != "Africa/Lagos"` or `CANDIDATE_COUNTRY != "NG"` (and no custom calibrator is supplied), `GeoGate` should default to `raw_cloud_v1` rather than applying mismatched PAVA bins. To preserve the `Get JUAB Implementation Plan.pdf` `>= 95%` auto-path precision gate, keep `AUTO_SUBMIT=False` (or require explicit calibration) when running uncalibrated `raw_cloud_v1` for non-`NG` regions, and consider routing borderline `ELIGIBLE` leads with `raw_confidence < 0.90` to `GEO_REVIEW` until a local calibration set is fit.
- **Secured Logging**: Never log candidate PII (`email`, `phone`, `address`, salary bands) or full `candidate_facts.json` payloads. Log only non-PII config metadata (`candidate_timezone`, `candidate_country`, `min_overlap_hours`).
- **Continuous Doc Sync**: Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` alongside any schema, DB contract, or endpoint changes.
- **Quality Gates**: `ruff format --check .`, `ruff check .`, `mypy --strict src playwright_runner benchmarks`, `bandit -r src playwright_runner benchmarks -ll`, and `pytest` must all pass.

---

## Architecture & Implementation Steps

### 1. Configuration & `.env.example` (`src/core/config.py`, `.env.example`)
- Add global candidate settings to `Settings`:
  - `CANDIDATE_COUNTRY: str = Field(default="NG", min_length=2, max_length=2)` (ISO 3166-1 alpha-2, or country name)
  - `CANDIDATE_TIMEZONE: str = Field(default="Africa/Lagos")` (validated via `zoneinfo.ZoneInfo` in a Pydantic validator)
  - `CANDIDATE_WORKING_HOURS: str = Field(default="09:00-18:00")`
  - `GEO_MIN_TIMEZONE_OVERLAP_HOURS: float = Field(default=3.0, ge=0.0, le=24.0)`
  - Keep `GEO_MIN_UTC1_OVERLAP_HOURS` as a deprecated alias/fallback (or sync via `model_validator`) so existing `.env` files do not fail `_StrictDotEnvSettingsSource` validation.
  - `ENABLED_NICHE_BOARDS: tuple[str, ...] | list[str]` (or `str` normalized via a Pydantic `field_validator` supporting both comma-separated `.env` strings and JSON arrays; defaulting to `("trulyremotework", "trulyremote", "myjobmag", "jobberman")` for backward compatibility or configurable per-region opt-in).
- Update `.env.example` with documented global defaults.

### 2. Candidate Facts & Seed Templates (`src/core/schemas/fixtures.py`, `seed/candidate_facts.json`, `seed/master_resume.json`)
- Refactor `DesiredSalaryRange` in `src/core/schemas/fixtures.py` so `fx_rate_ngn_per_usd`, `ngn_annual_min`, and `ngn_annual_max` are optional (preserving strict validation when NGN fields are supplied, while allowing generic `local_currency` / `annual_min` / `annual_max` or USD-only bands for any `currency_preference`).
- Document/generalize `seed/candidate_facts.json` so `work_authorization_by_country`, `desired_salary_range`, and `preferred_regions` are generic.
- Add a small loader helper (or extend `load_candidate_facts()` in `src/worker.py` / `src/core/candidate_profile.py`) that safely reads `work_authorization_by_country`, `willingness_to_relocate`, and `location`/`timezone` from `seed/candidate_facts.json` (with `Settings` fallback) without logging PII, and emits a non-PII startup warning if `CANDIDATE_TIMEZONE` / `CANDIDATE_COUNTRY` in `.env` diverges from `candidate_facts.json`.

### 3. Parameterized Geo-Gate Prompt & Routing (`prompts/geo_eval_v1.txt`, `src/intelligence/geo_gate.py`, `src/core/schemas/domain.py`)
- Convert `prompts/geo_eval_v1.txt` into a safe template using placeholders:
  - `{candidate_country}`, `{candidate_timezone}`, `{candidate_working_hours}`, `{min_overlap_hours}`
  - `{work_authorization_summary}` (derived from `candidate_facts.json` `work_authorization_by_country` + `visa_sponsorship_required`)
  - `{preferred_regions}`
  - Escape literal JSON braces (`{{` / `}}`) or use `string.Template` / targeted token replacement so the trailing JSON schema example does not raise `KeyError`, and sanitize `{}` in interpolated `candidate_facts.json` values.
  - Instruct the model to account for seasonal DST when computing synchronous overlap against the candidate's IANA timezone (`{candidate_timezone}`).
- Update `GeoGate` in `src/intelligence/geo_gate.py`:
  - Render the system prompt dynamically from `Settings` + `candidate_facts.json` at initialization/evaluation time.
  - Use `self._settings.GEO_MIN_TIMEZONE_OVERLAP_HOURS` in `route_evaluation()`.
  - Bypass the Nigeria-specific `IsotonicCalibrator` when `CANDIDATE_TIMEZONE != "Africa/Lagos"` or `CANDIDATE_COUNTRY != "NG"` unless a custom calibrator artifact is explicitly provided.
- Update `GeoEvaluation` docstring in `src/core/schemas/domain.py` (`UTC+1` -> configured candidate timezone). Note: `benchmarks/eval_geo_calibration.py` remains scoped to the Nigeria/`UTC+1` baseline benchmark.

### 4. Generalized Daily Interrupt Timezone (`src/interfaces/telegram_bot.py`, `src/core/db.py`, `migrations/versions/0010_global_candidate_profile.py`)
- In `src/interfaces/telegram_bot.py`:
  - Replace hardcoded `LAGOS_TZ` / `current_lagos_date()` with `get_candidate_tz(timezone_name: str)` and `current_local_date(timezone_name, now=...)` using `zoneinfo.ZoneInfo(settings.CANDIDATE_TIMEZONE)` (keeping `current_lagos_date` as a thin deprecated wrapper if needed for test/import compatibility, or updating callers & tests).
- Database & Migration (`migrations/versions/0010_global_candidate_profile.py`, `src/core/db.py`):
  - Rename `telegram_interrupt_log.lagos_date` -> `local_date` (and index `ix_telegram_interrupt_log_lagos_date` -> `ix_telegram_interrupt_log_local_date`).
  - Update `TelegramInterruptLogRow` in `src/core/db.py` and queries in `src/interfaces/telegram_bot.py`.

### 5. Regional Connector Toggles (`src/ingestion/polite_crawlers.py`, `src/worker.py`)
- Allow `ENABLED_NICHE_BOARDS` in `Settings` to control which Tier A polite crawlers run (e.g., `trulyremotework`, `trulyremote` globally; `jobberman`, `myjobmag` optional for Nigeria/West Africa).

### 6. Web UI & API Metadata (`src/interfaces/observability.py`, `src/main.py`, `web/src/app/layout.tsx`, `web/src/app/leads/[job_id]/page.tsx`, `web/src/lib/types.ts`)
- Expose `candidate_timezone` and `candidate_country` in `/healthz` (`HealthResponse`) and/or `/v1/observability/summary` (`ObservabilitySummary`) as non-PII operational metadata.
- In `juab-web`, fetch `candidate_timezone` from the backend API at runtime (rather than relying on build-time `NEXT_PUBLIC_*` env vars that bake `UTC+1` into Docker images).
- Update `web/src/app/layout.tsx` (`Tailscale HITL · {timezone}`) and `web/src/app/leads/[job_id]/page.tsx` (`Timezone Overlap:` instead of hardcoded `UTC+1 Overlap:`).

### 7. Documentation & OpenAPI Sync (`.ai/doc-api.md`, `api/openapi/openapi.yaml`, `.ai/progress-tracker.md`)
- Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` for any schema/DB/endpoint changes (`local_date`, `candidate_timezone` metadata, updated `GeoEvaluation` description).
- Update `.ai/progress-tracker.md` with session notes.

---

## Verification Plan
1. **Unit & Integration Tests**:
   - Update and expand `tests/unit/test_config.py` (validate `CANDIDATE_TIMEZONE`, invalid timezone rejection, `GEO_MIN_UTC1_OVERLAP_HOURS` backward-compat alias).
   - Add tests in `tests/unit/test_geo_gate.py` (or existing geo-gate test suite) verifying prompt rendering for non-Nigeria profiles (e.g., `America/New_York` / `US`, `Europe/Berlin` / `DE`) and raw-confidence fallback when non-default region is active.
   - Update `tests/unit/test_telegram_and_drain.py` to test `current_local_date` across multiple timezones (e.g., `Africa/Lagos`, `America/New_York`, `Asia/Tokyo`).
2. **Quality & Security Gates**:
   - `ruff format --check .`
   - `ruff check .`
   - `mypy --strict src playwright_runner benchmarks`
   - `bandit -r src playwright_runner benchmarks -ll`
   - `pytest`
3. **Git Commits**:
   - Commit incrementally with conventional commit prefixes (`feat:`, `docs:`, `tests:`), at least 2 commits for the session.
