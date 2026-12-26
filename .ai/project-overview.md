# Get JUAB (`get-juab` v1.1) - Project Overview

## Overview

**Get JUAB** is a crash-recoverable, single-tenant, modular-monolith job discovery and application execution platform built for a software engineer based in Nigeria (`UTC+1`). It automates high-signal role discovery across Tier A public ATS feeds and Tier B cached search indexers, filters geographical and timezone eligibility with calibrated confidence, tailors resumes without hallucinating skills or inflating metrics, synthesizes ATS-tested single-column PDFs, and executes stateful off-platform submissions via deterministic Playwright ATS playbooks or warmed custom-domain transactional email while capping daily human interrupts at `<= 12/day` and total operating spend at `<= $50/month`.

```
GET JUAB v1.1 MODULAR-MONOLITH PIPELINE
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ 1. TIER A & B INGESTION + CONNECTOR HEALTH MONITOR                                     │
│    ├── Tier A: Greenhouse/Lever/Ashby JSON/XML feeds, Jobberman/MyJobMag/TrulyRemote,  │
│    │           and Email-Forwarding Ingestion Inbox (MIME/attachment parser)           │
│    └── Tier B: Cached Serper/Tavily dorks (24h TTL) + redirect resolver + live-URL     │
│                freshness check                                                         │
└───────────────────────────────────────────┬────────────────────────────────────────────┘
                                            ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ 2. POSTGRESQL 16 QUEUE, 3-LAYER DEDUP & CALIBRATED GEO-GATE                            │
│    ├── Single-transaction queue (FOR UPDATE SKIP LOCKED + lease_expires_at + reaper)   │
│    ├── 3-Layer Dedup: 14-day discovery dedup, 90-day applied_ledger, agency-repost ANN │
│    │   + 14-day employer_entity cooldown                                               │
│    └── Multi-archetype pre-filter (> 0.55) -> Cloud GeoEvaluation (>= 0.85, >= 3h      │
│        UTC+1 overlap -> GEO_APPROVED; uncertain -> GEO_REVIEW)                         │
└───────────────────────────────────────────┬────────────────────────────────────────────┘
                                            ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ 3. PROMPT-HARDENED TAILORING & CROSS-FAMILY DUAL GATEKEEPER                            │
│    ├── First-pass XML sanitizer (<untrusted_job_description>...</untrusted_job_...)     │
│    ├── Rewrite-constrained generator from immutable master_resume.json bullet IDs       │
│    └── Dual Gatekeeper: Cross-family NLI judge + arithmetically aware numeric validator│
│        (max 2 retries -> fallback to unedited Master Resume bullets)                   │
└───────────────────────────────────────────┬────────────────────────────────────────────┘
                                            ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ 4. DETERMINISTIC WEASYPRINT SYNTHESIS & PAGE-BUDGET FIT LOOP                           │
│    └── Single-column embedded-font HTML/CSS -> WeasyPrint PDF + deterministic bullet   │
│        trimming (>= 2 bullets per recent role, >= 95% ATS parse accuracy)              │
└───────────────────────────────────────────┬────────────────────────────────────────────┘
                                            ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│ 5. VOLUME-CAPPED HITL APPROVAL & STATEFUL EXECUTION                                    │
│    ├── Next.js per-bullet diff UI (Tailscale-only) + PII-free Telegram summary bot     │
│    ├── Channel A: Isolated egress-only juab-playwright (Greenhouse/Lever/Ashby)        │
│    │              with CAPTCHA_PAUSED & SUBMIT_UNKNOWN recovery                        │
│    └── Channel B: Resend outbox (Idempotency-Key on warmed apply.yourdomain.com) +     │
│                   IMAP reply/confirmation listener -> CONFIRMED                        │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## Measurable Success Criteria (Release Gates)

1. **Durability & Side-Effect Safety**: `0` observed silent drops or unflagged duplicate sends across chaos tests killing workers mid-DB-transaction, mid-Resend-dispatch, and mid-Playwright-submit; all uncertain external states route to `SUBMIT_UNKNOWN` for human reconciliation.
2. **Auto-Path Geo Precision**: `>= 95%` precision on the auto-eligible subset (calibrated confidence `>= 0.85` and `>= 3` hours UTC+1 overlap) across reliable strata of the 300-JD benchmark, with inter-annotator Cohen's kappa ($\kappa$) reported per stratum and ambiguous leads routed to `GEO_REVIEW`.
3. **Hallucination & Prompt-Injection Defense**: `0` observed unsupported or exaggerated claims passing the dual gatekeeper on a held-out sample of `n = 200` adversarial test cases (95% statistical upper bound `<= 1.5%`); false-rejection rate `< 15%`; fallback-to-master rate `< 20%`; positive keyword-coverage uplift over unedited master resumes.
4. **ATS Parse Integrity (Post-Trim)**: `>= 95%` field-level extraction accuracy on post-trim WeasyPrint PDFs scored against exact tailored JSON via pinned `pdfminer.six` and `PyMuPDF` (plus a 25-document informational Affinda spot-check).
5. **HITL Ergonomics & Quality**: Total daily human interrupts capped at `<= 12/day` (5–10 resume approvals + geo-reviews + execution pauses); per-item dwell time tracked (flagging `< 10s` rubber-stamping) alongside weekly sampled quality audits.
6. **Deliverability & Unit Economics**: Warmed sending subdomain (`apply.yourdomain.com`) passes GlockApps inbox-placement seed testing; total monthly operating spend stays `<= $50/month` with per-application tailoring cost `<= $0.10`.
7. **North-Star Metric**: Confirmed application (`CONFIRMED` via ATS confirmation capture or custom-domain acknowledgment email) $\rightarrow$ recruiter reply conversion rate.

---

## Scope & Exclusions (v1.1)

| Domain | In-Scope (v1.1) | Out-of-Scope (Deferred to v2 / Excluded) |
| :--- | :--- | :--- |
| **Ingestion & Connectors** | Tier A (Greenhouse, Lever, Ashby public JSON/XML feeds; polite `robots.txt`-compliant crawlers for MyJobMag, Jobberman, TrulyRemote; Email-Forwarding Ingestion Inbox); Tier B (24h cached Serper/Tavily dorks, redirect resolution, SSRF-hardened SPA rendering, live-URL freshness check); all-tier health monitor. | Tier C Sacrificial Social Bridges (WhatsApp Baileys / Telegram MTProto) — deferred to v2 with a 30-day unique-yield kill criterion. |
| **State Machine & Dedup** | PostgreSQL 16 (`pgvector`, short claim transactions + `lease_expires_at` + reaper, `LISTEN/NOTIFY`), 21-state machine, 3-layer dedup + 14-day `employer_entity` cooldown. | Distributed queues (Redis/Kafka/Temporal) and multi-tenant SaaS auth/billing. |
| **Filtering & Tailoring** | Env-routed (`LLM_ROUTE_MODE=local\|cloud`) dual-column `pgvector` embeddings (`text-embedding-3-small` `Vector(1536)` vs `ollama/nomic-embed-text` `Vector(768)` with lazy backfill, never mixed at runtime), multi-archetype pre-filter, calibrated `GeoEvaluation`, XML-delimited sanitizer, rewrite-constrained tailoring from `master_resume.json`, Dual Gatekeeper (cross-family NLI + numeric validator). | Cover Letter Generation (unverified hallucination surface; ignored by most ATS). |
| **Synthesis & Execution** | Single-column embedded-font WeasyPrint PDF with deterministic page-budget trimming (`>= 2` bullets per recent role); `candidate_facts.json` (auto-fill low-stakes facts, human approval for comp/visa/notice/relocation); Channel A (Greenhouse/Lever/Ashby Playwright playbooks); Channel B (Resend API + `Idempotency-Key` + IMAP listener); Next.js diff UI + PII-free Telegram bot. | Workday ATS, Browser-Use LLM Agents, and Automated CAPTCHA Solving. |

---

## Reconciled Monthly Cost Model (Hard Cap: $\le \$50$/month)

- **Cloud VPS (4 GB RAM, 2 vCPU) + Off-Host WAL Backups**: `~$12/month`
- **Cloud LLM Tailoring (150–250 apps/mo @ $\le \$0.10$/app)**: `~$15–$22/month`
- **Cloud LLM Geo-Eval + Cross-Family NLI + Pinned Embeddings**: `~$8–$10/month`
- **Serper (24h TTL Cached) + Resend + Domain Amortized**: `~$5/month`
- **Total Projected**: `$40–$49/month` (enforced by the multi-tier Budget Governor).
