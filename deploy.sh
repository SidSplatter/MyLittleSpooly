#!/usr/bin/env bash
set -euo pipefail

# Deploy My Little Spooly to a Raspberry Pi via rsync.
# Usage:
#   ./deploy.sh [user@host] [--dry-run|--apply]
#   PI_TARGET=user@host ./deploy.sh --apply
#
# Default is --dry-run. Real sync happens only with --apply.

TARGET="${PI_TARGET:-}"
MODE="--dry-run"

for arg in "$@"; do
  case "$arg" in
    --dry-run) MODE="--dry-run" ;;
    --apply) MODE="--apply" ;;
    --help|-h)
      sed -n '1,20p' "$0"
      exit 0
      ;;
    *)
      if [[ -z "$TARGET" ]]; then
        TARGET="$arg"
      else
        echo "Unknown argument: $arg" >&2
        exit 2
      fi
      ;;
  esac
done

if [[ -z "$TARGET" ]]; then
  echo "Error: missing target. Provide user@host as argument or PI_TARGET env var." >&2
  echo "Example: PI_TARGET=pi@raspberrypi ./deploy.sh --dry-run" >&2
  exit 2
fi

REMOTE_DIR="/opt/my-little-spooly/"
RSYNC_ARGS=(
  -avz --delete
  --exclude '.git/'
  --exclude '.venv/'
  --exclude '__pycache__/'
  --exclude '.pytest_cache/'
  --exclude '.env'
  --exclude '*.db'
  --exclude '*.db-wal'
  --exclude '*.db-shm'
  --exclude 'backups/'
)

if [[ "$MODE" == "--dry-run" ]]; then
  RSYNC_ARGS+=(--dry-run)
  echo "[DRY-RUN] No files will be changed. Use --apply for a real sync."
else
  echo "[APPLY] Syncing to ${TARGET}:${REMOTE_DIR}"
fi

rsync "${RSYNC_ARGS[@]}" ./ "${TARGET}:${REMOTE_DIR}"
