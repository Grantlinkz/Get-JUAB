# Implementation Plan: Authenticated Wellfound & Indeed Playbooks

## 1. Scope & Non-Negotiable Invariants
Add authenticated Playwright execution support for **Wellfound** (`wellfound.com`) and **Indeed Easy Apply** (`indeed.com`) as a **post-v1.1 / Milestone 4+ extension** (beyond the v1.1 Greenhouse/Lever/Ashby baseline in `tasks/Get JUAB Implementation Plan.pdf`) using an **already-registered, manually signed-in user session**, while preserving all Get JUAB invariants:
- **No CAPTCHA/Anti-Bot Bypass**: Any Cloudflare Turnstile, hCaptcha, reCAPTCHA, or 2FA/login-expired challenge MUST immediately transition the job to `CAPTCHA_PAUSED` with a Tailscale-only `handoff_url` (or `auth_session_expired` notification) for manual human completion.
- **No Plaintext Passwords in Config/DB**: Never store Wellfound/Indeed passwords in `.env`, PostgreSQL, or logs. Authentication uses a restricted-permission Playwright `storage_state` JSON file mounted into `juab-playwright` via a manual local login flow.
- **Egress-Only `juab-playwright` & 1.5 GB RAM Cap**: Preserve `mem_limit: 1536m`, `cap_drop: ALL`, `no-new-privileges:true`, `expose: "8100"` (zero host-published ports on `juab-playwright`), SSRF blocklist (`playwright_runner/ssrf.py`), `SUBMITTING` → `SUBMIT_UNKNOWN` crash recovery, and `AUTO_SUBMIT=False` HITL approval before submission.
- **No Cover Letter Generation**: Consistent with v1.1 exclusions, never LLM-generate cover letters or free-form pitch notes; any required Wellfound intro/note field MUST come from a static, pre-approved entry in `candidate_facts.json` or `screening_answers` (otherwise `PAUSED_QUESTION`).
- **HITL Cap (`≤ 12/day`) & Account Protection**: Enforce a per-platform circuit breaker so repeated `CAPTCHA_PAUSED` / `BOT_BLOCKED` responses pause Wellfound/Indeed execution rather than flooding the HITL queue or locking personal accounts.
- **Continuous Doc API & ADR Sync**: Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` for any `ats_platform` or `/rpc/render` schema changes, and record an ADR (with ToS/account-lock risk acceptance) in `docs/architecture.md` and `.ai/progress-tracker.md`.

---

## 2. Architecture & Component Changes

### Phase 1: Persistent Auth Session (`storage_state`) via Local Refresh + Sync
> **Design Decision**: Do **not** install `xvfb`/`x11vnc`/`novnc` or publish port `6080` inside `juab-playwright`. Keeping a headed browser + VNC stack inside `juab-playwright` risks OOM-killing the `1536m` container on the 4 GB VPS and breaks the egress-only, zero-published-ports isolation model.

- **Volume mount, permissions & `.gitignore` (`docker-compose.yml`, `.gitignore`)**:
  - Mount a dedicated, gitignored `./playwright_sessions:/app/sessions:ro` directory into `juab-playwright`.
  - Add `playwright_sessions/` to `.gitignore` so session cookies are never committed.
  - Because `juab-playwright` runs as `USER pwuser` (`playwright_runner/Dockerfile`), ensure host file ownership/permissions allow `pwuser` read access (e.g., matching `pwuser` UID/GID or `0640` with matching group) rather than host-root `0600` (which would cause `PermissionError` inside the container).
- **Local Desktop Helper (`playwright_runner/auth_refresh.py`)**:
  - Implement `python -m playwright_runner.auth_refresh --platform <wellfound|indeed> [--sessions-dir playwright_sessions]`.
  - Launches a visible local Chromium window (`headless=False`) pointing to `https://wellfound.com/login` or `https://secure.indeed.com/auth`.
  - Waits for the user to complete login / 2FA / CAPTCHA manually (detecting authenticated post-login URL/cookie or user Enter confirmation in terminal).
  - Atomically writes `./playwright_sessions/<platform>_state.json.tmp` → `os.replace(..., "./playwright_sessions/<platform>_state.json")` with `0600` local permissions, then syncs to the VPS (`scp` / Tailscale transfer into the VPS `./playwright_sessions/` bind mount, picked up with no container restart).
- **Session health check (`playwright_runner/server.py`)**:
  - Before running a `wellfound` or `indeed` `/rpc/render` or `/rpc/submit` call, load `/app/sessions/<platform>_state.json`; if missing, unreadable, or redirected to `/login` / `/auth`, return `status="CAPTCHA_PAUSED"` (for `/rpc/submit`) or `status="BOT_BLOCKED"` with `reason="auth_session_expired"` so the operator is notified to re-run `auth_refresh.py` and sync.
  - Keep `_build_handoff_url` strictly pointing to the Tailscale `juab-web` route (`/leads/{job_id}/handoff`).

### Phase 2: Aggregator Dedup, Redirect Resolution & Authenticated Freshness
- **Fix Aggregator `employer_entity` & URL Canonicalization (`src/queue/employer.py`) — Critical**:
  - Update `extract_employer_entity` so aggregator hosts (`wellfound.com`, `indeed.com`, `*.indeed.com`) do **not** resolve to `"wellfound.com"` / `"indeed.com"` (which would trigger the 14-day per-employer cooldown across unrelated companies); fall back to `_normalize_company_name(company_name)` for aggregator URLs.
  - Update `canonicalize_url` (`_TRACKING_PARAMS`) to strip Indeed/Wellfound tracking query parameters (e.g., `from`, `tk`, `vjs`, `advn`) while preserving Indeed's canonical `jk` job key.
