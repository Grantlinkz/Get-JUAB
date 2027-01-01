# Get JUAB — Scalability Guide & Practical Staged Roadmap

- **Baseline Assumption**: `get-juab` v1.2+ with `ADR-011` (Clerk RS256 auth, multi-tenancy, AES-256-GCM BYOK vault), `ADR-012` (Paddle/Paystack/Flutterwave hybrid billing, PPP pricing), and **Option B** ([`prompt/serverless-playwright-option-b.md`](prompt/serverless-playwright-option-b.md)) **code support implemented** (runtime defaults remain `PLAYWRIGHT_RPC_MODE=local` and `PLAYWRIGHT_MAX_CONCURRENCY=1` until cutover):
  - `PLAYWRIGHT_RPC_MODE=serverless` (Fly.io Machines or Cloud Run, `min_machines_running = 0`, `auto_stop_machines = "stop"`, `PLAYWRIGHT_MAX_CONCURRENCY = 5`). **Required cutover step**: `playwright_runner/fly.toml` documents the 5-machine ceiling in a comment only, so run `fly scale count --max-per-region 5` explicitly during deploy.
  - `juab-playwright` is already gated behind `profiles: ["local-playwright"]` in `docker-compose.yml` so disabling the profile on the main VPS reclaims RAM for `juab-db`, `juab-core`, `juab-worker`, and `juab-web`.
  - Authenticated boards (`wellfound`, `indeed`, `myjobmag`, `jobberman`) support encrypted `user_ats_sessions` storage (migration `0018_user_ats_sessions.py`, AES-256-GCM with tenant+platform AAD in `juab-core`) and ephemeral inline `storage_state_b64` RPC delivery (redacted from logs, `0600` temp file deleted in `finally:`), keeping zero `BYOK_MASTER_KEY`/DB secrets in `juab-playwright`.
  - Per-tenant daily caps active in `serverless` mode (`0` Free, `8` Flexible T3, `15` Flexible T1–2, `20` Managed) + Postgres-backed burst cap (`3 submits / 10 min`, deferring to `RETRY` without incrementing `retry_count`).
  - Atomic monthly serverless Playwright spend reservation under advisory lock `748201` with 80% warning and 100% hard-throttle at `$5.00/mo` (`needs_reconciliation` persists elapsed cost on timeouts/cancellations).

---

## 1. Current Baseline Capacity (Post-Option B)

| Metric | Current Ceiling | Notes |
| :--- | :--- | :--- |
| **Playwright Concurrency** | `5` machines | Hard spend cap in `fly.toml` / Cloud Run |
| **Playwright Throughput** | `~5–6 submits/min` (`~300–400/hr`) | At `45–60s` average run time (`~7,200–9,600/day` saturated 24/7) |
| **Playwright Monthly Budget Alert** | `$5.00/mo` | Covers `~2,500–5,000 runs/mo` at `~$0.001–$0.002/run` |
| **Main VPS Memory** | `~4 GB / 2 vCPU` | Shared across `juab-db`, `juab-core`, `juab-worker`, and `juab-web` |
| **Realistic Active User Envelope** | **`50–200` active paid users** | Up to `~500–1,000+` low-activity / free (manual-apply) users |

> [!NOTE]
> Moving Playwright off the VPS removes the single-slot Chromium bottleneck first. The next bottlenecks become: (1) the `$5/mo` Playwright spend alert, (2) single-node `juab-db` (`pgvector` + queue lock contention), (3) WeasyPrint CPU load on `juab-worker`, and (4) shared egress IP reputation on ATS targets.

---

## 2. Practical Staged Roadmap

Advance through each stage only when real usage crosses its **upgrade trigger**.

| Active Users | Architecture | Primary Focus / Bottleneck Solved |
| :--- | :--- | :--- |
| **Stage 1: `1 – 500`** *(Current Post-Option B)* | Single VPS + Postgres queue + serverless Playwright (`max=5`) | Cost efficiency, simplicity, validating unit economics |
| **Stage 2: `500 – 10,000`** | Managed Postgres + PgBouncer, separate API & worker containers, S3/R2 storage, strict global `canonical_jobs` catalog | DB RAM/locks, redundant scraping/embeddings, CPU contention |
| **Stage 3: `10,000 – 100,000`** | Dedicated broker (SQS/Redis/RabbitMQ), read replicas, webhook inbound email, multi-region Playwright pool + proxies, multi-provider LLM routing | ATS rate limits, LLM TPM/RPM limits, DB write pressure, IMAP polling |
| **Stage 4: `100,000 – 500,000+`** | Partitioned/sharded Postgres, K8s/ECS autoscaling worker pools, dedicated proxy & IP pools, self-hosted small NLI/embedding models, full OTel + SLO alerts | Unit economics, deliverability, tail latency, global availability |

---

### Stage 1: `1 – 500` Active Users *(Post-Option B Baseline)*

