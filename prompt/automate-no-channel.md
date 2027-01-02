# Implementation Plan: End-to-End `NO_CHANNEL` Automation & Universal Channel Resolution

## Goal

Eliminate `NO_CHANNEL` dead-ends in `get-juab`—achieving Aremu-like (`aremu.ai/jobs`) "one-tap / zero dead-end" application coverage—by adding a multi-stage **Channel Resolution & Universal Form-Fill Pipeline** before a lead enters `NO_CHANNEL`, fixing existing `mailto:` / off-site redirect drops, expanding deterministic ATS playbooks (`workable`), adding a split-boundary `generic_form` playbook (`juab-playwright` schema extraction + `juab-worker` field mapping), and periodically re-sweeping the `NO_CHANNEL` backlog with backoff.

---

## Non-Negotiable Invariants

1. **No CAPTCHA Bypass**: Any CAPTCHA encountered during `ChannelResolver`, `workable`, or `generic_form` MUST route to `CAPTCHA_PAUSED` for manual completion via `handoff_url`.
2. **Egress-Only `juab-playwright` Isolation**: All DOM rendering and form-schema extraction stay inside `juab-playwright` with the existing SSRF IP/hostname blocklist intact (`juab-core`, `juab-db`, `127.0.0.0/8`, RFC 1918, `169.254.0.0/16`, Tailscale CGNAT blocked). `juab-playwright` MUST remain secret-free, DB-free, and `seed/`-free—all `LiteLLM`, `BudgetGovernor`, `candidate_facts.json`, and `master_resume.json` access stays strictly inside `juab-core` / `juab-worker`.
3. **`AUTO_SUBMIT=False` Default, `generic_form` Handoff-Only, & HITL Cap**: `generic_form` **hard-enforces `auto_submit=False`** (always routes to `READY_TO_SUBMIT` + `handoff_url`, never eligible for Phase 3 `AUTO_SUBMIT=True` fast-path) and is gated behind `GENERIC_FORM_ENABLED` (`False` default until Phase 2 dry-run passes; documented in `ADR-010`). Tier A ATS leads are prioritized within the `<= 12/day` `CANDIDATE_TIMEZONE` HITL interrupt cap.
4. **Deliverability, Dedup & Cooldown Protection**: Never guess unverified email addresses. Only assign `resend_email` from extracted `mailto:`/hiring emails that pass `BounceSuppressionRow` checks and (for search-enriched domains) MX record validation. External `redirect_url`s must pass SSRF validation and **3-layer dedup** (`applied_ledger`, `canonical_url`, 14-day `employer_entity` cooldown) before re-routing.
5. **Budget Governor (`<= $50/mo`)**: `CHANNEL_RESOLVER_ENABLE_SEARCH` defaults to `False`. Tier B search enrichment and `generic_form` LLM field mapping run inside `juab-worker` gated by `SpendLedger` / `BudgetGovernor` and `serper_cache` (24h TTL).
6. **Secured Logging & Doc Sync**: Zero PII/secrets in logs (`structlog` JSON with `trace_id` and `job_id`), and continuous sync of `.ai/doc-api.md`, `api/openapi/openapi.yaml`, and `.ai/progress-tracker.md`.

---

## Scope & Architecture

### Stage 1: Fix Immediate `mailto:` & Off-Site Redirect Re-Routing (`AtsRpcClient`)
Currently in `src/execution/ats_rpc_client.py` (`submit_application`), when `juab-playwright` returns `status == "NO_CHANNEL"` with a `redirect_url`, `mailto:` sets `job.recipient_email` and `channel="resend_email"` **but still transitions the job to `JobState.NO_CHANNEL`**, and external `https://` redirects are not re-evaluated against `infer_ats_platform`.

