#!/usr/bin/env bash
set -euo pipefail

# Create a consistent SQLite backup (WAL-safe) and keep the last 10 backups.
# Usage:
#   ./tools/backup_db.sh [db_path] [backup_dir]

DB_PATH="${1:-/opt/my-little-spooly/filament.db}"
BACKUP_DIR="${2:-/opt/my-little-spooly-backups}"
KEEP=10

if [[ "${1:-}" != "" ]]; then
  DB_PATH="$1"
fi
if [[ "${2:-}" != "" ]]; then
  BACKUP_DIR="$2"
fi

if ! command -v sqlite3 >/dev/null 2>&1; then
  echo "Error: sqlite3 command not found. Please install sqlite3." >&2
  exit 1
fi

if [[ ! -f "$DB_PATH" ]]; then
  echo "Error: database not found: $DB_PATH" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
TS="$(date +%Y%m%d-%H%M%S)"
BASE="$(basename "$DB_PATH")"
OUT="$BACKUP_DIR/${BASE%.db}-${TS}.db"

sqlite3 "$DB_PATH" ".backup '$OUT'"
echo "Backup created: $OUT"

# Keep only the newest $KEEP backups for this DB base name.
mapfile -t files < <(ls -1t "$BACKUP_DIR"/"${BASE%.db}"-*.db 2>/dev/null || true)
if (( ${#files[@]} > KEEP )); then
  for ((i=KEEP; i<${#files[@]}; i++)); do
    rm -f -- "${files[$i]}"
    echo "Removed old backup: ${files[$i]}"
  done
fi