**What you run:**
- Main `4 GB / 2 vCPU` VPS running `juab-db` (with WAL archiving), `juab-core`, `juab-worker`, and `juab-web`.
- Serverless `juab-playwright` on Fly.io Machines / Cloud Run (`min=0`, `max=5`).
- Single-transaction PostgreSQL queue (`FOR UPDATE SKIP LOCKED` + `lease_expires_at` + reaper).

**What to tune as you grow from 50 → 500 users:**
- Since `juab-playwright` is already behind `profiles: ["local-playwright"]`, raise `juab-db` `mem_limit` from `768m` (e.g., to `1536m` for higher `shared_buffers` / HNSW index cache) and `juab-worker` `mem_limit` from `768m` (e.g., to `1024m`). Move artifacts off inline base64 to S3/R2 if worker peak RSS spikes under `PLAYWRIGHT_MAX_CONCURRENCY=5` alongside WeasyPrint.
- Prefer Fly private networking (WireGuard / 6pn / Tailscale) alongside HMAC-SHA256 RPC auth (`PLAYWRIGHT_RPC_SECRET`).
- Raise `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` from `$5.00/mo` proportionally with paid MRR (keeping browser compute a small fraction of plan revenue).
- Monitor `cold_start_suspected` latency, `SUBMIT_UNKNOWN` rate, `needs_reconciliation` spend entries, and queue wait times.

**Upgrade trigger to Stage 2:**
- Queue p95 wait time exceeds `2 min` during peak hours, Postgres CPU/RAM consistently stays above `75%`, or `max_machines_running = 5` saturates regularly.

---

### Stage 2: `500 – 10,000` Active Users

**Estimated Load:** `~5,000–300,000` applications/month (`~0.1–0.2` submissions/sec average, `~1–3/sec` peak).

**Key Changes:**
1. **Enforce Global Job Catalog vs. Per-Tenant State**
   - `canonical_jobs` currently exists as **schema only** (`src/core/db.py`); wire it into the ingestion, dedup, and embedding pipelines so each unique job posting is ingested, sanitized, deduplicated, embedded (`Vector(1536)`), and geo-evaluated **once** into `canonical_jobs`.
   - Perform matching, tailoring, Dual Gatekeeper checks, and execution **per tenant**. This eliminates massive duplicate scraping, embedding, and LLM costs.
2. **Move to Managed PostgreSQL + PgBouncer**
   - Replace the local `juab-db` container with managed PostgreSQL (RDS / Cloud SQL / Neon / Supabase) with automated PITR backups and higher IOPS.
   - Put **PgBouncer** (transaction pooling) in front of Postgres to handle connection fan-out.
3. **Split API and Specialized Worker Pools**
   - Run stateless `juab-core` API replicas separately from background workers.
   - Split workers by workload so slow tasks never starve fast ones:
     - `ingestion` (I/O-bound)
     - `llm-tailor` & `gatekeeper` (API rate-limit-bound)
     - `pdf-render` (CPU-bound WeasyPrint)
     - `email-dispatch` (I/O-bound)
4. **Object Storage for Artifacts**
   - Move generated PDFs, screenshots, and diff artifacts off local disk to **S3 / Cloudflare R2** served via short-lived signed URLs.
5. **Scale Serverless Playwright**
   - Raise `max_machines_running` / `PLAYWRIGHT_MAX_CONCURRENCY` to `15–50` with per-tenant fair-share queuing so one user or plan tier cannot starve others.

**Upgrade trigger to Stage 3:**
- ATS rate-limit / Cloudflare block rates climb above `2%`, Postgres queue polling causes noticeable CPU/vacuum bloat, or LLM provider RPM/TPM throttling hits regularly.

---

### Stage 3: `10,000 – 100,000` Active Users

**Estimated Load:** `~100k–3M` applications/month (`~0.5–1.2` submissions/sec average, `~5–10/sec` peak).

**Key Changes:**
1. **Dedicated Message Broker + Transactional Outbox**
   - Introduce **SQS, RabbitMQ, Redis/BullMQ, or Temporal** for job scheduling, retries, and backpressure.
   - Keep PostgreSQL as the **transactional source of truth** (persist `SUBMITTING` / `SENDING` in Postgres before dispatching external side effects; preserve `SUBMIT_UNKNOWN`).
2. **PostgreSQL Read Replicas**
   - Route `juab-web` dashboard reads, lead lists, and analytics queries to read replicas; keep writes on the primary.
3. **Replace IMAP Polling with Inbound Email Webhooks**
   - Per-user IMAP connections will not scale. Switch to webhook-based inbound email (AWS SES, Postmark, or Resend Inbound) using per-application reply-to aliases (`app+<id>@...`).
