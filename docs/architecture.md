# Architecture — Get JUAB (`get-juab` v1.1)

For the authoritative 5-layer backend architecture, 21-state machine, and ADR log, see [`.ai/architecture.md`](../.ai/architecture.md) and [`.ai/progress-tracker.md`](../.ai/progress-tracker.md).

## Topology Summary
- **4 GB RAM / 2 vCPU VPS**: `juab-db` (`768 MB`, PostgreSQL 16 + `pgvector` + WAL/PITR), `juab-core` (`768 MB`, FastAPI + AsyncIO), `juab-web` (`384 MB`, Next.js), `juab-playwright` (`1.5 GB`, egress-only isolated Chromium runner).
- **Workstation Ollama**: `qwen2.5:14b` over Tailscale with `> 3s` automatic cloud-mini failover.

## Post-v1.1 Extension ADRs
- **ADR-007: Authenticated Wellfound & Indeed Playbooks via Local `storage_state` Refresh**: To support authenticated `wellfound.com` and `indeed.com` Easy Apply flows without installing `xvfb`/`x11vnc`/`novnc` inside `juab-playwright` (preserving the `1536m` RAM cap and zero-published-ports isolation) and without storing plaintext passwords, operators refresh sessions locally via `playwright_runner/auth_refresh.py` and sync `<platform>_state.json` to `./playwright_sessions:/app/sessions:ro`. **ToS & Account-Lock Risk Acceptance**: Wellfound and Indeed actively detect headless automation; higher `CAPTCHA_PAUSED`/`BOT_BLOCKED` rates and potential account rate-limits/locks are mitigated by `AUTO_SUBMIT=False`, `≤ 12/day` HITL caps, and a per-platform circuit breaker.
