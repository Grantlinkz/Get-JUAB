# Implementation Plan — Serverless Scale-to-Zero Playwright Runner (`Option B`)

- **Status**: Active — **Target `v1.2` (Multi-Tenant Migration)**; keep `PLAYWRIGHT_RPC_MODE=local` strictly for local dev, CI, and instant rollback during cutover.
- **Companion Spec**: [`prompt/clerk-multitenant-byok-auth.md`](clerk-multitenant-byok-auth.md) (`v1.2`)
- **Primary Goal**: Move `juab-playwright` off the permanently pinned `1.5 GB RAM` slot on the `4 GB / 2 vCPU` VPS onto an **auto-scaling, scale-to-zero container runtime** (**Fly.io Machines** recommended; **Google Cloud Run** supported as an alternative) behind the **existing** `PLAYWRIGHT_RPC_MODE=serverless` flag (`src/core/config.py`) while preserving `ADR-004` isolation, stateless artifact/session handling, SSRF blocklists, and `SUBMITTING → SUBMIT_UNKNOWN` crash safety.

---

## 0. Runtime Modes (`serverless` Prod vs. `local` Dev/CI/Rollback)

The original `v1.1` baseline in [`.ai/project-overview.md`](../.ai/project-overview.md) (reflecting `tasks/Get JUAB Implementation Plan.pdf`, pp. 1–2, 6–8, kept outside git) assumed single-tenant Docker isolation on a 4 GB VPS. For **`v1.2` multi-tenant production**, `Option B` (`serverless`) replaces the pinned `1.5 GB` VPS container; **`local` is retained strictly for dev, CI, and cutover rollback**.

| Mode | `PLAYWRIGHT_RPC_MODE` | Daily Cap | Concurrency | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| **Prod (`v1.2`)** | `serverless` *(target)* | Tiered caps (Section 3) | `PLAYWRIGHT_MAX_CONCURRENCY = 5` (1 per machine) | Auto-scaling, scale-to-zero execution off the `juab-core` / `juab-db` VPS. |
| **Dev / CI / Rollback** | `local` | `≤ 12/day` (default safe limit) | `1` | Fast local mock ATS tests, `SIGKILL` chaos tests without public HTTPS fixtures, and instant fallback during staged cutover. |

> **Cost Note:** Removing `juab-playwright` from the *same* 4 GB VPS frees RAM for `juab-db` and `juab-web`, but produces **$0 VPS savings** unless the VPS is actually downgraded (e.g., 4 GB → 2 GB).

---

## 1. Architecture & Why Fly.io Machines (or Cloud Run) Over Managed Browser APIs

| Approach | Keep Existing `playwright_runner/`? | Realistic Cold Start *(slim image + per-request Chromium launch)* | Cost Behavior | Verdict |
| :--- | :--- | :--- | :--- | :--- |
| **Fly.io Machines** *(recommended)* | **Yes** (same `server.py`, `ssrf.py`, playbooks; slimmed `Dockerfile`) | `~2–6s` wake + Chromium launch *(benchmark P50/P95 before cutover)* | Scale-to-zero (`auto_stop_machines = "stop"`), billed per second running (`2 GB RAM / 2 shared vCPU`) | Best balance of cost, private WireGuard/Tailscale networking, and minimal code changes |
| **Google Cloud Run** | **Yes** (same `Dockerfile` honoring `PORT`) | `~5–10s` wake + Chromium launch | Scale-to-zero (`min-instances=0`), monthly free tier, per-vCPU/RAM second billing | Strong alternative if already on GCP; pair with VPC connector + Cloud Run IAM |
| **Browserbase / Managed API** | No (requires rewriting RPC client to remote CDP) | `< 1s` | Higher per-hour browser pricing | Better only if built-in residential proxies/stealth are required |

### Non-Negotiable Security, Network & Durability Invariants

