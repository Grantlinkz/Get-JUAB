# Implementation Plan: Playwright Execution for TrulyRemoteWork, TrulyRemote, MyJobMag, and Jobberman

## Goal

Enable four distinct job-board platforms—`https://trulyremotework.com` (`trulyremotework`), `https://trulyremote.co` (`trulyremote`), `https://myjobmag.com` (`myjobmag`), and `https://jobberman.com` (`jobberman`)—to support end-to-end discovery, freshness rendering, and deterministic Playwright application execution alongside `greenhouse`, `lever`, `ashby`, `wellfound`, and `indeed`.

---

## Scope & Design Decisions

### 1. Platform Enum & Routing Expansion
Expand `AtsPlatform` from:
`Literal["greenhouse", "lever", "ashby", "wellfound", "indeed"]`
to:
`Literal["greenhouse", "lever", "ashby", "wellfound", "indeed", "trulyremotework", "trulyremote", "myjobmag", "jobberman"]`

Update URL/platform inference, aggregator normalization, and type literals in:
- `src/execution/ats_rpc_client.py` (`AtsPlatform`)
- `src/worker.py` (`infer_ats_platform`, `infer_submission_channel`)
  - `trulyremotework.com` -> `"trulyremotework"`
  - `trulyremote.co` -> `"trulyremote"`
  - `myjobmag.com` -> `"myjobmag"`
  - `jobberman.com` -> `"jobberman"`
- `src/queue/employer.py` (`_AGGREGATOR_HOSTS` — add `trulyremotework.com`, `trulyremote.co`, `myjobmag.com`, `jobberman.com` so `extract_employer_entity` uses the hiring company name instead of poisoning the 14-day cooldown for the entire board)
- `src/ingestion/freshness.py` (`_infer_render_platform`, `_verify_via_render_client` `ats_platform` Literal)
- `src/ingestion/polite_crawlers.py` (`PlaywrightRenderClient.render_page` `ats_platform` Literal, pass `ats_platform` on JS render fallback, separate `BOARD_URLS` entries for `"trulyremotework": "https://trulyremotework.com/"` and `"trulyremote": "https://trulyremote.co/"`)
- `playwright_runner/playbooks/base.py` (`AtsPlatform`)
- `playwright_runner/server.py` (playbook dispatch + add `"myjobmag"` and `"jobberman"` to `_AUTH_PLATFORMS` for `JUAB_SESSIONS_DIR` storage-state loading)

### 2. Separate Board-Specific Playbooks
Each platform gets its own dedicated playbook in `playwright_runner/playbooks/`, reusing `playwright_runner/playbooks/base.py` (`execute_ats_playbook`, `detect_bot_block`, `detect_login_wall`, and `CAPTCHA` detection—never bypassing CAPTCHAs or weakening SSRF egress rules):

- **`trulyremotework.py` (`https://trulyremotework.com`)**:
  - Dedicated DOM selectors and flow for `trulyremotework.com`.
  - Resolve off-site external ATS links (`greenhouse`/`lever`/`ashby`) or `mailto:` targets during ingestion/freshness where possible; if an off-site redirect/external apply link is encountered at execution time, do not silently drop it as terminal `FAILED` (route to `NO_CHANNEL` or re-target). Otherwise execute the native application form flow.
- **`trulyremote.py` (`https://trulyremote.co`)**:
  - Dedicated DOM selectors and flow for `trulyremote.co`.
  - Resolve off-site external ATS links or `mailto:` targets during ingestion/freshness where possible; if an off-site redirect/external apply link is encountered at execution time, route to `NO_CHANNEL` / re-target instead of silently dropping as `FAILED`. Otherwise execute the native application form flow.
- **`myjobmag.py` (`https://myjobmag.com`)**:
  - Support authenticated candidate session state (`_AUTH_PLATFORMS` in `playwright_runner/server.py` loading `myjobmag_state.json`, plus `detect_login_wall` + `BOT_BLOCKED` / `CAPTCHA_PAUSED` handling), multi-field form filling from `candidate_facts` / `screening_answers`, resume upload, and confirmation detection.
- **`jobberman.py` (`https://jobberman.com`)**:
  - Support authenticated session state (`_AUTH_PLATFORMS` in `playwright_runner/server.py` loading `jobberman_state.json`), multi-step apply modal/form traversal (bounded step loop modeled on `indeed.py`), screening question detection (`PAUSED_QUESTION` for missing sensitive/unknown fields), resume upload, and confirmation detection.

