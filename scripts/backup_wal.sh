#!/usr/bin/env bash
set -euo pipefail

# Get JUAB — Encrypted PostgreSQL 16 Base Backup + WAL Archive Script
# Targets Docker container `juab-db` (pgvector/pgvector:pg16) and `./wal_archive`.

DB_CONTAINER="${JUAB_DB_CONTAINER:-juab-db}"
POSTGRES_USER="${POSTGRES_USER:-juab}"
WAL_ARCHIVE_DIR="${JUAB_WAL_ARCHIVE_DIR:-./wal_archive}"
BACKUP_ROOT="${JUAB_BACKUP_ROOT:-./backups}"
ENCRYPTION_TOOL="${JUAB_ENCRYPTION_TOOL:-age}" # "age" or "openssl"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
STAGE_DIR="${BACKUP_ROOT}/staging_${TIMESTAMP}"
OUT_DIR="${BACKUP_ROOT}/${TIMESTAMP}"

mkdir -p "${STAGE_DIR}" "${OUT_DIR}"
trap 'rm -rf "${STAGE_DIR}"' EXIT

echo "[backup_wal] Running pg_basebackup from container ${DB_CONTAINER}..."
docker exec "${DB_CONTAINER}" pg_basebackup \
  -U "${POSTGRES_USER}" \
  -D /tmp/pg_basebackup_"${TIMESTAMP}" \
  -Ft -z -P -X fetch

docker cp "${DB_CONTAINER}:/tmp/pg_basebackup_${TIMESTAMP}" "${STAGE_DIR}/base"
docker exec "${DB_CONTAINER}" rm -rf "/tmp/pg_basebackup_${TIMESTAMP}"

echo "[backup_wal] Archiving base backup and WAL segments from ${WAL_ARCHIVE_DIR}..."
tar -C "${STAGE_DIR}" -cf "${STAGE_DIR}/base_backup.tar" base
tar -C "${WAL_ARCHIVE_DIR}" -czf "${STAGE_DIR}/wal_archive.tar.gz" .

if ! tar -tf "${STAGE_DIR}/base_backup.tar" >/dev/null 2>&1; then
  echo "[backup_wal] ERROR: base_backup.tar integrity check failed" >&2
  exit 1
fi
if ! gzip -t "${STAGE_DIR}/wal_archive.tar.gz"; then
  echo "[backup_wal] ERROR: wal_archive.tar.gz integrity check failed" >&2
  exit 1
fi

encrypt_file() {
  local src="$1"
  local dst="$2"
  if [[ "${ENCRYPTION_TOOL}" == "age" ]]; then
    : "${JUAB_AGE_RECIPIENT:?Set JUAB_AGE_RECIPIENT when JUAB_ENCRYPTION_TOOL=age}"
    age -r "${JUAB_AGE_RECIPIENT}" -o "${dst}" "${src}"
  elif [[ "${ENCRYPTION_TOOL}" == "openssl" ]]; then
    : "${JUAB_BACKUP_PASSPHRASE:?Set JUAB_BACKUP_PASSPHRASE when JUAB_ENCRYPTION_TOOL=openssl}"
    openssl enc -aes-256-cbc -pbkdf2 -salt -in "${src}" -out "${dst}" -pass env:JUAB_BACKUP_PASSPHRASE
  else
    echo "[backup_wal] ERROR: Unsupported JUAB_ENCRYPTION_TOOL=${ENCRYPTION_TOOL}" >&2
    exit 1
  fi
}

if [[ "${ENCRYPTION_TOOL}" == "age" ]]; then
  EXT="age"
else
  EXT="enc"
fi

encrypt_file "${STAGE_DIR}/base_backup.tar" "${OUT_DIR}/base_backup.tar.${EXT}"
encrypt_file "${STAGE_DIR}/wal_archive.tar.gz" "${OUT_DIR}/wal_archive.tar.gz.${EXT}"

sha256sum "${OUT_DIR}/base_backup.tar.${EXT}" "${OUT_DIR}/wal_archive.tar.gz.${EXT}" > "${OUT_DIR}/SHA256SUMS"
echo "[backup_wal] Encrypted backup verified at ${OUT_DIR}"

if [[ -n "${JUAB_OFFHOST_SYNC_CMD:-}" ]]; then
  echo "[backup_wal] Syncing ${OUT_DIR} to off-host storage..."
  eval "${JUAB_OFFHOST_SYNC_CMD} \"${OUT_DIR}\""
fi
