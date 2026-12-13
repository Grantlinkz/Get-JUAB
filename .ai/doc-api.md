# Documented APIs & Contracts - Get JUAB (`get-juab` v1.1)

This document is the authoritative specification for all FastAPI operational/admin HTTP endpoints, Pydantic v2 schemas, `juab-playwright` internal RPC contracts, PostgreSQL 16 state/outbox contracts, and observability metrics of Get JUAB.

> [!IMPORTANT]
> **Continuous Doc API & OpenAPI 3.1 Updates**: This file and `api/openapi/openapi.yaml` MUST be kept synchronized on **every code change or addition**, regardless of how small the modification is.

---

## 1. OpenAPI 3.1 FastAPI Specification (`src/interfaces/` & `api/openapi/openapi.yaml`)

### Base URL & Exposure
`http://localhost:8000` (Bound exclusively to Tailscale / Cloudflare Access; zero public internet exposure except signed webhook ingress if configured).

### Operational & Admin Endpoints

| Method | Endpoint | Description | Auth Scope |
| :--- | :--- | :--- | :--- |
| `GET` | `/healthz` | Liveness probe (event-loop responsiveness) | Internal / Docker |
| `GET` | `/ready` | Readiness probe (checks PostgreSQL 16 + WAL health & drain state) | Internal / Docker |
| `GET` | `/metrics` | Prometheus metrics scrape endpoint | Internal / Tailscale |
| `GET` | `/openapi.yaml` | Raw OpenAPI 3.1 YAML specification | Internal / Tailscale |
| `GET` | `/docs` | Swagger UI / ReDoc interface | Internal / Tailscale |
| `GET` | `/v1/leads` | Paginated list of leads filterable by `state`, `channel`, and `archetype` | Tailscale Admin |
| `GET` | `/v1/leads/{job_id}/diff` | Per-bullet diff (`master_resume.json` vs. tailored bullets), `GeoEvaluation`, `EntailmentAudit`, and PDF preview metadata | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/approve` | Human approval (with optional per-bullet edits & sensitive-field approval) transitioning `AWAITING_APPROVAL` $\rightarrow$ `SUBMITTING`/`SENDING` | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/reject` | Human rejection transitioning lead to `FAILED` / `GEO_REJECTED` | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/geo-review` | Adjudicate `GEO_REVIEW` lead (`GEO_APPROVED` or `GEO_REJECTED`) | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/screening-answer` | Supply missing screening answer for `PAUSED_QUESTION` and persist to `candidate_facts.json` | Tailscale Admin |
| `POST` | `/v1/leads/{job_id}/reconcile` | Reconcile `SUBMIT_UNKNOWN` or `CAPTCHA_PAUSED` lead (`SUBMITTED`, `CONFIRMED`, or `FAILED`) | Tailscale Admin |
| `POST` | `/v1/webhooks/resend` | Signed Resend delivery/bounce/complaint webhook handler | Signed Webhook |
| `GET` | `/v1/observability/summary` | Pipeline funnel, unit economics (`<= $50/mo`), NLI/geo quality, and connector health | Tailscale Admin |

---

## 2. Pydantic v2 Schema Contracts (`src/core/schemas/`)

All schema models enforce `ConfigDict(extra="forbid")` and are mirrored in `api/openapi/openapi.yaml`.

