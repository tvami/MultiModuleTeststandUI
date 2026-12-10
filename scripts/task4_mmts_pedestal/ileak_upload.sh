#!/usr/bin/env bash
# ileak_upload.sh [ileak_upload.py options]: a leakage current estimate -> plots, CSV, module_ileak_estimate.
# Called by task5_hv/run_slots_hv.sh after ileak_run.sh. Runs on the GUI host with the bench venv
# (like db_upload.sh); the database part obeys MMTS_bench.db.upload. Never fails the run.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
CONF="${MMTS_CONF:-$ROOT/data/mmts_configurations.yaml}"

case "${MMTS_DRYRUN:-0}" in 1) echo "[dry-run] leakage estimate upload: $*"; exit 0;; esac

CLIENT="$(python3 "$ROOT/scripts/access_yaml_var.py" "$CONF" MMTS_bench.client_host)"
if [ -n "$CLIENT" ]; then
    echo "leakage estimate: upload skipped, the files are on $CLIENT (client_host)"; exit 0
fi
VENV="$(MMTS_LANE= MMTS_REGISTRY_NAME= MMTS_PULLER_PORT= MMTS_KRIA_IP= MMTS_LANE_TRACK=0 \
        "$HERE/on_client.sh" 'echo "${MMTS_VENV:-$MMTS_ROOT/venv}"' 2>/dev/null | tail -1)"
[ -x "$VENV/bin/python3" ] || { echo "leakage estimate: upload skipped, no bench venv ($VENV)"; exit 0; }
timeout 600 env -u DISPLAY MPLBACKEND=Agg "$VENV/bin/python3" "$HERE/ileak_upload.py" "$@"
exit 0
