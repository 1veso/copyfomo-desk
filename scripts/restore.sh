#!/usr/bin/env bash
set -euo pipefail

# Copyfomo Desk verified backup restore script (uses Python stdlib sqlite3 — no external CLI needed)
# Usage: scripts/restore.sh <path/to/backup.db.gz> [target_db_path]
if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <backup.db.gz> [target_db_path]" >&2
  exit 1
fi

BACKUP_GZ="$1"
TARGET_DB="${2:-data/desk.db}"

if [ ! -f "$BACKUP_GZ" ]; then
  echo "ERROR: Backup file not found: $BACKUP_GZ" >&2
  exit 1
fi

TMP_DB="$(mktemp /tmp/copyfomo_restore_XXXXXX.db)"
trap 'rm -f "$TMP_DB"' EXIT

echo "[restore] Decompressing $BACKUP_GZ..."
gzip -dc "$BACKUP_GZ" > "$TMP_DB"

echo "[restore] Verifying SQLite integrity..."
CHK=$(python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('PRAGMA integrity_check').fetchone()[0])" "$TMP_DB")
if [ "$CHK" != "ok" ]; then
  echo "ERROR: Backup integrity check failed: $CHK" >&2
  exit 1
fi

mkdir -p "$(dirname "$TARGET_DB")"
if [ -f "$TARGET_DB" ]; then
  PRE_BAK="${TARGET_DB}.pre_restore_$(date +%Y%m%d_%H%M%S).bak"
  cp "$TARGET_DB" "$PRE_BAK"
  echo "[restore] Preserved existing DB at $PRE_BAK"
fi

rm -f "${TARGET_DB}-wal" "${TARGET_DB}-shm"
cp "$TMP_DB" "$TARGET_DB"
chmod 600 "$TARGET_DB"

CHK2=$(python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('PRAGMA integrity_check').fetchone()[0])" "$TARGET_DB")
echo "[restore] Restored $TARGET_DB (integrity_check=$CHK2)"