4. **Direct ATS APIs + Multi-Region Playwright Pool with Proxies**
   - Prefer direct ATS HTTP/API submission endpoints wherever available — headless Chromium becomes the fallback, cutting cost and latency by `10×–100×`.
   - Deploy Playwright workers across multiple regions with **distributed per-ATS domain rate limits** (Redis token bucket) and **dedicated/rotating egress proxy pools**.
5. **Multi-Provider LLM Routing & Failover**
   - Load-balance tailoring, geo-eval, and cross-family NLI calls across OpenAI, Anthropic, and Gemini with automatic rate-limit failover, prompt caching, and strict per-tenant token caps enforced before enqueueing.

**Upgrade trigger to Stage 4:**
- Single-primary Postgres write latency/table bloat degrades SLOs, browser compute dominates COGS, or peak traffic exceeds `~10` submissions/sec sustained.

---

### Stage 4: `100,000 – 500,000+` Active Users

**Estimated Load (500k MAU):** `~5M–15M` applications/month (`~2–6` submissions/sec average, `~15–30+/sec` peak → **`~700–1,800` concurrent browser slots** if all go through Playwright).

**Key Changes:**
1. **Partitioned / Sharded PostgreSQL & Vector Tier**
   - Partition high-churn tables (`jobs`, `audit_log`, `spend_ledger`, outbox tables) by time or hashed `tenant_id`.
   - Shard or offload `pgvector` HNSW indexes once canonical JD embeddings reach the multi-million scale.
2. **Autoscaling Container Orchestration**
   - Run stateless APIs (`juab-core`), `juab-web` (behind CDN/edge), CPU-heavy PDF workers (evaluate Typst alongside WeasyPrint if rendering becomes a bottleneck), and isolated Playwright pools on **Kubernetes (KEDA)** or **ECS Fargate** driven by queue depth metrics.
3. **Margin Protection via Self-Hosted Small Models**
   - Keep frontier APIs for high-value tailoring (or BYOK), and self-host distilled models (e.g., via `vLLM`) for high-volume classification, geo-eval pre-filtering, and NLI entailment verification.
4. **Dedicated Email Infrastructure & Deliverability Isolation**
   - Use dedicated sending IP pools, domain rotation, and reputation segmentation across plan tiers so one tenant's bounce rate cannot harm platform deliverability.
5. **Production Observability & SLOs**
   - Full OpenTelemetry tracing (`trace_id` / `job_id`, strictly PII-free), Prometheus/Grafana dashboards, queue-age SLO alerts, per-ATS block-rate monitors, and automated circuit breakers.

---

## 3. Non-Negotiable Invariants Across Every Stage

No scaling optimization is allowed to break these core `get-juab` guarantees:

1. **Zero-Secret Playwright Isolation (`ADR-004`)**: Never pass Clerk JWTs, database DSNs, LLM API keys, Resend keys, or `BYOK_MASTER_KEY` into Playwright workers. Keep strict SSRF egress blocklists (`127.0.0.1`, RFC1918, IPv6 link-local, cloud metadata endpoints).
2. **Crash-Safe External Side Effects (`ADR-005`)**: Persist `SUBMITTING` / `SENDING` in Postgres *before* external dispatch. Never auto-retry `/rpc/submit` on timeout, `5xx`, or worker crash — always route ambiguous outcomes to `SUBMIT_UNKNOWN`.
3. **Dual Gatekeeper & Prompt Sanitization (`ADR-002`)**: Keep XML-delimited prompt sanitization, cross-family NLI entailment checks, and deterministic numeric validation (`output <= source`).
4. **Write-Only BYOK Vault & Secured Logging (`ADR-011`)**: Keep AES-256-GCM encryption at rest and redact all secrets, tokens, DSNs, and candidate PII from logs and Prometheus labels.
5. **No CAPTCHA Bypass**: Route bot challenges strictly to `CAPTCHA_PAUSED` for manual user completion (screenshot + direct ATS link).

---

## 4. Signals to Watch (Upgrade Trigger Checklist)

Track these operational signals rather than guessing based on signup count alone:

- [ ] **Queue Age (p95)**: Exceeds `2 min` during peak hours → add workers or move to Stage 2/3 broker.
- [ ] **Playwright Saturation**: `active_machines / max_machines_running > 80%` for `> 15 min` → raise concurrency cap & cost alert.
- [ ] **ATS Block Rate**: HTTP `403`/`429` or Cloudflare challenges `> 2%` on any target domain → add domain token bucket & proxy pool.
- [ ] **Database Headroom**: CPU or RAM sustained `> 75%`, or connection saturation → add PgBouncer, upgrade tier, or add read replicas.
- [ ] **LLM Throttling**: `429` rate-limit responses `> 1%` → enable multi-provider failover / higher-tier quotas / self-hosted small models.
- [ ] **Unit Economics**: Serverless browser + infra cost approaches margin ceiling on any plan tier → tighten fair-use caps or prioritize direct ATS APIs.