- **Ingestion-Time Redirect Resolver & Mandatory Freshness (`src/ingestion/`, `src/worker.py`, `playwright_runner/server.py`)**:
  - Extend `RenderRequest` (`playwright_runner/server.py`) and `AtsRpcClient.render_page` (`src/execution/ats_rpc_client.py`) with optional `ats_platform: AtsPlatform | None = None` so `/rpc/render` loads `/app/sessions/<platform>_state.json` when verifying `wellfound.com` / `indeed.com` URLs.
  - Resolve Indeed external ATS redirects (e.g., to Greenhouse/Lever/Ashby) **at ingestion/freshness time** (before queuing/tailoring) so `canonical_url`, `employer_entity`, and `ats_platform` are committed prior to tailoring—preserving `AtsRpcClient`'s `target_url == job.canonical_url` invariant.
  - For email-forwarded leads (`src/execution/imap_listener.py` + `src/ingestion/email_ingestion.py`), verify freshness via `juab-playwright` `/rpc/render` (with `storage_state`) before spending Cloud LLM tailoring tokens; do **not** blindly admit unverified/dead links with `check_freshness=False` into tailoring.
- **Tier B Serper Dorks (`seed/feeds.json`)**:
  - Optionally add `site:wellfound.com/jobs` and `site:indeed.com/viewjob` dorks, routed through the authenticated `/rpc/render` freshness & redirect resolver.

### Phase 3: Contract & Channel Routing (`src/execution/ats_rpc_client.py`, `src/worker.py`, Docs)
- **Extend `ats_platform` literal**: Update `AtsPlatform` from `Literal["greenhouse", "lever", "ashby"]` to `Literal["greenhouse", "lever", "ashby", "wellfound", "indeed"]` in:
  - `src/execution/ats_rpc_client.py`
  - `playwright_runner/server.py` (both `SubmitRequest` and `RenderRequest`)
  - `.ai/doc-api.md` and `api/openapi/openapi.yaml`
- **Channel & Platform Inference (`src/worker.py`)**:
  - Update `infer_submission_channel` to map `wellfound.com` and `indeed.com` URLs to `"playwright_ats"`.
  - Add `infer_ats_platform(canonical_url)` returning `AtsPlatform | None` and wire `AtsRpcClient.submit_application` into the execution path.

### Phase 4: Deterministic Playbooks & Circuit Breaker (`playwright_runner/playbooks/`, `src/execution/`)
- **Base helpers (`playwright_runner/playbooks/base.py`)**: Reuse CAPTCHA/Cloudflare/login-wall detection, `auto_submit=False` form-fill-and-screenshot stop gate, and `approved_sensitive_fields` guard (`src/execution/screening_guard.py`).
- **Wellfound playbook (`playwright_runner/playbooks/wellfound.py`)**:
  - Navigate to job URL with `wellfound_state.json`.
  - Detect login redirect / Cloudflare → `CAPTCHA_PAUSED`.
  - Click Apply, upload tailored PDF (`artifacts/<job_id>/resume.pdf`), fill any required note/intro field strictly from a static pre-approved `candidate_facts.json` / `screening_answers` value (never LLM-generated), detect unknown required questions → `PAUSED_QUESTION`, and stop before final submit unless `auto_submit=True` & HITL-approved.
- **Indeed playbook (`playwright_runner/playbooks/indeed.py`)**:
  - Navigate to job URL with `indeed_state.json`.
  - If an unexpected external ATS redirect appears at submit time (missed at ingestion), return `FAILED` / `RETRY` for re-ingestion rather than bypassing `AtsRpcClient`'s `canonical_url` check.
  - For **Indeed Easy Apply**, implement a bounded multi-step modal loop (stepping through Contact → Resume → Questions → Review with per-step DOM, bot-block, and CAPTCHA checks rather than single-page `execute_ats_playbook`), upload tailored PDF, fill `candidate_facts` / `screening_answers`, route unknown questions to `PAUSED_QUESTION`, and stop before final submit unless `auto_submit=True` & HITL-approved.
- **Per-Platform Circuit Breaker**:
  - Track consecutive `CAPTCHA_PAUSED` / `BOT_BLOCKED` outcomes per `ats_platform`; automatically pause Wellfound/Indeed execution after `N` consecutive blocks/expiries and emit a single summary alert so daily HITL interrupts stay `≤ 12/day`.

### Phase 5: Tests, Security Audit & Verification
- **Unit & Integration Tests**:
  - Test `extract_employer_entity` on `wellfound.com` and `indeed.com` URLs (confirming no cross-company 14-day cooldown collision) and `canonicalize_url` param stripping.
  - Add mock Wellfound & Indeed HTML/multi-step modal doubles in `tests/doubles/mock_ats.py`.
  - Test `storage_state` missing/expired → `CAPTCHA_PAUSED`, `/rpc/render` with `ats_platform` + `storage_state`, ingestion-time external redirect resolution, `PAUSED_QUESTION` on unknown screening prompts / missing static `wellfound_intro_note`, `auto_submit=False` pre-submit stop, circuit breaker tripping, and `SUBMIT_UNKNOWN` on mid-submit RPC interruption.
- **Quality gates**: Run `ruff format --check .`, `ruff check .`, `mypy --strict src playwright_runner benchmarks`, `bandit -r src playwright_runner benchmarks -ll`, and `pytest`.

---

## Risks & Operational Notes
- Wellfound and Indeed actively detect headless automation; expect higher `CAPTCHA_PAUSED` / `BOT_BLOCKED` rates and potential account rate-limits/locks compared to Greenhouse/Lever/Ashby.
- `storage_state` cookies expire periodically and require manual re-login via `auth_refresh.py` and re-sync to the VPS.