- **Changes**:
  - In `src/execution/ats_rpc_client.py`:
    - Persist `job.handoff_url = rpc_result.handoff_url` whenever `READY_TO_SUBMIT` or `CAPTCHA_PAUSED` returns a `handoff_url`.
    - When `rpc_result.status == "NO_CHANNEL"` and `redirect_url` starts with `mailto:`:
      - Parse and normalize the email address; validate syntax and check `BounceSuppressionRow`.
      - If not suppressed, set `job.recipient_email`, `job.approved_at = None`, and transition to `JobState.AWAITING_APPROVAL` with `channel="resend_email"` (and `stage="ats_rpc_mailto_reroute"`).
      - If suppressed or invalid, transition to `JobState.NO_CHANNEL` (`stage="ats_rpc_mailto_suppressed"`).
    - When `rpc_result.status == "NO_CHANNEL"` and `redirect_url` is an `http(s)://` URL:
      - Validate `redirect_url` against SSRF rules and canonicalize via `canonicalize_url(redirect_url)`.
      - Re-run 3-layer dedup (`applied_ledger` / `canonical_url` / `employer_entity` cooldown) on the resolved URL; if already applied, transition to `JobState.DUPLICATE_APPLIED`.
      - Call `infer_ats_platform(...)`. If a supported `AtsPlatform` is matched, update `job.canonical_url`, `job.ats_platform`, reset `job.approved_at = None`, and transition to `JobState.AWAITING_APPROVAL` with `channel="playwright_ats"` (`stage="ats_rpc_redirect_reroute"`).
      - Otherwise transition to `JobState.NO_CHANNEL` and persist `redirect_url` in `job.reconcile_notes` for downstream `ChannelResolver` or manual handoff.
  - Update `VALID_TRANSITIONS[JobState.SUBMITTING]` in `src/queue/state_machine.py` to permit `SUBMITTING -> AWAITING_APPROVAL` and `SUBMITTING -> DUPLICATE_APPLIED`.

### Stage 2: Pre-`NO_CHANNEL` `ChannelResolver` (`src/intelligence/channel_resolver.py`)
Invoke `ChannelResolver.resolve(...)` inside `PipelineRunner.process_job()` (`src/worker.py`) whenever `infer_submission_channel(row.canonical_url, row.recipient_email)` returns `None`, **before** transitioning to `JobState.NO_CHANNEL`.

- **Resolution Cascade (Deterministic -> Rendered DOM -> Budgeted Search)**:
  1. **Sanitized JD Scan**: Extract `mailto:` links, embedded ATS URLs (`greenhouse.io`, `lever.co`, `ashbyhq.com`, `apply.workable.com`), and role-based hiring emails (`jobs@`, `careers@`, `hiring@`, `talent@`, `recruiting@`, `hr@`) from `raw_description_sanitized`, filtering out `noreply@`, `support@`, `privacy@`, and `BounceSuppressionRow`.
  2. **Rendered DOM & Iframe Inspection (`juab-playwright` `POST /rpc/render`, `<= 10s` timeout/page)**:
     - Fetch sanitized HTML of `canonical_url` (and up to 1 same-origin `/careers` or `/contact` link if no channel is found on the landing page).
     - Inspect `<iframe src>`, `<a href>`, and `<form action>` tags for:
       - Embedded ATS URLs (`infer_ats_platform`) -> `channel="playwright_ats"`, update `canonical_url` & `ats_platform` (after 3-layer dedup check).
       - `mailto:` / hiring emails -> `channel="resend_email"`, set `recipient_email`.
       - Native `<form>` or primary `"Apply"` / `"Apply Now"` CTA (when `GENERIC_FORM_ENABLED=true` and no dedicated ATS matches) -> `channel="playwright_ats"`, `ats_platform="generic_form"`.
  3. **Budget-Governed Cached Search + MX Check (Optional Fallback)**:
     - If `CHANNEL_RESOLVER_ENABLE_SEARCH=true` and `BudgetGovernor` allows Tier B spend, query `serper_cache` / Serper for `"<company_name>" ("careers@" OR "jobs@" OR "greenhouse.io" OR "lever.co" OR "ashbyhq.com" OR "apply.workable.com")`.
     - For any discovered email domain, verify MX records exist before setting `channel="resend_email"`.
- **ATS Platform Persistence (`JobRow.ats_platform`)**:
  - Add nullable `ats_platform` (`String(32)`) and `channel_checked_at` (`DateTime(timezone=True)`) to `JobRow` via Alembic migration so `PipelineRunner.process_job()` dispatches `generic_form` (and `workable`) deterministically without relying solely on `infer_ats_platform(job.canonical_url)`.

### Stage 3: `Workable` Playbook + Split-Boundary `generic_form` Playbook
Expand `AtsPlatform` so common career-page forms no longer fall into `NO_CHANNEL`:

1. **`Workable` Playbook (`playwright_runner/playbooks/workable.py`)**:
   - `apply.workable.com` is already in `_ATS_SLUG_HOSTS` (`src/queue/employer.py`).
   - Add `"workable"` to `AtsPlatform` (`src/queue/employer.py`, `src/execution/ats_rpc_client.py`, `playwright_runner/playbooks/base.py`, `src/ingestion/freshness.py`, `src/ingestion/polite_crawlers.py`).
   - Implement deterministic form fill, resume PDF upload, screening question detection (`PAUSED_QUESTION`), `CAPTCHA_PAUSED`, `BOT_BLOCKED`, and `READY_TO_SUBMIT` / `SUBMITTED` in `playwright_runner/playbooks/workable.py`.

2. **Split-Boundary `generic_form` Playbook (`playwright_runner/playbooks/generic_form.py` + `src/execution/generic_form_mapper.py`)**:
   - Add `"generic_form"` to `AtsPlatform` (opt-in via `GENERIC_FORM_ENABLED`, handoff-only `auto_submit=False` hard-enforced).
   - **Step A — Form Schema Extraction (`juab-playwright` `POST /rpc/extract-form`)**:
     - Navigate to `target_url` (clicking an initial `"Apply"` / `"Apply Now"` button if needed, capped at 1 navigation hop within the SSRF-checked origin), detect `CAPTCHA_PAUSED` / `BOT_BLOCKED`, and return visible inputs (`label`, `name`, `id`, `type`, `required`, `options`, `is_file_upload`).
   - **Step B — Field Mapping (`juab-worker` `src/execution/generic_form_mapper.py`)**:
     - Deterministic match first against `seed/candidate_facts.json` (name, email, phone, LinkedIn, GitHub, portfolio, location, salary, notice period, resume PDF).
     - For unrecognized required fields: if `GENERIC_FORM_LLM_MAPPING=true` and `BudgetGovernor` permits spend, map via `LiteLLM` (`LLM_ROUTE_MODE`) with `candidate_facts.json` + `master_resume.json` (wrapped in XML delimiters); if a required question cannot be answered from `candidate_facts.json`, transition directly to `PAUSED_QUESTION` (`missing_question`) so the user answers once in `juab-web` (`persist_to_facts`).
   - **Step C — Deterministic Fill & Handoff (`juab-playwright` `POST /rpc/submit`, `ats_platform="generic_form"`)**:
     - `juab-playwright` receives the pre-resolved `screening_answers`, fills fields, uploads tailored PDF, captures pre-submit screenshot, and **always** returns `READY_TO_SUBMIT` + `handoff_url` (rejecting `auto_submit=True` for `generic_form`).

### Stage 4: `NO_CHANNEL` Backlog Re-Sweeper & API / UI Integration
- **Worker Sweep (`src/worker.py`)**: Add `sweep_no_channel_backlog(session)` running periodically (bounded batch size, e.g. `10` leads/tick) on `NO_CHANNEL` leads where `channel_checked_at IS NULL` or older than `24h` (before their 7-day `EXPIRED` TTL), yielding to queued `/rpc/submit` jobs so `juab-playwright`'s single `asyncio.Semaphore(1)` is never starved.
- **API Endpoint (`src/interfaces/leads.py`)**: Add `POST /v1/leads/resolve-no-channel` (Tailscale Admin) to trigger an on-demand `ChannelResolver` sweep and return counts (`checked`, `resolved_ats`, `resolved_email`, `still_no_channel`).
- **UI (`web/src/app/leads/[job_id]/page.tsx`)**: Add a `"Re-check Channel"` button in the `NO_CHANNEL` panel alongside the existing manual channel / manual reconcile controls.
- **Observability (`src/interfaces/observability.py` / Prometheus)**: Add `juab_channel_resolver_outcomes_total{outcome}` counter (`resolved_ats`, `resolved_email`, `resolved_generic_form`, `no_channel`).

---

## Files to Create / Modify