### Core Domain Schemas
- **`JobSpec`**: `job_id` (UUID), `source_tier` (`"tier_a" | "tier_b"`), `connector` (`str`), `canonical_url` (`AnyHttpUrl`), `ats_req_id` (`str | None`), `company_name` (`str`), `employer_entity` (`str`), `role_title` (`str`), `raw_description_sanitized` (`str`), `state` (one of the 21 explicit states), `discovered_at` (`datetime`), `trace_id` (`str`).
- **`GeoEvaluation`**: `eligible` (`bool`), `authorization_verdict` (`Literal["ELIGIBLE", "INELIGIBLE", "AMBIGUOUS"]`), `timezone_overlap_hours` (`float`), `evidence_span` (`str`), `confidence_method` (`str`), `calibrated_score` (`float`, `0.0..1.0`). Routing invariant: `calibrated_score < 0.85` or `timezone_overlap_hours < 3.0` $\rightarrow$ `GEO_REVIEW`.
- **`EntailmentAudit`**: `verdict` (`Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]`), `claim_text` (`str`), `source_bullet_id` (`str`), `numeric_check_passed` (`bool`), `retry_count` (`int`, `0..2`).
- **`TailoredBulletDiff`**: `bullet_id` (`str`), `original_text` (`str`), `tailored_text` (`str`), `entailment_verdict` (`Literal["ENTAILED", "EXAGGERATED", "UNSUPPORTED"]`), `relevance_score` (`float`).
- **`AppliedLedgerEntry`**: `ledger_id` (`UUID`), `ats_req_id` (`str | None`), `employer_entity` (`str`), `email_company_title_key` (`str | None`), `channel` (`Literal["playwright_ats", "resend_email"]`), `applied_at` (`datetime`), `description_embedding` (`list[float]`).
- **`EmailOutboxRecord`**: `outbox_id` (`UUID`), `job_id` (`UUID`), `idempotency_key` (`str`), `message_id` (`str`), `recipient_email` (`str`), `status` (`Literal["SENDING", "SENT", "CONFIRMED", "BOUNCED", "FAILED"]`), `sent_at` (`datetime | None`).

---

## 3. Isolated `juab-playwright` Internal RPC Contract (`playwright_runner/server.py`)

Called exclusively by `juab-core` over the internal Docker bridge (never exposed publicly):
- **`POST /rpc/submit`**:
  - Request: `job_id`, `ats_platform` (`"greenhouse" | "lever" | "ashby"`), `target_url`, `pdf_path`, `screening_answers` (`dict[str, str]`), `auto_submit` (`bool`, default `False`).
  - Response: `status` (`"SUBMITTED" | "PAUSED_QUESTION" | "CAPTCHA_PAUSED" | "BOT_BLOCKED" | "FAILED"`), `missing_question` (`str | None`), `confirmation_screenshot_path` (`str | None`), `confirmation_id` (`str | None`).
  - Crash invariant: Any RPC interrupted by timeout or `SIGTERM` MUST be marked `SUBMIT_UNKNOWN` in PostgreSQL by `juab-core`.

---

## 4. PostgreSQL 16 State Machine & Queue Contracts (`migrations/versions/`)

- **Queue Claiming**: `SELECT ... FROM jobs WHERE state = ... AND (lease_expires_at IS NULL OR lease_expires_at < NOW()) FOR UPDATE SKIP LOCKED LIMIT ...` inside a short ACID transaction setting `lease_expires_at = NOW() + interval`.
- **Advisory Notification**: `LISTEN/NOTIFY` channel `juab_job_events` wakes idle workers without polling storms.
- **21-State Machine**: `DISCOVERED`, `DEDUPED`, `LIVE_VERIFIED`, `GEO_REVIEW`, `GEO_APPROVED`, `GEO_REJECTED`, `TAILORED`, `VERIFIED`, `AWAITING_APPROVAL`, `NO_CHANNEL`, `PAUSED_QUESTION`, `CAPTCHA_PAUSED`, `SUBMITTING`, `SUBMIT_UNKNOWN`, `SENDING`, `SUBMITTED`, `CONFIRMED`, `RETRY`, `FAILED`, `EXPIRED`, `DUPLICATE_APPLIED`.

---

## 5. Observability & Prometheus Metrics (`/metrics`)

- `juab_jobs_state_total{state}` (Gauge) — Pipeline funnel counts across `DISCOVERED` $\rightarrow$ `CONFIRMED`.
- `juab_llm_spend_usd_total{route,stage}` (Counter) — Local vs. cloud token spend tracking (`<= $50/month` Budget Governor).
- `juab_nli_gatekeeper_outcomes_total{verdict}` (Counter) — `ENTAILED`, `EXAGGERATED`, `UNSUPPORTED`, `fallback_to_master`.
- `juab_geo_gate_outcomes_total{verdict}` (Counter) — `GEO_APPROVED`, `GEO_REVIEW`, `GEO_REJECTED`.
- `juab_connector_yield_total{connector,status}` (Counter) — Tier A/B connector health, errors, and unique-lead yield.
- `juab_human_review_dwell_seconds` (Histogram) — HITL review latency (flags `< 10s` rubber-stamping).
