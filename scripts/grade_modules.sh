#!/usr/bin/env bash
# grade_modules.sh [grade_modules.py options] SERIAL...: grade modules into module_qc_summary.
#
#   grade_modules.sh --need-iteration iteration_4 320MLF3TDSB0050 ...   after the final IV (task3)
#   grade_modules.sh --dry-run 320MLF3TDSB0050                          show, write nothing
#
# The bench venv has what the grading needs (asyncpg, PySimpleGUI); the GUI .venv does not.
# A failed grading never fails the IV run: the makefile ignores this exit code.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"

case "${MMTS_DRYRUN:-0}" in 1) echo "[dry-run] grading: $*"; exit 0;; esac

VENV="${MMTS_VENV:-}"
if [ -z "$VENV" ]; then
    VENV="$(MMTS_LANE= MMTS_REGISTRY_NAME= MMTS_PULLER_PORT= MMTS_KRIA_IP= MMTS_LANE_TRACK=0 \
            "$ROOT/scripts/task4_mmts_pedestal/on_client.sh" 'echo "${MMTS_VENV:-$MMTS_ROOT/venv}"' 2>/dev/null | tail -1)"
fi
[ -x "$VENV/bin/python3" ] || VENV=/data/hep/mmts/venv
[ -x "$VENV/bin/python3" ] || { echo "grading: skipped, no bench venv ($VENV)"; exit 0; }

# a database that does not answer must not hold the GUI up for long
exec timeout 900 env -u DISPLAY "$VENV/bin/python3" "$HERE/grade_modules.py" "$@"
