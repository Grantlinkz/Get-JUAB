# Plan: Discovery & Queue Pipeline Worker (`src/worker.py`)

## Goal
Connect the existing ingestion, intelligence, synthesis, queue, and notification modules into a runnable background worker (`src/worker.py`) and Docker Compose service (`juab-worker`) so real job leads flow into PostgreSQL and appear in `juab-web` (`AUTO_SUBMIT=False` preserved).

## Components
1. `seed/feeds.json`: Declarative Tier A ATS board tokens (Greenhouse, Lever, Ashby) and Tier B Serper dork queries.
2. `src/worker.py`:
   - `run_discovery_once`: Polls Tier A (`AtsFeedPoller`) and Tier B (`TierBSearchClient`), runs `ThreeLayerDeduplicator` and `verify_job_freshness`, inserts unique live jobs as `DISCOVERED`, and emits `notify_job_event`.
   - `PipelineRunner`: Handles `LeaseWorker` stage execution (`DISCOVERED` -> `DEDUPED` -> `LIVE_VERIFIED` -> `GeoGate` -> `GEO_APPROVED` -> `ResumeTailor` -> `TAILORED` -> `ResumeSynthesizer` -> `VERIFIED` -> `AWAITING_APPROVAL` / `NO_CHANNEL`), plus `reap_expired_leases` and `TelegramSummaryNotifier` digest.
   - CLI (`python -m src.worker [--once] [--skip-discovery]`).
3. `docker-compose.yml`: Add `juab-worker` service sharing `Dockerfile.core` and `./artifacts:/app/artifacts`.
4. `tests/unit/test_worker_pipeline.py`: Unit tests with doubles/in-memory or mocked sessions verifying deduplication, stage transitions, and channel inference.

## Invariants
- `AUTO_SUBMIT=False` remains enforced; jobs pause at `AWAITING_APPROVAL` or `GEO_REVIEW`.
- Structured JSON logging with zero PII/secrets and no `print()`.
- All quality gates (`ruff`, `mypy --strict`, `bandit`, `pytest`) must pass.
