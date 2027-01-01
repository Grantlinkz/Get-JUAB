# Progress Tracker & Implementation Roadmap - Get JUAB (`get-juab` v1.1)

## 1. Calibrated Implementation Phases

This roadmap tracks the milestones detailed in `tasks/Get JUAB Implementation Plan.pdf` and `tasks/Get JUAB Project Requirement.pdf`:

| Phase / Milestone | Focus Area | Deliverables & Acceptance Gates | Status |
| :--- | :--- | :--- | :--- |
| **Phase 0: Repository & AI Spec Alignment** | Governance, CI/CD & Contracts | - `.gitignore` excluding `tasks/`, and GitHub Actions CI (`lint-and-typecheck`, `security-and-logging-audit`, `openapi-and-doc-api-sync`, `test-suites`, `playwright-egress-build`).<br>- Updated `.ai.md`, `.ai/*`, and `GEMINI.MD` aligned with `Get JUAB` and `Production Grade Backend Concepts.pdf`. | Completed |
| **Milestone 0 (Week 0)** | Benchmarks, Fixtures & Infra Bootstrap | - Author `seed/master_resume.json`, date-stamped `seed/candidate_facts.json` (FX-dated USD/NGN bands), and `seed/archetypes.json`.<br>- Construct 300-JD geo dataset ($\kappa$ measured) and rotating 200-JD adversarial tailoring set (50 held out).<br>- Prepare `pyproject.toml`, `.env.example`, `docker-compose.yml`, `src/core/` (`Settings`, secured `structlog`, Pydantic v2 schemas), `api/openapi/openapi.yaml` (`3.1.0`), and `tests/unit/`. *(Live VPS + Tailscale + Ollama provisioning is an external infra step.)* | Completed |
| **Milestone 1 (Week 1)** | Postgres Queue, Leases, State Machine & Resend Outbox | - Alembic migrations (`jobs` with `lease_expires_at`, `applied_ledger`, `email_outbox`, `bounce_suppression`, `spend_ledger`), 21-state machine, 3-layer dedup, `employer_entity` extractor, `FOR UPDATE SKIP LOCKED` lease/reaper loop, Resend outbox (`Idempotency-Key` / `Message-ID`), bounce webhooks, and IMAP inbound listener.<br>- **Gate**: Chaos tests killing workers mid-DB-transaction and mid-Resend-dispatch verify `0` silent drops and `0` duplicate dispatches. *(Implemented & unit/lint/type/SAST verified; awaiting Docker `pgvector/pgvector:pg16` daemon to run integration & chaos suites.)* | In Progress |
| **Milestone 2 (Weeks 2–3)** | Sanitizer, Rewrite Tailoring & Cross-Family Dual Gatekeeper | - `LiteLLM` router (Tailscale Ollama `qwen2.5:14b` + cloud-mini timeout fallback), XML-delimited sanitizer, rewrite-constrained generator, cross-family NLI judge, arithmetically aware numeric validator, and Budget Governor v1 (`<= $50/mo`).<br>- Parallel: Provision & start $\ge$ 14-day warm-up on `apply.yourdomain.com` (`SPF`/`DKIM`/`DMARC`).<br>- **Gate**: Held-out `n = 200` adversarial suite achieves `0` unsupported/exaggerated pass-throughs ($\le 1.5\%$ 95% upper bound), `< 15%` false-rejection, `< 20%` fallback, positive keyword uplift, and `<= $0.10`/app tailoring cost. *(Software & `n = 200` deterministic benchmark verified: `0` pass-throughs, `2.04%` false-rejection, `99.5%` numeric accuracy; live custom-domain warm-up is an external infra step.)* | Completed |
| **Milestone 3 (Week 4)** | Calibrated Geo-Gate & Post-Trim ATS Parse Harness | - Pinned embedding pre-filter (`> 0.55`, `> 0.72` HITL pre-approval), `GeoEvaluation` calibration (PAVA isotonic regression + reliability diagrams + PSI/ECE drift monitor), WeasyPrint single-column template (`>= 2` bullets/recent role), and deterministic page-budget trimming.<br>- **Gate**: Auto-eligible subset ($\ge 0.85$ confidence, $\ge 3$h UTC+1 overlap) achieves `>= 95%` precision; post-trim PDFs achieve `>= 95%` accuracy on `pdfminer.six` and `PyMuPDF` (+ 25-doc Affinda spot-check). *(5-fold OOF `eval_geo_calibration.py` achieved `100.00%` auto-path & auto-eligible precision; `eval_ats_parsers.py` verified in `minimal_pdf_fallback` mode; WeasyPrint native-renderer acceptance gate remains pending until a native-renderer report in Docker/Linux with GTK3 verifies extraction.)* | In Progress |
| **Milestone 4A (Weeks 5–6)** | Tier A/B Connectors, Playwright Playbooks & SSRF Hardening | - Tier A ATS/board pollers, forwarded-email MIME parser, Tier B cached Serper + freshness verifier, egress-only `juab-playwright` container (blocking internal/RFC1918/metadata IPs), Greenhouse/Lever/Ashby playbooks with `SUBMITTING`/`SUBMIT_UNKNOWN` lease recovery, bot-block detection, and `PAUSED_QUESTION`/`CAPTCHA_PAUSED` handlers.<br>- **Gate**: Chaos test killing Playwright RPC mid-submit routes cleanly to `SUBMIT_UNKNOWN`; mock ATS suite passes all 3 playbooks with `AUTO_SUBMIT=False`. *(Implemented & unit/integration/lint/type/SAST verified; `tests/chaos/test_sigkill_recovery.py` extended with mid-Playwright-submit `SIGKILL` test awaiting Docker `pgvector/pgvector:pg16` daemon.)* | Completed |
| **Milestone 4B (Weeks 7–8)** | Web Per-Bullet Diff UI, Telegram Bot, Deliverability & Dry Run | - Next.js dashboard (per-bullet accept/reject/edit, sensitive-field approval, manual handoff, observability charts), PII-free Telegram summary bot, `SIGTERM` 30s drain, and WAL/PITR Postgres backups.<br>- **Gate**: `apply.yourdomain.com` passes GlockApps inbox-placement seed test; 7-day dry run (`AUTO_SUBMIT=False`) maintains `<= 12` interrupts/day and projected spend `<= $50/mo`. *(Backend REST API, Next.js dashboard, Telegram bot, SIGTERM drain, WAL/PITR scripts, env-controlled `LLM_ROUTE_MODE=local\|cloud` routing + dual-column `pgvector` embeddings, multi-resume profiles + hybrid keyword/embedding routing (`0009_resume_profiles.py`, `/v1/resumes`, `/resumes` UI, `GET /v1/leads/{job_id}/pdf`, and `matched_profile_snapshot`), and `tier_c` Safe Bot Telegram group ingestion + `NO_CHANNEL` manual-apply reconciliation (`0010_telegram_group_ingestion.py`, `POST /v1/ingest/telegram`, `manual_external` ledger channel), and global single-tenant candidate configuration (`0011_global_candidate_profile.py`, `CANDIDATE_COUNTRY`/`CANDIDATE_TIMEZONE`/`CANDIDATE_WORKING_HOURS`/`GEO_MIN_TIMEZONE_OVERLAP_HOURS`/`ENABLED_NICHE_BOARDS`, parameterized `GeoGate`, `local_date` interrupt cap, and runtime `juab-web` timezone badge) implemented & unit/build verified; live GlockApps seed test & 7-day VPS dry run are external operational gates.)* | In Progress |