### 3. Discovery, Screening Facts & Interrupt-Budget Integration
- Add an optional `boards` list under `tier_a` in `FeedsConfig` (`src/worker.py`) / `seed/feeds.json` so `PoliteBoardCrawler` (`trulyremotework`, `trulyremote`, `myjobmag`, `jobberman`) can be polled automatically during `run_discovery_once` without breaking existing Greenhouse/Lever/Ashby-only configs, while respecting `max_jobs_per_run` and the `<= 12/day` HITL interrupt budget.
- Extend `PoliteBoardCrawler` (`src/ingestion/polite_crawlers.py`) to fetch detail pages / extract full descriptions and off-site apply targets (`mailto:` or external ATS URLs) when index cards are truncated.
- Wire `candidate_facts.json` answers into `PipelineWorker.process_job()` (`src/worker.py`) instead of passing hardcoded `screening_answers={}` to `self._ats_client.submit_application(...)`.

### 4. Continuous Documentation & Contract Sync
- Update `.ai/doc-api.md` and `api/openapi/openapi.yaml` to reflect the expanded `AtsPlatform` enum across `/rpc/apply` and `/rpc/render` contracts.
- Update `.ai/progress-tracker.md` upon completion.

---

## Step-by-Step Implementation Checklist

1. **Core Routing, Dedup Normalization & Platform Types**
   - Update `AtsPlatform` in `src/execution/ats_rpc_client.py` and `playwright_runner/playbooks/base.py`, plus the inline `Literal` annotations in `src/ingestion/polite_crawlers.py` (`PlaywrightRenderClient.render_page`) and `src/ingestion/freshness.py` (`_verify_via_render_client`, `_infer_render_platform`).
   - Add distinct domain matching for `trulyremotework.com`, `trulyremote.co`, `myjobmag.com`, and `jobberman.com` in `src/worker.py` (`infer_ats_platform`) and `src/ingestion/freshness.py` (`_infer_render_platform`).
   - Add `trulyremotework.com`, `trulyremote.co`, `myjobmag.com`, and `jobberman.com` to `_AGGREGATOR_HOSTS` in `src/queue/employer.py`.
   - Add `"trulyremotework": "https://trulyremotework.com/"` alongside `"trulyremote": "https://trulyremote.co/"` in `PoliteBoardCrawler.BOARD_URLS` (`src/ingestion/polite_crawlers.py`).
2. **Playwright Playbooks & RPC Server**
   - Implement four separate playbooks: `playwright_runner/playbooks/trulyremotework.py`, `playwright_runner/playbooks/trulyremote.py`, `playwright_runner/playbooks/myjobmag.py`, and `playwright_runner/playbooks/jobberman.py`.
   - Export all four in `playwright_runner/playbooks/__init__.py`.
   - Wire all four dispatch cases into `playwright_runner/server.py`, and add `"myjobmag"` and `"jobberman"` to `_AUTH_PLATFORMS`.
3. **Discovery, Detail Resolution & Screening Facts Wiring**
   - Extend `TierAFeedsConfig` in `src/worker.py` with optional `boards` targets and invoke `PoliteBoardCrawler.crawl_board(...)` in `run_discovery_once` within `max_jobs_per_run` / HITL caps.
   - Pass `ats_platform` on `PoliteBoardCrawler` JS render fallback, support detail-page / off-site apply target resolution (`mailto:` / external ATS), and wire `candidate_facts.json` into `PipelineWorker.process_job()` (`screening_answers`).
4. **Tests**
   - Add unit tests for `extract_employer_entity` (`_AGGREGATOR_HOSTS`), `infer_ats_platform`, `infer_submission_channel`, and `_infer_render_platform` for all four distinct domains (`trulyremotework.com`, `trulyremote.co`, `myjobmag.com`, `jobberman.com`).
   - Add `PoliteBoardCrawler` parsing & detail/off-site resolution tests for all four boards.
   - Add deterministic mock-HTML playbook tests in `tests/` for each of the four playbooks covering `SUBMITTED`, `READY_TO_SUBMIT` (`auto_submit=False`), `PAUSED_QUESTION`, `CAPTCHA_PAUSED`, `BOT_BLOCKED`, `_AUTH_PLATFORMS` missing-session handling, and off-site redirect/`mailto:` handling.
5. **Docs & Quality Gates**
   - Sync `.ai/doc-api.md` and `api/openapi/openapi.yaml`.
   - Run full verification suite and commit in conventional-commit increments (`feat:`, `tests:`, `docs:`).

---

## Verification Plan

Run all repository quality gates after implementation:
- `ruff format --check .`
- `ruff check .`
- `mypy --strict src playwright_runner benchmarks`
- `bandit -r src playwright_runner benchmarks -ll`
- `pytest`
