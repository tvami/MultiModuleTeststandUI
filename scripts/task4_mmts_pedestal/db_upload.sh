#!/usr/bin/env bash
# db_upload.sh [db_upload_pedestal.py options]: archived pedestal runs into the local DB.
#
#   db_upload.sh --runtag S3_20261202_170126 --dry-run     show what would go in
#   db_upload.sh --serial 320MLF3TDSB0050                  backfill one module
#   db_upload.sh --auto --lane S3 --runtag ...             the runner, after each slot
#                                                          (does nothing unless MMTS_bench.db.upload)
#
# Runs on the GUI host: it needs the run records under logs/, the config and the DB
# login of the module-testing GUI. The pedestal files must be on this host too, which
# they are when MMTS_bench.client_host is empty (the client is this machine).
# A failed upload never fails the run: the runner ignores this exit code.
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
CONF="${MMTS_CONF:-$ROOT/data/mmts_configurations.yaml}"

case "${MMTS_DRYRUN:-0}" in 1) echo "[dry-run] db upload: $*"; exit 0;; esac

CLIENT="$(python3 "$ROOT/scripts/access_yaml_var.py" "$CONF" MMTS_bench.client_host)"
if [ -n "$CLIENT" ]; then
    echo "db upload: skipped, the pedestal files are on $CLIENT (client_host) and uploading from there is not set up"
    exit 0
fi

# The client's paths and its venv (uproot, asyncpg); the GUI .venv has neither.
paths="$(MMTS_LANE= MMTS_REGISTRY_NAME= MMTS_PULLER_PORT= MMTS_KRIA_IP= MMTS_LANE_TRACK=0 \
         "$HERE/on_client.sh" 'echo "${RESULTS_DIR:-$MMTS_ROOT/Results}"; echo "${MMTS_VENV:-$MMTS_ROOT/venv}"' 2>/dev/null)"
RESULTS="$(printf '%s\n' "$paths" | sed -n 1p)"
VENV="$(printf '%s\n' "$paths" | sed -n 2p)"
[ -d "$RESULTS" ] && [ -x "$VENV/bin/python3" ] || {
    echo "db upload: skipped, cannot find the results directory ($RESULTS) or the bench venv ($VENV)"; exit 0; }

# A database that does not answer must not hold a run up for long.
exec timeout 900 "$VENV/bin/python3" "$HERE/db_upload_pedestal.py" --results "$RESULTS" "$@"
