#!/usr/bin/env bash
# batch_folders.sh [batch_folders.py options]: refresh /data/hep/mmts/Batches/<batch>/<shelf>/<module>/
# (links into Results/, plus each changed batch's report). Read-only on the database.
# Called by task5_hv/run_slots_hv.sh at the end of every pedestal run; never fails the run.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${MMTS_DRYRUN:-0}" in 1) echo "[dry-run] batch folders: $*"; exit 0;; esac

VENV="${MMTS_VENV:-/data/hep/mmts/venv}"
[ -x "$VENV/bin/python3" ] || { echo "batch folders: skipped, no bench venv ($VENV)"; exit 0; }

# lanes finish one after the other or together: one refresh at a time
LOCK="${MMTS_BATCHES_DIR:-/data/hep/mmts/Batches}/.lock"
mkdir -p "$(dirname "$LOCK")" 2>/dev/null
exec 9>"$LOCK"
flock -w 600 9 || { echo "batch folders: skipped, another refresh held the lock for 10 min"; exit 0; }
timeout 900 env -u DISPLAY "$VENV/bin/python3" "$HERE/batch_folders.py" "$@"
exit 0