| File | Change |
| :--- | :--- |
| `migrations/versions/0012_channel_resolver_fields.py` | **New**: Add nullable `ats_platform` and `channel_checked_at` to `jobs`. |
| `src/core/db.py` & `src/core/schemas/domain.py` | Add `ats_platform` and `channel_checked_at` fields to `JobRow` / `JobSpec`. |
| `src/execution/ats_rpc_client.py` | Re-route `NO_CHANNEL` `mailto:` and SSRF/dedup-checked `redirect_url`s to `AWAITING_APPROVAL`; persist `handoff_url`; expand `AtsPlatform` with `"workable"`, `"generic_form"`. |
| `src/execution/generic_form_mapper.py` | **New**: Worker-side deterministic + `BudgetGovernor`-gated `LiteLLM` form-field mapper using `candidate_facts.json` & `master_resume.json`. |
| `src/queue/state_machine.py` | Permit `SUBMITTING -> AWAITING_APPROVAL` and `SUBMITTING -> DUPLICATE_APPLIED` for off-site redirect re-routing. |
| `src/queue/employer.py` | Add `"workable"` (`apply.workable.com`) and `"generic_form"` to `AtsPlatform` & `infer_ats_platform`. |
| `src/intelligence/channel_resolver.py` | **New**: Deterministic JD scan, `/rpc/render` DOM/iframe/`mailto:`/`<form>` extractor, optional budgeted Tier B search + MX check. |
| `src/worker.py` | Wire `ChannelResolver` before `NO_CHANNEL` transition, dispatch `job.ats_platform` (`generic_form` with `auto_submit=False` + `extract-form` -> `generic_form_mapper`), and add `sweep_no_channel_backlog()`. |
| `src/core/config.py` & `.env.example` | Add `CHANNEL_RESOLVER_ENABLE_SEARCH` (`False`), `GENERIC_FORM_ENABLED` (`False`), `GENERIC_FORM_LLM_MAPPING` (`True`). |
| `playwright_runner/playbooks/workable.py` | **New**: Deterministic Workable playbook. |
| `playwright_runner/playbooks/generic_form.py` | **New**: Secret-free schema extractor + deterministic fill playbook (`auto_submit=False` hard-enforced -> `READY_TO_SUBMIT` / `PAUSED_QUESTION` / `CAPTCHA_PAUSED`). |
| `playwright_runner/playbooks/base.py`, `__init__.py`, `server.py` | Add `POST /rpc/extract-form` and export/dispatch `"workable"` and `"generic_form"`. |
| `src/ingestion/freshness.py`, `src/ingestion/polite_crawlers.py` | Align `AtsPlatform` `Literal` annotations. |
| `src/interfaces/leads.py` & `web/src/app/leads/[job_id]/page.tsx` | Add `POST /v1/leads/resolve-no-channel` and `"Re-check Channel"` UI action. |
| `.ai/doc-api.md`, `api/openapi/openapi.yaml`, `.ai/progress-tracker.md` | Continuous contract & milestone sync (incl. `ADR-010` for handoff-only `generic_form`). |
| `tests/unit/test_channel_resolver.py`, `tests/unit/test_generic_form_playbook.py`, `tests/unit/test_ats_rpc_reroute.py` | **New**: Unit & mock-HTML tests for all 4 stages. |

---

## Verification Plan

1. **Unit & Mock-HTML Tests (`pytest`)**:
   - `AtsRpcClient` re-routing of `mailto:` (unsuppressed -> `AWAITING_APPROVAL`, suppressed -> `NO_CHANNEL`) and `redirect_url` (`boards.greenhouse.io` -> `AWAITING_APPROVAL`, SSRF-blocked -> `NO_CHANNEL`, already-applied -> `DUPLICATE_APPLIED`).
   - `ChannelResolver` extraction of embedded Greenhouse/Lever/Ashby/Workable iframes, `mailto:` links, hiring emails, `<form>` detection, and MX/suppression filtering.
   - `workable` and split-boundary `generic_form` tests (`/rpc/extract-form` -> `generic_form_mapper` -> `/rpc/submit` with `auto_submit=False` hard-enforced, `READY_TO_SUBMIT`, `PAUSED_QUESTION`, `CAPTCHA_PAUSED`, `BOT_BLOCKED`, SSRF boundary).
   - `sweep_no_channel_backlog` (24h `channel_checked_at` backoff) and `POST /v1/leads/resolve-no-channel` API tests.
2. **Quality Gates**:
   - `ruff format --check .`
   - `ruff check .`
   - `mypy --strict src playwright_runner benchmarks`
   - `bandit -r src playwright_runner benchmarks -ll`
   - `pytest`