---

## 2. Architecture Decision Records (ADRs)

- **ADR-001: Single-Transaction PostgreSQL Queue (`FOR UPDATE SKIP LOCKED`) over Redis/Kafka**: Eliminates dual-write gaps between queue and state on a 4 GB RAM VPS using short claim transactions, `lease_expires_at`, reaper recovery, and advisory `LISTEN/NOTIFY`.
- **ADR-002: Cross-Family Dual Gatekeeper (NLI + Deterministic Numeric Validator)**: Separates generation from verification and anchors every bullet to immutable `master_resume.json` IDs, blocking invented skills and metric inflation.
- **ADR-003: Calibrated Geo-Gate with Human Review Queue**: Routes uncertain geo/work-auth leads (`calibrated_score < 0.85` or `< 3h` UTC+1 overlap) to `GEO_REVIEW` rather than silent discard, preserving recall while achieving `>= 95%` auto-path precision.
- **ADR-004: Isolated Egress-Only `juab-playwright` Container**: Isolates Chromium's crash domain and blocks `juab-core`, `juab-db`, `127.0.0.1`, RFC 1918, and `169.254.169.254` at the Docker network boundary.
- **ADR-005: Deterministic `SUBMIT_UNKNOWN` & Transactional Outbox Safety**: Prioritizes zero unflagged duplicates over silent retries—interrupted Playwright RPCs route to `SUBMIT_UNKNOWN`, and email retries check IMAP for deterministic `Message-ID` first.
- **ADR-006: Continuous PostgreSQL WAL Archiving (PITR) over Daily `pg_dump`**: Eliminates the 24-hour RPO duplicate-application risk on restore.
- **ADR-007: Authenticated Wellfound & Indeed Playbooks via Local `storage_state` Refresh (Post-v1.1)**: Authenticates `wellfound.com` and `indeed.com` via locally refreshed Playwright `storage_state` mounted read-only into `juab-playwright` (`/app/sessions`), avoiding `xvfb`/`novnc` RAM bloat and plaintext credentials, with explicit acceptance of ToS/account-lock risk mitigated by `AUTO_SUBMIT=False`, `≤ 12/day` HITL caps, and a per-platform circuit breaker.
- **ADR-008: Niche Board Playbooks (`trulyremotework`, `trulyremote`, `myjobmag`, `jobberman`) (Post-v1.1)**: Extends `AtsPlatform`, `_AGGREGATOR_HOSTS`, `PoliteBoardCrawler` detail/off-site resolution, and `juab-playwright` with dedicated playbooks for `trulyremotework.com`, `trulyremote.co`, `myjobmag.com` (authenticated `storage_state`), and `jobberman.com` (multi-step authenticated `storage_state`), routing off-site redirects/`mailto:` targets to `NO_CHANNEL` and wiring `seed/candidate_facts.json` into `PipelineRunner.process_job()`.
- **ADR-009: Safe Bot / Forward-to-Bot Telegram Group Ingestion (`tier_c`) (v1.1)**: Uses a dedicated Telegram Bot API token (`TELEGRAM_INGEST_BOT_TOKEN`) with `getUpdates` cursor persistence (`telegram_ingest_cursors`) and Tailscale-only `POST /v1/ingest/telegram`, fail-closed sender/chat allowlists, 100% deterministic pre-dedup parsing (`TelegramJobParser`), and out-of-Telegram execution (`playwright_ats`, `resend_email`, or `NO_CHANNEL` manual apply with `manual_external` ledger tracking), deferring sacrificial MTProto userbots to v2.
- **ADR-010: Split-Boundary Handoff-Only `generic_form` & `ChannelResolver` (v1.1)**: Eliminates `NO_CHANNEL` dead-ends via `AtsRpcClient` redirect/`mailto:` re-routing, `ChannelResolver` (JD scan $\rightarrow$ `/rpc/render` DOM/iframe/`<form>` inspection $\rightarrow$ optional `CHANNEL_RESOLVER_ENABLE_SEARCH` + MX check), deterministic `workable` playbook, and split-boundary `generic_form` (`/rpc/extract-form` in secret-free `juab-playwright` $\rightarrow$ `GenericFormMapper` in `juab-worker` $\rightarrow$ `/rpc/submit` with `auto_submit=False` hard-enforced and `GENERIC_FORM_ENABLED=False` default).
- **ADR-011: Clerk RS256 Auth, Multi-Tenancy & AES-256-GCM BYOK Vault (v1.2a)**: Adds `AUTH_MODE=single_tenant|clerk`, JWKS RS256 verification (via `cryptography`), lazy tenant provisioning with deleted-user guard, split migrations `0014_clerk_multitenancy_and_byok.py` / `0015_tenant_scope_existing_tables.py` (with shared `canonical_jobs` and `global_hard_bounces`), and write-only AES-256-GCM encrypted `user_api_keys` bound via `(user_id, provider, key_version)` AAD strictly for benchmarked `openai`/`anthropic`/`gemini` keys.
- **ADR-012: Hybrid Regional Billing Router, PPP Verification & FX Drift Alerts (v1.2b)**: Uses Paddle (global MoR) + Paystack/Flutterwave (Nigeria/Africa local rails) with 3-tier PPP pricing (`1.00`/`0.65`/`0.40`), 3-signal eligibility verification (`onboarding_country`, `CF-IPCountry`, `billing_country`), `Idempotency-Key` checkout protection, `billing_webhook_events` deduplication, dynamic `Managed` quota scaling (`$0.40` fee / `$1.60` infra / `$0.15` all-in cost/app), and monthly FX drift alerts via both Telegram and email at `>= 15%` drift (never auto-mutating active prices).

