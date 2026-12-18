# Architecture — Get JUAB (`get-juab` v1.1)

For the authoritative 5-layer backend architecture, 21-state machine, and ADR log, see [`.ai/architecture.md`](../.ai/architecture.md) and [`.ai/progress-tracker.md`](../.ai/progress-tracker.md).

## Topology Summary
- **4 GB RAM / 2 vCPU VPS**: `juab-db` (`768 MB`, PostgreSQL 16 + `pgvector` + WAL/PITR), `juab-core` (`768 MB`, FastAPI + AsyncIO), `juab-web` (`384 MB`, Next.js), `juab-playwright` (`1.5 GB`, egress-only isolated Chromium runner).
- **Workstation Ollama**: `qwen2.5:14b` over Tailscale with `> 3s` automatic cloud-mini failover.