1. **Zero Secrets (`ADR-004`)**: Never pass Clerk JWTs, database DSNs, LLM API keys, Resend keys, or `BYOK_MASTER_KEY` into the serverless Playwright environment.
2. **Preserve Replay-Protected HMAC-SHA256 Auth (No Plain Bearer Tokens)**: `playwright_runner/server.py` **already** enforces constant-time HMAC-SHA256 request signing binding caller identity, path, timestamp, and payload via `PLAYWRIGHT_RPC_SECRET`. Keep this exact scheme on all `/rpc/*` routes — do **not** downgrade to a plain Bearer token.
3. **Private Network Preference Over Public HTTPS**: Prefer Fly private WireGuard / Tailscale networking (or Cloud Run IAM + ingress controls) instead of leaving `https://<app>.fly.dev` reachable from the open internet without edge restriction.
4. **SSRF Egress Blocklist (`playwright_runner/ssrf.py`)**: Already blocks `127.0.0.1`, RFC1918, `100.64.0.0/10` (Tailscale/CGNAT), `169.254.0.0/16` (AWS/GCP/Azure metadata), `fc00::/7` (covers Fly's `fdaa::/16` 6pn), `fe80::/10`, `.internal` (covers `metadata.google.internal`), `.local`, and `.localhost`. Add **`.flycast`** to `DENIED_SUFFIXES`.
5. **Disable Upstream Proxy Retries on `/rpc/submit`**: Configure the platform/proxy so failed or slow `POST /rpc/submit` requests are **never** transparently retried or replayed onto another machine. A proxy retry after container receipt causes silent double-submissions even when `ats_rpc_client.py` does not retry.
6. **Crash Recovery (`SUBMITTING → SUBMIT_UNKNOWN`)**: Persist `SUBMITTING` in Postgres with `lease_expires_at` **before** calling `/rpc/submit`. Never auto-retry `/rpc/submit` on timeout, 5xx, network drop, or wake failure; route any ambiguous outcome to `SUBMIT_UNKNOWN`.
7. **Correlated, PII-Free Observability**: Propagate `trace_id` and `job_id` headers across `juab-core → juab-playwright` for structured JSON logs. Never attach `user_id`, `email`, resume text, or screening answers to Prometheus labels or logs.
8. **No Shared Live Browser Sessions**: `CAPTCHA_PAUSED` returns a screenshot + direct ATS handoff link for manual completion. Override `JUAB_HANDOFF_BASE_URL` via env (current default in `server.py` is hardcoded to Tailscale IP `http://100.64.0.20:3000`).

---

## 2. Stateless File & Session Contract (Replaces Local Docker Bind Mounts)

In `local` mode (`docker-compose.yml`), `juab-core`, `juab-worker`, and `juab-playwright` share two local host volumes:
- `./artifacts:/app/artifacts` (`JUAB_ARTIFACTS_DIR`) — `/rpc/submit` reads `payload.pdf_path` from local disk, writes `confirmations/{job_id}.png` to local disk, and returns `confirmation_screenshot_path`.
- `./playwright_sessions:/app/sessions:ro` (`JUAB_SESSIONS_DIR`) — authenticated playbooks (`wellfound`, `indeed`, `myjobmag`, `jobberman`) read `<platform>_state.json` from local disk.

On ephemeral scale-to-zero containers, **neither volume exists**. Before flipping `PLAYWRIGHT_RPC_MODE=serverless`, define and implement a stateless transport contract (and update `.ai/doc-api.md` + `api/openapi/openapi.yaml` in the same change):

| Artifact | `local` Mode (Existing) | `serverless` Mode (Required) |
| :--- | :--- | :--- |
| **Tailored PDF input** | `pdf_path` on `/app/artifacts` | Short-lived pre-signed GET URL (R2/S3, e.g., 5-min TTL) **or** bounded base64 `pdf_bytes` payload validated by size cap and SHA-256 checksum (with `pdf_path` retained only for `local`). |
| **Confirmation & CAPTCHA screenshots** | Written to `/app/artifacts/confirmations/{job_id}.png` | Uploaded to object storage via short-lived pre-signed PUT URL **or** returned inline (bounded PNG bytes) so `juab-core` persists them before the machine stops. |
| **Authenticated session state (`<platform>_state.json`)** | Read-only bind mount `/app/sessions` | **Decision gate:** Either keep authenticated boards (`wellfound`, `indeed`, `myjobmag`, `jobberman`) restricted to `local` mode, or deliver encrypted per-request session blobs decrypted strictly in memory (never persisted to ephemeral disk). |

---

## 3. Suggested Daily Caps for `Option B` (`v1.2+` Multi-Tenant Only)

Because `Option B` removes the single `1.5 GB` VPS RAM bottleneck, daily caps in **`v1.2+`** no longer exist to prevent queue starvation on 1 Chromium slot. Instead, they protect:

1. **Per-user browser-minute margin** (especially on Tier 3 `$2/mo` BYOK plans),
2. **Runaway retry/bug protection**, and
3. **Shared egress IP reputation** (avoiding Cloudflare/ATS rate limits on Greenhouse/Lever/Ashby).

### Unit Cost Math (Fly.io / Cloud Run Scale-to-Zero)

- Typical ATS submit duration: **`45–60s`** (wake + fresh Chromium launch + form fill + screenshot upload).
- Compute cost per run (`2 GB RAM / 2 shared vCPU`): **`~$0.001 – $0.002 / run`** (`~$0.03 – $0.06 / user / mo` at 30 runs), excluding any optional dedicated IPv4 or object-storage egress fees.

| Plan / Tier (`v1.2+`) | Old Single-VPS Cap | **New `Option B` Daily Cap** | Monthly Ceiling | Margin Impact |
| :--- | :--- | :--- | :--- | :--- |
| **`Free` ($0)** | `0/day` | **`0/day`** | `0` | Still `0` (PDF download / manual apply only) |
| **`Flexible` Tier 3 ($2/mo BYOK)** | `3/day` | **`8/day`** *(fair-use)* | `~240/mo` max | `~$0.25–$0.48/mo` worst-case compute |
| **`Flexible` Tier 1–2 ($3.25–$5/mo BYOK)** | `5/day` | **`15/day`** | `~450/mo` max | `~$0.45–$0.90/mo` worst-case compute |
| **`Managed` ($8–$20/mo)** | `12/day` | **`20/day`** *(bounded by `monthly_app_quota`)* | Scaled to `amount_paid_usd_equiv` | Negligible browser cost vs. LLM cost |

- **Burst Control (`v1.2+`):** Enforce a per-tenant rate limit of **`max 3 submits / 10 min`** and a **global platform concurrency ceiling** (`PLAYWRIGHT_MAX_CONCURRENCY = 5`, with **`1` concurrent request per machine** — see Section 4.4).
- **`v1.1` Single-Tenant Default:** Keep `≤ 12/day` total human interrupts and `PLAYWRIGHT_MAX_CONCURRENCY = 1`.

---

## 4. Code & Deployment Changes (Delta Against Current Repo)

### Already Present in the Codebase (No Rework Needed)

- `PLAYWRIGHT_RPC_MODE: Literal["local", "serverless"] = "local"` — already in `src/core/config.py`.
- Unauthenticated `GET /healthz` (does not touch Chromium) — already in `playwright_runner/server.py`.
- Constant-time HMAC-SHA256 request signing on `/rpc/*` — already in `playwright_runner/server.py`.
- Per-request Chromium/context/Playwright teardown (`_close_browser_resources`) — already in `playwright_runner/server.py` *(an idle-close timer is unnecessary unless refactoring to a warm persistent browser)*.
- SSRF blocking for `127.0.0.1`, RFC1918, `100.64.0.0/10`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10`, `.internal`, `.local`, `.localhost` — already in `playwright_runner/ssrf.py`.

### 4.1 Configuration (`src/core/config.py`)

Add / adjust:

- `PLAYWRIGHT_RPC_TIMEOUT_SECONDS: int = 90` *(bump from `60s` after benchmarking real slim-image cold starts; verify `ats_rpc_client.py` lease expiry `max(60, timeout + 30)` = `120s` stays safely above RPC timeout)*
- `PLAYWRIGHT_MAX_CONCURRENCY: int = 1` *(set to `5` only when `PLAYWRIGHT_RPC_MODE == "serverless"` in `v1.2+`)*
- `PLAYWRIGHT_DAILY_CAP_FLEX_T3: int = 8` *(v1.2+)*
- `PLAYWRIGHT_DAILY_CAP_FLEX_T12: int = 15` *(v1.2+)*
- `PLAYWRIGHT_DAILY_CAP_MANAGED: int = 20` *(v1.2+)*
- `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD: float = 5.00` *(enforced by Budget Governor, not just an alert)*
- `JUAB_HANDOFF_BASE_URL` *(must be set explicitly in serverless env; do not fall back to `http://100.64.0.20:3000`)*

### 4.2 `playwright_runner/` Hardening

- **`playwright_runner/Dockerfile`**:
  - Replace the multi-browser `mcr.microsoft.com/playwright/python:v1.48.0-noble` (~1.5–2+ GB) base image with a **slim Chromium-only image** (`python:3.12-slim` + `playwright install --with-deps chromium`) to cut pull/cold-start time.
  - Honor `${PORT:-8100}` in `CMD` (required by Cloud Run / Fly.io).
- **`playwright_runner/server.py`**:
  - Support the stateless PDF/screenshot contract from Section 2 when `PLAYWRIGHT_RPC_MODE=serverless` (keeping `pdf_path` for `local`).
  - Forward/log `trace_id` and `job_id` in structured JSON logs with strict PII redaction.
  - Keep existing `app.state.browser_semaphore = asyncio.Semaphore(1)` and HMAC-SHA256 verification.
- **`playwright_runner/ssrf.py`**:
  - Add `.flycast` to `DENIED_SUFFIXES` (blocking Fly internal load-balancer hostnames alongside existing `.internal`, `.local`, `.localhost`, and `fc00::/7`).

### 4.3 `src/execution/ats_rpc_client.py`

- Handle cold-start HTTP `502`/`503` **only** on pre-submit read-only endpoints (`/rpc/render`, `/rpc/extract-form`, `/healthz`) with 1 short backoff retry.
- **Never** retry `/rpc/submit` automatically on timeout/5xx — route immediately to `SUBMIT_UNKNOWN`.
- Send `trace_id` / `job_id` correlation headers and emit PII-free latency metrics (`cold_start_suspected: bool`).
- When `PLAYWRIGHT_RPC_MODE == "serverless"`, serialize/upload PDF and persist returned/uploaded confirmation screenshots per Section 2.

### 4.4 Infrastructure Config (Fly.io Reference: `playwright_runner/fly.toml`)

```toml
[http_service]
  internal_port = 8100
  force_https = true
  auto_stop_machines = "stop"
  auto_start_machines = true
  min_machines_running = 0
  [http_service.concurrency]
    type = "requests"
    soft_limit = 1
    hard_limit = 1   # Must match Semaphore(1) in server.py to avoid queueing timeouts
```

- Machine size: `shared-cpu-2x`, `memory = "2048mb"`.
- Max machines: `5` (hard spend ceiling).
- **Proxy replay/retry disabled** on `/rpc/submit` (verify platform config / headers so cold-start failures never auto-replay POST requests).

### 4.5 Budget Governor Enforcement (Not Just Alerts)

- Track total monthly Playwright invocations & runtime duration in `spend_ledger` (tagged `provider='playwright_serverless'`).
- **Alert** operator (Telegram + email) at `80%` of `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` (`$4.00/mo`).
- **Hard-throttle / fall back** to `local` or pause new serverless submits when projected/actual spend crosses **`PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD`** (`$5.00/mo`) or combined monthly spend approaches `BUDGET_MONTHLY_CAP_USD`.

---

## 5. Testing Strategy (Without Weakening SSRF Rules)

Remote Fly.io/Cloud Run runners **cannot** reach local `127.0.0.1` / RFC1918 mock ATS servers because `ssrf.py` blocks private IPs. Split verification cleanly:

1. **Local Docker / CI Suite (Unit, Integration & Chaos):**
   - Run local mock Greenhouse/Lever/Ashby servers, SSRF block tests (`127.0.0.1`, RFC1918, `100.64.0.0/10`, `169.254.169.254`, `metadata.google.internal`, `*.flycast`), HMAC replay/401 tests, stateless PDF/screenshot round-trip tests, and `SIGKILL` chaos tests verifying `SUBMITTING → SUBMIT_UNKNOWN`.
2. **Serverless Staging Smoke Tests (Phase B3):**
   - Benchmark real cold-start P50/P95 (`/healthz` + `/rpc/render` against a public HTTPS test page and a dedicated public HTTPS mock ATS fixture, **never** relaxing `ssrf.py`).
   - Verify `hard_limit = 1` scales out to a second machine under 2 concurrent requests instead of queueing behind `Semaphore(1)`.
   - Simulate client timeout / drop mid-`/rpc/submit` and verify **no proxy replay** and clean routing to `SUBMIT_UNKNOWN`.

---

## 6. Phased Rollout (`v1.2` Cutover)

| Phase | Scope | Key Deliverable |
| :--- | :--- | :--- |
| **Phase B1: Stateless Contract & Container Readiness** | `playwright_runner/`, `.ai/doc-api.md`, `api/openapi/openapi.yaml` | Slim Chromium-only `Dockerfile` with `PORT` support, stateless PDF/screenshot contract, `.flycast` in `DENIED_SUFFIXES`, `JUAB_HANDOFF_BASE_URL` env override, `trace_id`/`job_id` header logging. |
| **Phase B2: Client, Caps & Budget Governor** | `src/` | Read-only cold-start retry in `ats_rpc_client.py`, stateless artifact adapter, `v1.2+` daily caps & burst limit (`3 / 10 min`), Budget Governor hard throttle on `provider='playwright_serverless'`. |
| **Phase B3: Deploy, Benchmark & Shadow Test** | Fly.io / Cloud Run | Deploy with `min_machines_running = 0`, `max_machines_running = 5`, `hard_limit = 1`, proxy replay disabled; benchmark cold starts, test public HTTPS mock fixtures, verify SSRF blocks and `SUBMIT_UNKNOWN` behavior. |
| **Phase B4: Cutover & Optional VPS Right-Sizing** | Production | Flip `PLAYWRIGHT_RPC_MODE=serverless` in `juab-core`; remove the `1.5 GB` `juab-playwright` container from `docker-compose.yml` (and optionally downgrade VPS RAM if chasing cost savings). |

---

## 7. Verification Checklist

- [ ] `.ai/doc-api.md` and `api/openapi/openapi.yaml` updated for the stateless PDF/screenshot RPC contract and config fields.
- [ ] Slim Chromium-only `Dockerfile` builds cleanly; real cold-start P95 + submit stays well within `PLAYWRIGHT_RPC_TIMEOUT_SECONDS` (`90s`) and `lease_expires_at` (`120s`).
- [ ] `fly.toml` sets `hard_limit = 1` and disables upstream proxy retries/replays on `/rpc/submit`.
- [ ] Timeout or connection drop during `/rpc/submit` routes strictly to `SUBMIT_UNKNOWN` (never double-submits).
- [ ] Existing HMAC-SHA256 replay-protected auth remains enforced on all `/rpc/*` routes (unauthenticated or stale requests return `401`).
- [ ] SSRF tests confirm `127.0.0.1`, RFC1918, `100.64.0.0/10`, `169.254.169.254`, `fc00::/7`, `metadata.google.internal`, and `*.flycast` are blocked.
- [ ] Budget Governor hard-throttles at `PLAYWRIGHT_SERVERLESS_MONTHLY_CAP_USD` (`$5.00/mo`) and respects `BUDGET_MONTHLY_CAP_USD`.
- [ ] `local` mode remains intact for dev/CI/rollback (`≤ 12/day`, `concurrency=1`); `v1.2` prod SaaS caps enforce `0` (`free`), `8` (`flexible` T3), `15` (`flexible` T1–2), `20` (`managed`), plus `3 submits / 10 min`.
- [ ] All quality gates pass: `ruff format --check .`, `ruff check .`, `mypy --strict src benchmarks`, `bandit -r src benchmarks -ll`, `pytest`.