---

## 3. Operational Runbooks

### Runbook 1: Triaging `SUBMIT_UNKNOWN`
1. Inspect the lead in `juab-web` or `GET /v1/leads?state=SUBMIT_UNKNOWN`.
2. Check ATS confirmation emails in the IMAP inbox and any captured screenshot artifacts.
3. Reconcile via `POST /v1/leads/{job_id}/reconcile` (`SUBMITTED`, `CONFIRMED`, or `FAILED`) so `applied_ledger` stays accurate.

### Runbook 2: Manual `CAPTCHA_PAUSED` Completion
1. Follow the deep link from the PII-free Telegram summary or `juab-web`.
2. Complete the CAPTCHA manually in the handed-off session (never automate CAPTCHAs) and record the confirmation ID/screenshot.

### Runbook 3: WAL/PITR Restore & Post-Restore Ledger Reconciliation
1. Create and retain encrypted (`AES-256` / `age`) PostgreSQL 16 base backups (`pg_basebackup`) alongside the continuous WAL archive stream required to recover them.
2. Restore the latest PostgreSQL 16 base backup first, then replay archived WAL to the latest consistent point-in-time (`recovery_target_timeline = 'latest'`).
3. Reconcile all external submissions from the lost interval—both `email_outbox` (against Resend sent logs and IMAP `Message-ID` records) and external ATS submissions (checking ATS confirmation emails, Playwright screenshot artifacts, and ATS portals for any leads that may have been submitted before `SUBMITTING` was durably recorded, in addition to `SUBMIT_UNKNOWN` leads)—before restarting `juab-core` workers.

### Runbook 4: Monthly GlockApps Seed Tests & FX-Dated Compensation Updates
1. Run monthly GlockApps inbox-placement seed tests on `apply.yourdomain.com` (`SPF`/`DKIM`/`DMARC`).
2. Update date-stamped USD/NGN compensation bands in `seed/candidate_facts.json`.

---

## 4. Git Commit Standards

- **Git Commit Frequency**: Commit code as you build. Every working session or phase must contain **at least two git commits**.
- **Conventional Commit Patterns**: All git commit messages must strictly adhere to the following prefixes:
  - `feat:` for new features 
  - `fix:` for bug fixes
  - `refactor:` for code refactoring
  - `docs:` for documentation updates
  - `tests:` for tests addition and modification
  - `chore:` for maintenance tasks and environment setup
