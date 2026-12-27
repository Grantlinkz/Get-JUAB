#!/usr/bin/env bash
set -euo pipefail

# Get JUAB — Encrypted PostgreSQL 16 WAL/PITR Restore Script
# Restores base backup + WAL segments into `juab-db` volume, configures
# `recovery.signal` + `recovery_target_timeline = 'latest'`, and prints Runbook 3 checklist.

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <backup_dir>" >&2
  exit 1
fi

BACKUP_DIR="$1"
DB_CONTAINER="${JUAB_DB_CONTAINER:-juab-db}"
WAL_ARCHIVE_DIR="${JUAB_WAL_ARCHIVE_DIR:-./wal_archive}"
ENCRYPTION_TOOL="${JUAB_ENCRYPTION_TOOL:-age}" # "age" or "openssl"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "${STAGE_DIR}"' EXIT

echo "[restore_pitr] Verifying checksums in ${BACKUP_DIR}..."
(cd "${BACKUP_DIR}" && sha256sum -c SHA256SUMS)

decrypt_file() {
  local src="$1"
  local dst="$2"
  if [[ "${ENCRYPTION_TOOL}" == "age" ]]; then
    : "${JUAB_AGE_IDENTITY:?Set JUAB_AGE_IDENTITY when JUAB_ENCRYPTION_TOOL=age}"
    age -d -i "${JUAB_AGE_IDENTITY}" -o "${dst}" "${src}"
  elif [[ "${ENCRYPTION_TOOL}" == "openssl" ]]; then
    : "${JUAB_BACKUP_PASSPHRASE:?Set JUAB_BACKUP_PASSPHRASE when JUAB_ENCRYPTION_TOOL=openssl}"
    openssl enc -d -aes-256-cbc -pbkdf2 -in "${src}" -out "${dst}" -pass env:JUAB_BACKUP_PASSPHRASE
  else
    echo "[restore_pitr] ERROR: Unsupported JUAB_ENCRYPTION_TOOL=${ENCRYPTION_TOOL}" >&2
    exit 1
  fi
}

if [[ "${ENCRYPTION_TOOL}" == "age" ]]; then
  EXT="age"
else
  EXT="enc"
fi

decrypt_file "${BACKUP_DIR}/base_backup.tar.${EXT}" "${STAGE_DIR}/base_backup.tar"
decrypt_file "${BACKUP_DIR}/wal_archive.tar.gz.${EXT}" "${STAGE_DIR}/wal_archive.tar.gz"

echo "[restore_pitr] Stopping and draining juab-worker, juab-core, and juab-db before volume restore..."
docker compose stop -t 30 juab-worker || true
docker compose stop juab-core || true
docker compose stop "${DB_CONTAINER}"

mkdir -p "${WAL_ARCHIVE_DIR}"
tar -C "${WAL_ARCHIVE_DIR}" -xzf "${STAGE_DIR}/wal_archive.tar.gz"
tar -C "${STAGE_DIR}" -xf "${STAGE_DIR}/base_backup.tar"

echo "[restore_pitr] Restoring PostgreSQL data directory and configuring PITR..."
docker compose run --rm --no-deps -v "${STAGE_DIR}:/restore_stage:ro" --entrypoint bash "${DB_CONTAINER}" -c "
  test -r /restore_stage/base/base.tar.gz &&
  rm -rf /var/lib/postgresql/data/* &&
  tar -xf /restore_stage/base/base.tar.gz -C /var/lib/postgresql/data &&
  if [ -f /restore_stage/base/pg_wal.tar.gz ]; then
    tar -xf /restore_stage/base/pg_wal.tar.gz -C /var/lib/postgresql/data/pg_wal
  fi &&
  touch /var/lib/postgresql/data/recovery.signal &&
  echo \"restore_command = 'cp /var/lib/postgresql/wal_archive/%f %p'\" >> /var/lib/postgresql/data/postgresql.auto.conf &&
  echo \"recovery_target_timeline = 'latest'\" >> /var/lib/postgresql/data/postgresql.auto.conf
"

docker compose up -d "${DB_CONTAINER}"

cat <<'EOF'

========================================================================
RUNBOOK 3 — POST-RESTORE LEDGER RECONCILIATION CHECKLIST (MANDATORY)
========================================================================
Do NOT start `juab-worker` or normal `juab-core` workers until you complete these steps:
1. Verify PostgreSQL 16 finished WAL replay and exited recovery mode:
     docker exec juab-db psql -U juab -d juab -c "SELECT pg_is_in_recovery();"
2. Start `juab-core` in API-only maintenance mode (keep `juab-worker` stopped)
   so the reconciliation API is reachable:
     docker compose up -d --no-deps juab-core
3. Reconcile `email_outbox` rows in `SENDING` against Resend sent logs
   and IMAP `Message-ID` records.
4. Reconcile all `SUBMIT_UNKNOWN` and restored in-flight `SUBMITTING` leads
   against ATS confirmation emails, Playwright screenshots, and ATS portals
   via `POST /v1/leads/{job_id}/reconcile`.
5. Start `juab-worker` and `juab-web` and resume normal operation once reconciliation is complete:
     docker compose up -d juab-core juab-worker juab-web
========================================================================
EOF
