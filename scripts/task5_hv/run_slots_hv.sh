#!/usr/bin/env bash
# run_slots_hv.sh: pedestals versus bias voltage, every filled slot, one at a time.
# Env (from makefile_task5): moduleIDA/B/C (empty skips the slot) powerBoardA/B/C
#   nRUNS label skipPROBE runTAG bringupTRIES biasVOLTS hvSwitch trimPEDS
#   hvParallel maxLEAK leakCHECK useHV temperature humidity ivGATE endRETRY immRETRY
#   biasWATCH ivBUDGET (2026-12-10 bias guard: a point counts only if the Keithley never sat at
#   its compliance -- its own flag at the set point, then hv.py peek every 10 s while the
#   pedestals run; a parallel round is formed only if the modules' IVs fit the budget, the
#   highest otherwise runs alone at its lane's end)
#
# task4's run_slots.sh with a bias loop. Per slot: bring-up and gate (run_slot.sh,
# no pedestal), take the Keithley (hv_lock.sh), route the HV, HV on, leakage check,
# then per BV: set, settle, nRUNS pedestals (ped_run.sh, no new bring-up), hexmaps.
# HV to 0 and output off ALWAYS, including on Stop and on any failure.
# SEQUENTIAL: one Kria, one i2c-server, one daq-server, one HV cable. Never -j.
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
T4="$ROOT/scripts/task4_mmts_pedestal"
ON_CLIENT="$T4/on_client.sh"
PARAMS="$T4/board_params.py"
COLLECT="$T4/collect_plots.sh"
SWITCH="$HERE/hv_switch.py"
CONF="${MMTS_CONF:-$ROOT/data/mmts_configurations.yaml}"
. "$HERE/hv_lock.sh"

cfg() { python3 "$ROOT/scripts/access_yaml_var.py" "$CONF" "$1"; }

# A GUI lane's run commands record their client session, so its Stop ends only
# this lane's processes. hv.sh turns this off for its own calls.
export MMTS_LANE_TRACK=1

# Room conditions: numbers or empty, since they reach a client command line.
TEMP="${temperature:-}"; RH="${humidity:-}"
case "$TEMP" in *[!0-9.-]*) echo "temperature must be a number, got '$TEMP'"; exit 2;; esac
case "$RH"   in *[!0-9.]*)  echo "humidity must be a number, got '$RH'";      exit 2;; esac
printf '\n########## conditions: %s C, %s %%RH   [%s]\n' "${TEMP:-?}" "${RH:-?}" "$(date '+%H:%M:%S %Z')"
# on_client.sh hands these to every bench command: hexmap_robust.py puts them in the map title
export MMTS_TEMP="$TEMP" MMTS_RH="$RH"

# archive_runs SLOT DUT SINCE: no-HV runs into <serial>/hexmaps/ (HV runs archive in pedestals_at)
archive_runs() {
    case "${MMTS_DRYRUN:-0}" in 1) echo "[dry-run] archive: slot $1 $2"; return 0;; esac
    "$T4/on_client.sh" "
    slot=$1; dut=$2; since=$3; rtag='${runTAG:-}'
"'
    serial=$("$MM/module_of.py" "$slot" 2>/dev/null) || exit 0
    [ -n "$serial" ] || exit 0
    for d in "$RESULTS_DIR/$serial/$dut/pedestal_run"/run_*; do
        [ -f "$d/pedestal_run0.root" ] || continue
        MMTS_ARCHIVE=1 MMTS_ARCHIVE_SINCE="$since" MMTS_RUNTAG="$rtag" \
            "${MMTS_VENV:-$MMTS_ROOT/venv}/bin/python3" "$MM/hexmap_robust.py" "$d" 2>&1 | grep "^hexmap_archive"
    done; true
' || echo "WARNING: hexmap archive failed for slot $1 (the run itself is fine)"
}

# db_upload: this run tag's archived pedestals into the local DB, if MMTS_bench.db.upload.
# Whatever is not in yet goes in, so the last call also catches an earlier slot's miss.
# Never fails the run; the full output is in logs/lanes/<lane>/<runTAG>_db.log.
db_upload() {
    [ -n "${runTAG:-}" ] || return 0
    local log="$ROOT/logs/lanes/${MMTS_LANE:-nolane}/${runTAG}_db.log"
    mkdir -p "$(dirname "$log")" 2>/dev/null
    "$T4/db_upload.sh" --auto ${MMTS_LANE:+--lane "$MMTS_LANE"} --runtag "$runTAG" 2>&1 \
        | tee -a "$log" | grep -E "^db upload|^\[dry-run\] db upload" || true
}

# grade: when the page's "grade" box was ticked, grade this lane's modules that have their
# iteration_4 IV (hgcal-module-testing-gui's grading, into module_qc_summary). After the
# upload, so the grade sees this run's pedestals. Never fails the run; the full output is
# in logs/lanes/<lane>/<runTAG>_grade.log.
grade() {
    [ "${gradeMODULES:-0}" = "1" ] || return 0
    local mods="" S raw
    for S in ${slots:-A B C}; do
        eval "raw=\${moduleID$S:-}"
        [ -n "$raw" ] && mods="$mods $raw"
    done
    [ -n "$mods" ] || return 0
    local log="$ROOT/logs/lanes/${MMTS_LANE:-nolane}/${runTAG:-run}_grade.log"
    mkdir -p "$(dirname "$log")" 2>/dev/null
    echo "grading:$mods (only those with an iteration_4 IV)"
    bash "$ROOT/scripts/grade_modules.sh" --need-iteration iteration_4 $mods 2>&1 \
        | tee -a "$log" | grep -E "^grading|^\[dry-run\] grading" || true
}

# batch_folders: refresh the batch view /data/hep/mmts/Batches/<batch>/<shelf>/<module>/ (links
# into Results/, nothing moved) and the changed batches' reports. Last, so it sees this run's
# runs and grades. Read-only on the database; never fails the run; output in
# logs/lanes/<lane>/<runTAG>_batches.log.
batch_folders() {
    local log="$ROOT/logs/lanes/${MMTS_LANE:-nolane}/${runTAG:-run}_batches.log"
    mkdir -p "$(dirname "$log")" 2>/dev/null
    bash "$ROOT/scripts/batch_folders.sh" 2>&1 \
        | tee -a "$log" | grep -E "^batch folders|^\[dry-run\] batch folders" || true
}

# Trigger links dropped for a dead ROC half (ped_run.sh -> trg_diag.sh) last ONE lane run:
# Results/<serial>/.trg_dropped_<S> and .trg_pending_<S> go at the start and at the end, for
# the modules on the form and whatever the registry holds. trg_note S: the dropped links.
trg_reset() {
    [ "${MMTS_DRYRUN:-0}" = 1 ] && return 0
    local S raw sers=""
    for S in ${slots:-A B C}; do
        eval "raw=\${moduleID$S:-}"
        raw=$(printf '%s' "$raw" | tr 'a-z' 'A-Z' | tr -cd 'A-Z0-9')
        [ -n "$raw" ] && sers="$sers $S:$raw"
    done
    "$ON_CLIENT" "
    for p in $sers; do rm -f \"\${RESULTS_DIR:-\$MMTS_ROOT/Results}/\${p#*:}/.trg_dropped_\${p%%:*}\" \"\${RESULTS_DIR:-\$MMTS_ROOT/Results}/\${p#*:}/.trg_pending_\${p%%:*}\"; done
    for s in A B C; do ser=\$(\"\$MM/module_of.py\" \$s 2>/dev/null) || continue
        [ -n \"\$ser\" ] && rm -f \"\${RESULTS_DIR:-\$MMTS_ROOT/Results}/\$ser/.trg_dropped_\$s\" \"\${RESULTS_DIR:-\$MMTS_ROOT/Results}/\$ser/.trg_pending_\$s\"; done; true
" >/dev/null 2>&1 || true
}
trg_note() {
    local S="$1" raw
    if [ "${MMTS_DRYRUN:-0}" = 1 ]; then
        case ",${MMTS_DRYRUN_TRG_DROPPED:-}," in *",$S:"*) printf '%s' "${MMTS_DRYRUN_TRG_DROPPED#*$S:}" | cut -d, -f1;; esac
        return 0
    fi
    eval "raw=\${moduleID$S:-}"
    raw=$(printf '%s' "$raw" | tr 'a-z' 'A-Z' | tr -cd 'A-Z0-9')
    [ -n "$raw" ] || return 0
    "$ON_CLIENT" "ser=\$(\"\$MM/module_of.py\" $S 2>/dev/null) || ser=$raw; [ -n \"\$ser\" ] || ser=$raw
    cat \"\${RESULTS_DIR:-\$MMTS_ROOT/Results}/\$ser/.trg_dropped_$S\" 2>/dev/null; true" 2>/dev/null | paste -sd ';' | sed 's/;/; /g'
}
trg_reset

# A dead ROC half the database already knows of (deadhalf_db.py: every pedestal of the module,
# any status or station, a half dead in at least half of them): one DEADHALF line per slot for
# the page, before any hardware. Known dead (DBDEAD_<S>): that chip's trigger links are dropped
# before the first bring-up (trg_predrop.sh, after the registry below), no check on the bench.
# Not known: a trigger link that will not align is checked by the bench (ped_run.sh -> trg_diag.sh).
for S in ${slots:-A B C}; do
    eval "raw=\${moduleID$S:-}"
    eval "DBDEAD_$S="
    [ -n "$raw" ] || continue
    dline=$(python3 "$HERE/deadhalf_db.py" --conf "$CONF" "$raw" 2>/dev/null | tail -1)
    case "$dline" in
        DEAD*) eval "DBDEAD_$S=\"\$(printf '%s' \"\$dline\" | cut -f2)\""
               echo "DEADHALF $S database: $(printf '%s' "$dline" | cut -f2) dead ($(printf '%s' "$dline" | cut -f3))" ;;
        OK*)   echo "DEADHALF $S database: none ($(printf '%s' "$dline" | cut -f3))" ;;
    esac
done

# HV off: exactly the Multi Pedestal Run, with N pedestals per slot under the
# plain label. Nothing below this case runs, so the Keithley is never opened.
case "${useHV:-1}" in
    0) START=$(date +%s)
       bash "$T4/run_slots.sh"; rc=$?
       for S in ${slots:-A B C}; do
           eval "raw=\${moduleID$S:-}"
           [ -n "$raw" ] && archive_runs "$S" "Mux${S}_${label:-ped}" "$START"
       done
       db_upload
       for S in ${slots:-A B C}; do
           n=$(trg_note "$S"); [ -n "$n" ] && echo "TRIGGER LINK DROPPED $S: $n"
       done
       trg_reset
       grade
       batch_folders
       exit $rc ;;
    1) ;;
    *) echo "useHV must be 0 or 1, got '${useHV}'"; exit 2 ;;
esac

SLOTS="${slots:-A B C}"
NRUNS="${nRUNS:-5}"
LABEL="${label:-ped}"
SKIP_PROBE="${skipPROBE:-1}"
TRIES="${bringupTRIES:-4}"
RUNTAG="${runTAG:-run1}"
BIAS="${biasVOLTS:-1,10,100,300,300,500}"

# HV settings: the form wins, then the config, then a safe default.
HVSWITCH="${hvSwitch:-$(cfg MMTS_bench.hv.switch)}"; HVSWITCH="${HVSWITCH:-none}"
SETTLE="$(cfg MMTS_bench.hv.settle_s)";             SETTLE="${SETTLE:-5}"
LEAKV="$(cfg MMTS_bench.hv.leak_check_volts | tr -d '[],')"
LEAKV="${LEAKV:-0 1 10 100 300}"
MAXLEAK="${maxLEAK:-$(cfg MMTS_bench.hv.leak_abort_uA)}"; MAXLEAK="${MAXLEAK:-1}"
# 0 = no leakage check: the bias loop has no abort of its own, so only the
# compliance protects the module.
LEAKCHK="${leakCHECK:-$(cfg MMTS_bench.hv.leak_check)}"
case "$LEAKCHK" in 0|false|False|FALSE|no) LEAKCHK=0 ;; *) LEAKCHK=1 ;; esac
PAUSE_TIMEOUT="$(cfg MMTS_bench.hv.pause_timeout_s)";     PAUSE_TIMEOUT="${PAUSE_TIMEOUT:-3600}"
# how long a slot waits for another lane to give the Keithley back
LOCK_TIMEOUT="$(cfg MMTS_bench.hv.lock_timeout_s)";       LOCK_TIMEOUT="${LOCK_TIMEOUT:-14400}"
# Compliance and the instrument ceiling are the Keithley's own, not the bench's.
LIMIT_A="$(cfg MMTS_hardwares.keithley.CurrentLimit)";    LIMIT_A="${LIMIT_A:-10e-6}"
LIMIT_UA="$(python3 -c "print(float('$LIMIT_A') * 1e6)")"
HVMAX="$(cfg MMTS_hardwares.keithley.MaxVoltage)";        HVMAX="${HVMAX:-800}"
# Parallel bias: every lane's slot S biased together by one Keithley (hv_parallel.sh).
PARALLEL="${hvParallel:-$(cfg MMTS_bench.hv.parallel_bias)}"
case "$PARALLEL" in 1|true|True|TRUE|yes) PARALLEL=1 ;; *) PARALLEL=0 ;; esac
PAR_WAIT="$(cfg MMTS_bench.hv.parallel_wait_s)";             PAR_WAIT="${PAR_WAIT:-900}"
# Trimming: at TRIM_V one untrimmed reference pedestal, then trim_run.sh, then
# the whole bias list on the trimmed config (named <label>_trimmed).
TRIM="${trimPEDS:-$(cfg MMTS_bench.hv.trim_pedestals)}"
case "$TRIM" in 0|false|False|FALSE|no) TRIM=0 ;; *) TRIM=1 ;; esac
TRIM_V="$(cfg MMTS_bench.hv.trim_volts)"; TRIM_V="${TRIM_V:-300}"
# The fresh bring-up before the first low-bias pedestal after the trim (2026-12-09: default
# "failed"). trimREUP from the env wins, then MMTS_bench.hv.trim_rebringup:
#   failed   only after a failed trim. A good trim leaves its fits on the chips (each scan writes
#            its own), as every pedestal above LOWBIAS_V already relies on; the first low-bias
#            pedestal checks the readback, and a failed, short or void run there gets a fresh
#            bring-up and one retry (ped_run.sh PED_RETRY_BRINGUP).
#   refused  also after a good trim with any refused DAQ start (TRIM-STARTS from trim_run.sh)
#   always   after every trim, the way before 2026-12-09 (about 67 s per slot)
TRIM_REUP="${trimREUP:-$(cfg MMTS_bench.hv.trim_rebringup)}"; TRIM_REUP="${TRIM_REUP:-failed}"
# Trigger links in the pedestals (2026-12-09: default 2). pedTRGKEEP from the env wins, then
# MMTS_bench.hv.ped_trg_keep: the pedestal runs list only that many trigger links, the widest-
# window ones of the module's latest gate delay scan (ped_run.sh PED_TRG_KEEP); 0 = every link.
# The analyses read only DAQ links; a narrow trigger link only makes daq-server refuse START.
PED_TRG_KEEP="${pedTRGKEEP:-$(cfg MMTS_bench.hv.ped_trg_keep)}"; PED_TRG_KEEP="${PED_TRG_KEEP:-2}"
# the SUM of the round's leak-check currents must fit this; default half the compliance
PAR_SUM_UA="$(cfg MMTS_bench.hv.parallel_sum_uA)"; PAR_SUM_UA="${PAR_SUM_UA:-$(python3 -c "print(float('$LIMIT_UA') / 2)")}"
# End-of-lane retry: after every slot has had its turn, a slot that failed gets one more try
# (endRETRY from the form/env wins, then MMTS_bench.hv.end_of_lane_retry, default on).
ENDRETRY="${endRETRY:-$(cfg MMTS_bench.hv.end_of_lane_retry)}"
case "$ENDRETRY" in 0|false|False|FALSE|no) ENDRETRY=0 ;; *) ENDRETRY=1 ;; esac
# Immediate retry (2026-12-08: default OFF). Off, a failed slot does NOT retry before its lane
# moves on: it goes straight to the end-of-lane retry, so the lane stays in step with the other
# shelves and every shelf's retries share the last parallel round(s). On (immRETRY=1 or
# MMTS_bench.hv.immediate_retry: true), the old way: retry right away, then the end-of-lane retry.
# With the end-of-lane retry off, the immediate retry stays on (a failure must get its retry).
IMMRETRY="${immRETRY:-$(cfg MMTS_bench.hv.immediate_retry)}"
case "$IMMRETRY" in 1|true|True|TRUE|yes) IMMRETRY=1 ;; *) IMMRETRY=0 ;; esac
[ "$ENDRETRY" = 0 ] && IMMRETRY=1
# Leakage current estimate (the single-module stand's, at 500 V): ileakESTIMATE from the form/env
# wins, then MMTS_bench.hv.leakage_estimate, default on. Only for a module whose own IV at the
# run temperature reads >= 2 uA at 500 V (ileak_decide.py); see ileak_point.
ILEAK="${ileakESTIMATE:-$(cfg MMTS_bench.hv.leakage_estimate)}"
case "$ILEAK" in 0|false|False|FALSE|no) ILEAK=0 ;; *) ILEAK=1 ;; esac
ILEAK_BV=500

case "$NRUNS"      in *[!0-9]*|'') echo "nRUNS must be a number, got '$NRUNS'";  exit 2;; esac
case "$LABEL"      in *[!A-Za-z0-9_-]*|'') echo "bad label '$LABEL'";            exit 2;; esac
case "$SKIP_PROBE" in 0|1) ;; *) echo "skipPROBE must be 0 or 1";                exit 2;; esac
case "$TRIES" in ""|*[!0-9]*) echo "bringupTRIES must be a number";              exit 2;; esac
[ "$TRIES" -ge 1 ] && [ "$TRIES" -le 40 ] || { echo "bringupTRIES must be 1..40"; exit 2; }
case "$HVSWITCH"   in none|vitrek) ;; *) echo "hvSwitch must be none or vitrek"; exit 2;; esac
case "$PAR_WAIT"  in ''|*[!0-9]*) echo "parallel_wait_s must be a whole number of seconds"; exit 2;; esac
case "$TRIM_V"    in ''|*[!0-9]*) echo "trim_volts must be a whole number of volts"; exit 2;; esac
case "$TRIM_REUP" in failed|refused|always) ;; *) echo "trim_rebringup must be failed, refused or always, got '$TRIM_REUP'"; exit 2;; esac
case "$PED_TRG_KEEP" in ''|*[!0-9]*) echo "ped_trg_keep must be a whole number (0 = every trigger link), got '$PED_TRG_KEEP'"; exit 2;; esac
python3 -c "import sys; v = float(sys.argv[1]); sys.exit(0 if 0 < v <= float(sys.argv[2]) else 1)" "$PAR_SUM_UA" "$LIMIT_UA" 2>/dev/null ||
    { echo "parallel_sum_uA must be a number above 0 and at most the compliance ($LIMIT_UA uA), got '$PAR_SUM_UA'"; exit 2; }
if [ "$PARALLEL" = 1 ] && [ "$HVSWITCH" != "vitrek" ]; then
    echo "parallel bias needs the Vitrek (hvSwitch=vitrek): with one cable only one module can be biased"
    exit 2
fi

# Validate the bias list before anything is powered.
BVLIST=""
for bv in ${BIAS//,/ }; do
    case "$bv" in ""|*[!0-9]*) echo "biasVOLTS holds '$bv'; every entry is a whole number of volts"; exit 2;; esac
    [ "$bv" -le "$HVMAX" ] || { echo "biasVOLTS holds ${bv} V, above the instrument limit ${HVMAX} V"; exit 2; }
    BVLIST="$BVLIST $bv"
done
[ -n "$BVLIST" ] || { echo "biasVOLTS is empty -- nothing to scan"; exit 2; }
# One VOLTS:NAME step per entry, so a voltage may repeat: BV300, then BV300_2.
BVSTEPS=""
for bv in $BVLIST; do
    n=$(printf '%s\n' $BVSTEPS | grep -c "^$bv:")
    if [ "$n" -eq 0 ]; then BVSTEPS="$BVSTEPS $bv:BV$bv"; else BVSTEPS="$BVSTEPS $bv:BV${bv}_$((n + 1))"; fi
done

# the trim step leads the scan; it never goes above the list's own top
BVTOP=0
for bv in $BVLIST; do [ "$bv" -gt "$BVTOP" ] && BVTOP="$bv"; done
[ "$TRIM_V" -le "$BVTOP" ] || TRIM_V="$BVTOP"
SCANSTEPS="$BVSTEPS"
[ "$TRIM" = 1 ] && SCANSTEPS="$TRIM_V:TRIM$BVSTEPS"

# The leakage check must never probe HIGHER than the scan itself will reach.
BVMAX=0
for bv in $BVLIST; do [ "$bv" -gt "$BVMAX" ] && BVMAX="$bv"; done
KEPT=""
for lv in $LEAKV; do
    case "$lv" in ''|*[!0-9]*) continue;; esac
    [ "$lv" -le "$BVMAX" ] && KEPT="$KEPT $lv"
done
# Always screen the HIGHEST bias point: the bias loop has no leakage abort of its own.
case " $KEPT " in
    *" $BVMAX "*) ;;
    *) KEPT="$KEPT $BVMAX" ;;
esac
# 0 V always survives: it is the baseline every other reading is judged against.
LEAKV="${KEPT# }"
[ -n "$LEAKV" ] || LEAKV="0"

say() { printf '\n########## %s   [%s]\n' "$*" "$(date '+%H:%M:%S %Z')"; }

DRY="${MMTS_DRYRUN:-0}"
client() { "$ON_CLIENT" "$1"; }

# hv.sh is the single call site for hv.py; Stop and Destroy use it too.
# Every HV command first stops this lane's bias watcher (peek shares the serial port, and a
# new set point ends the point being watched).
hv() { watch_end; "$HERE/hv.sh" "$@"; }

# A bias point whose reading sits at the compliance (99%, the DB upload's own rule) did not
# get its voltage: the Keithley held the current and the voltage dropped. No reading, no drop.
at_compliance() {
    [ -n "${1:-}" ] && python3 -c "import sys; sys.exit(0 if abs(float(sys.argv[1])) >= 0.99 * float(sys.argv[2]) else 1)" \
        "$1" "$LIMIT_UA" 2>/dev/null
}
# bias_fail WHY: the slot stops because its bias dropped or went away. No immediate retry (the
# same round would drop again); the end-of-lane retry takes it, every module's leakage checked alone.
SLOT_BIASDROP=0
bias_fail() { SLOT_FAIL="$1"; SLOT_BIASDROP=1; }
# set_cmpl OUT: 1 if hv.py's set line says the Keithley is at its compliance (its TRIPped? or
# a reading flagged in compliance), else 0. 2026-12-10: the six readings' mean, 2474.8 uA, was
# under the 99% line while five of them sat at the 2500 uA compliance.
set_cmpl() {
    case "$1" in *'"in_compliance": true'*) echo 1 ;; *) echo 0 ;; esac
}
# Dry runs: MMTS_DRYRUN_COMPLIANCE_FLAG="BV300@1" makes the reading at that step 99% of the
# compliance less a hair (the 12-10 case) with the Keithley's compliance flag set.
dry_cmpl_flag() {
    [ "$DRY" = 1 ] || return 1
    case ",${MMTS_DRYRUN_COMPLIANCE_FLAG:-}," in *",$1@$SLOT_TRY,"*|*",$1@*,"*)
        echo "[dry-run] injected: the Keithley flags its compliance at $1 (try $SLOT_TRY), the reading 2474.8 of 2500 uA" >&2; return 0;; esac
    return 1
}
dry_cmpl_current() { python3 -c "print(-0.98992 * float('$LIMIT_UA') * 1e-6)"; }
# drop_why LEAK_UA CMPL: the reason the bias dropped, or nothing (the point is good)
drop_why() {
    if at_compliance "$1"; then echo "the Keithley reads $1 uA, at its ${LIMIT_UA} uA compliance"
    elif [ "$2" = 1 ]; then echo "the Keithley reads ${1:-?} uA and says it is AT its ${LIMIT_UA} uA compliance"
    fi
}

# --- the bias watch ------------------------------------------------------------------------
# While a point is biased (trim, pedestals, leakage estimate), the lane holding the Keithley
# runs `hv.py peek` every WATCH_EVERY s into a file (peek changes nothing: no ramp, no *RST).
# After its pedestals each lane asks bias_watch.py whether a reading in its time window sat at
# the compliance: then the point is NOT counted (the end-of-lane retry takes it). 12-10: 0083's
# current grew under bias, 2475 uA at 05:21, at the compliance at 05:28.
WATCH="${biasWATCH:-$(cfg MMTS_bench.hv.bias_watch)}"
case "$WATCH" in 0|false|False|FALSE|no) WATCH=0 ;; *) WATCH=1 ;; esac
WATCH_EVERY="$(cfg MMTS_bench.hv.bias_watch_every_s)"; WATCH_EVERY="${WATCH_EVERY:-10}"
PAR_ROOT="${MMTS_HV_PARALLEL_DIR:-$ROOT/logs/hv_parallel}"
# The IV budget (iv_budget.py): before a parallel round without leakage checks is biased, the
# modules' currents are predicted from their IVs; while the sum is over 90% of the compliance
# the highest goes out and runs ALONE at the end of its lane. ivBUDGET (env) wins, default on.
IVBUDGET="${ivBUDGET:-$(cfg MMTS_bench.hv.iv_budget)}"
case "$IVBUDGET" in 0|false|False|FALSE|no) IVBUDGET=0 ;; *) IVBUDGET=1 ;; esac
WATCH_PID=""; WATCH_FILE=""
watch_begin() {     # watch_begin FILE
    watch_end
    [ "$WATCH" = 1 ] || return 0
    WATCH_FILE="$1"
    [ "$DRY" = 1 ] && return 0
    mkdir -p "$(dirname "$1")"; rm -f "$1" "$1.stop" "$1.done"
    (
        trap '' INT
        while [ ! -e "$1.stop" ]; do
            out=$("$HERE/hv.sh" peek 2>/dev/null | grep '^HV peek ' | tail -1)
            st=$(printf '%s' "$out" | awk '{print $3}')
            [ -n "$out" ] && printf '%s' "${out#HV peek $st }" \
                | python3 -c 'import json, sys; d = json.loads(sys.stdin.read()); d["status"] = sys.argv[1]; print(json.dumps(d))' "$st" >> "$1" 2>/dev/null
            for _i in $(seq 1 "${WATCH_EVERY%.*}"); do [ -e "$1.stop" ] && break; sleep 1; done
        done
        touch "$1.done"
    ) </dev/null >/dev/null 2>&1 &
    WATCH_PID=$!
}
watch_end() {       # stop the watcher (also from a subshell: the stop file, then its done file)
    [ -n "$WATCH_FILE" ] || return 0
    if [ "$DRY" != 1 ] && [ -n "$WATCH_PID" ]; then
        touch "$WATCH_FILE.stop"
        for _i in $(seq 1 40); do [ -e "$WATCH_FILE.done" ] && break; sleep 0.5; done
    fi
    WATCH_PID=""; WATCH_FILE=""
}
# watch_check FILE START END WHAT TAG: 0 = the bias held (or unknown), 1 = at the compliance.
watch_check() {
    local f="$1" t0="$2" t1="$3" what="$4" tag="$5" line rc
    [ "$WATCH" = 1 ] || return 0
    if [ "$DRY" = 1 ]; then
        case ",${MMTS_DRYRUN_WATCH_TRIP:-}," in *",$tag@$SLOT_TRY,"*|*",$tag@*,"*)
            echo "bias watch $what: the Keithley at its compliance ([dry-run] injected) -- the bias was NOT held"; return 1;; esac
        return 0
    fi
    [ -n "$f" ] || return 0
    line=$(python3 "$HERE/bias_watch.py" check "$f" "$t0" "$t1" --every "$WATCH_EVERY" \
           --wait "$(( ${WATCH_EVERY%.*} * 3 + 15 ))" --what "$what" 2>&1); rc=$?
    printf '%s\n' "$line"
    [ $rc -eq 1 ] && return 1
    return 0
}
WATCH_WHY=""
watch_note() { WATCH_WHY="$(printf '%s' "$1" | sed -n 's/^bias watch [^:]*: \(.*\) -- the bias was NOT held.*/\1/p')"; }
# Dry runs: MMTS_DRYRUN_COMPLIANCE="BV300@1,TRIM@*" makes the HV reading at that step sit at
# the compliance, on that try of the lane that sets the voltage.
dry_compliance() {
    [ "$DRY" = 1 ] || return 1
    case ",${MMTS_DRYRUN_COMPLIANCE:-}," in *",$1@$SLOT_TRY,"*|*",$1@*,"*)
        echo "[dry-run] injected: the HV reads at the compliance at $1 (try $SLOT_TRY)" >&2; return 0;; esac
    return 1
}
dry_compliance_current() { python3 -c "print(-float('$LIMIT_UA') * 1e-6)"; }

# Never leave voltage on a cable: the trap ramps to 0 and turns output off (Stop pkills us).
# Only while HV_TOUCHED (this run holds the Keithley): another lane may be biasing.
HV_TOUCHED=0
hv_take() {    # hv_take WHAT: wait for the Keithley, announce who holds it
    hv_lock_acquire "$1" "$LOCK_TIMEOUT" say || return 1
    HV_TOUCHED=1
}
hv_give() {    # ramp down, open the relays, release the Keithley
    [ "$HV_TOUCHED" = "1" ] || return 0
    say "HV off (ramp to 0, output off)"
    hv off --limit-ua "$LIMIT_UA" || echo "WARNING: hv.py off failed -- check the Keithley by hand"
    if [ "$HVSWITCH" = "vitrek" ]; then
        python3 "$SWITCH" vitrek --clear || echo "WARNING: the Vitrek did not confirm all relays open"
    fi
    hv_lock_release
    # Once is enough: on a signal both the INT/TERM trap and the EXIT trap fire.
    HV_TOUCHED=0
}
. "$HERE/hv_parallel.sh"
hv_safe_off() {
    local led="$PAR_RID"
    parallel_on_exit; hv_give
    # the round this lane led is off and open: its members may bring up again
    [ -n "$led" ] && par released "$led" 2>/dev/null
    return 0
}
trap 'hv_safe_off; exit 130' INT TERM
trap 'hv_safe_off' EXIT

# Resolve every slot BEFORE touching hardware.
FILLED=""
for S in $SLOTS; do
    case "$S" in A|B|C) ;; *) echo "MMTS_bench.slots holds '$S'; the mux board has A, B and C"; exit 2;; esac
    eval "raw=\${moduleID$S:-}"
    [ -n "$raw" ] || continue
    eval "override=\${powerBoard$S:-auto}"
    if ! out=$(python3 "$PARAMS" "$raw" --power "$override" --shell 2>&1); then
        echo "slot $S: $out"
        exit 2
    fi
    eval "$(echo "$out" | sed "s/^/${S}_/")"
    # The geometry's own ceiling, and the instrument's, whichever is lower.
    eval "bmax=\${${S}_MAXV}"
    [ "$bmax" -le "$HVMAX" ] || bmax="$HVMAX"
    for bv in $BVLIST; do
        [ "$bv" -le "$bmax" ] || {
            eval "d=\${${S}_DESC}"
            echo "slot $S ($d) takes at most ${bmax} V, and biasVOLTS asks for ${bv} V"
            exit 2; }
    done
    FILLED="$FILLED $S"
done

# IV grade check (iv_grade_gate.py): a module whose LATEST IV in module_iv_test hits the 1 mA
# limit at 500 V or below (any batch or iteration, INVALID rows skipped; 2026-12-10, after 0083
# went bad in a closed-loop run while still graded A), or whose IV grade in module_qc_summary is
# F (entered by hand, or computed and not superseded by a newer IV), is treated like an empty slot: no bring-up, no HV, it never joins a parallel round, so it can
# neither pull a shared Keithley into compliance nor make the other lanes wait for it.
# ivGATE (form/env) wins, then MMTS_bench.hv.iv_grade_gate, default on. A database that does
# not answer pulls nothing: the module runs as before and the log says so.
IVGATE="${ivGATE:-$(cfg MMTS_bench.hv.iv_grade_gate)}"
case "$IVGATE" in 0|false|False|FALSE|no) IVGATE=0 ;; *) IVGATE=1 ;; esac
PULLED_REPORT=""
if [ "$IVGATE" = 1 ] && [ -n "$FILLED" ]; then
    gate_serials=""
    for S in $FILLED; do eval "gate_serials=\"\$gate_serials \${${S}_SERIAL}\""; done
    GATE_PY="${MMTS_VENV:-/data/hep/mmts/venv}/bin/python3"; [ -x "$GATE_PY" ] || GATE_PY=python3
    gate_out=$(timeout 60 "$GATE_PY" "$HERE/iv_grade_gate.py" --conf "$CONF" $gate_serials 2>&1)
    gate_keep=""
    for S in $FILLED; do
        eval "gate_ser=\${${S}_SERIAL}"
        gate_line=$(printf '%s\n' "$gate_out" | awk -F'\t' -v s="$gate_ser" 'toupper($1) == toupper(s)' | head -1)
        gate_verdict=$(printf '%s' "$gate_line" | cut -f2)
        gate_why=$(printf '%s' "$gate_line" | cut -f3)
        case "$gate_verdict" in
            PULL)
                say "$S: $gate_ser PULLED from pedestal testing: $gate_why -- no bring-up, no HV, no parallel round"
                PULLED_REPORT="$PULLED_REPORT
  $S $gate_ser: PULLED before the run, $gate_why" ;;
            OK)
                gate_keep="$gate_keep $S"
                echo "IV grade check: slot $S $gate_ser: $gate_why" ;;
            *)
                gate_keep="$gate_keep $S"
                echo "IV grade check: slot $S $gate_ser: ${gate_why:-the check gave no answer ($(printf '%s' "$gate_out" | tail -1))} -- runs as usual" ;;
        esac
    done
    FILLED="$gate_keep"
    if [ -z "$FILLED" ]; then
        say "every module of this lane was pulled by the IV grade check -- nothing to run"
        echo "SLOT REPORT:$PULLED_REPORT"
        exit 0
    fi
fi
[ -n "$FILLED" ] || { echo "no slot has a module serial -- nothing to run"; exit 2; }

say "bias points:$BVLIST V ($(echo $BVSTEPS | sed "s/[0-9]*://g"))   compliance ${LIMIT_UA} uA   $([ "$LEAKCHK" = 1 ] && echo "leak check ${LEAKV} V, abort above ${MAXLEAK} uA" || echo "NO LEAKAGE CHECK (only the compliance protects the modules)")$([ "$TRIM" = 1 ] && echo "   trimming at ${TRIM_V} V first" || echo "   no trimming")"
say "pedestals list $([ "$PED_TRG_KEEP" -gt 0 ] && echo "the ${PED_TRG_KEEP} widest-window trigger link(s) of each module's latest gate scan (ped_trg_keep)" || echo "every trigger link (ped_trg_keep=0)"); fresh bring-up after the trim: trim_rebringup=$TRIM_REUP"
say "HV routing: $HVSWITCH$([ "$HVSWITCH" = none ] && echo ' (one cable, moved by hand between slots)')$([ "$PARALLEL" = 1 ] && echo ", PARALLEL BIAS: one Keithley biases every lane's slot together (wait up to ${PAR_WAIT} s for the other lanes; $([ "$LEAKCHK" = 1 ] && echo "summed leakage at most ${PAR_SUM_UA} uA" || echo "no leakage check, every module joins"))")"
[ "$PARALLEL" = 1 ] && par join --slots "$FILLED"

# The instruments, once, with the Keithley's polarity in the banner. hv.py idn
# resets the Keithley, so it runs only while nobody else holds it.
if hv_lock_held_by_other; then
    say "HV instrument: in use by $(hv_lock_owner | cut -d' ' -f1,2), skipping the check"
elif hv_lock_try idn; then
    say "HV instrument"
    hv idn --limit-ua "$LIMIT_UA"; irc=$?
    if [ $irc -eq 0 ] && [ "$HVSWITCH" = "vitrek" ]; then
        python3 "$SWITCH" vitrek --idn; irc=$?
    fi
    hv_lock_release
    [ $irc -eq 0 ] || { echo "an HV instrument did not answer -- not starting any bring-up"; exit 3; }
else
    say "HV instrument: just taken by $(hv_lock_owner | cut -d' ' -f1,2), skipping the check"
fi

# The registry, once, before any bring-up.
REG=""
for S in $FILLED; do
    eval "REG=\"\$REG $S=\${${S}_SERIAL}\""
done
say "registering boards:$REG"
client "\"\$MM/register_boards.py\"$REG" \
    || { echo "register_boards.py failed -- not starting any bring-up"; exit 3; }

# Dead halves the database knows of: their chips' trigger links leave every config of this
# run before the first bring-up, so no pedestal waits on them (no failed start, no timeout, no
# diagnostic). The DAQ links all stay: every half is still read.
for S in $FILLED; do
    eval "dh=\${DBDEAD_$S:-}; fam=\${${S}_FAMILY}; ser=\${${S}_SERIAL}"
    [ -n "$dh" ] || continue
    if [ "${MMTS_DRYRUN:-0}" = 1 ]; then
        echo "DEADHALF $S trigger [dry-run] links of $dh dropped from the start: $dh dead (database, no check needed)"
        continue
    fi
    client "\"\$MM/trg_predrop.sh\" $S $fam $ser '$dh' database" \
        || echo "WARNING: $S: the trigger links of $dh could not be dropped from the start -- the bench checks them if they fail"
done

# nRUNS pedestals at one bias point, then the hexmaps.
step_note() {    # step_note BV TAG: " (BV300_2)", " (trim)" or nothing
    case "$2" in TRIM) echo " (trim)";; "BV$1") ;; *) echo " ($2)";; esac
}
void_note() { case "$1" in 8) echo ", the trims did not reach the chips";; 9) echo ", chips out of time: check EdgeSel_T1";; 10) echo ", no data: the links lost alignment";; esac; }

# trim_point S BV LEAK_UA (HV already at BV): reference pedestal, trim_run.sh, SLOT_*
# to the trimmed config. A failed trim runs untrimmed; returns 1 only if the reference failed.
trim_point() {
    local S="$1" BV="$2" LEAK_UA="$3" START prc out cfgp exp
    say "$S: pedestals 1..1 at BV${BV}, untrimmed reference"
    START=$(date +%s)
    pedestals_at "$S" "BV$BV" "$FAMILY" "$BOARD" "$EXT" 1; prc=$?
    [ $prc -eq 0 ] || return 1
    if [ "$DRY" = "1" ]; then
        echo "[dry-run] collect: $COLLECT $S ${RUNTAG}_BV${BV} ${LABEL}_BV${BV}"
    else
        "$COLLECT" "$S" "${RUNTAG}_BV${BV}" "${LABEL}_BV${BV}"
    fi

    trim_only "$S" "$BV"
    return 0
}

# trim_only S BV: the three trim scans; on success SLOT_* point at the trimmed config.
# A failed trim sets SLOT_RETRIM=1 (the caller may bring up at low bias and retry once).
SLOT_RETRIM=0
trim_only() {
    local S="$1" BV="$2" out cfgp exp ref
    say "$S: trimming at ${BV} V (pedestal_scan, vrefnoinv_scan, vrefinv_scan)"
    out=$(client "$(printf 'PED_BASECFG="$("$MM/slot_cfg.sh" %s %s)" "$MM/trim_run.sh" %s Mux%s_%s_trim' \
                   "$S" "$FAMILY" "$S" "$S" "$LABEL")" 2>&1)
    printf '%s\n' "$out"
    if [ "$DRY" = "1" ]; then
        out="TRIM-STARTS refused ${MMTS_DRYRUN_TRIMREFUSED:-0} of 95
TRIMMED /dry-run/Mux${S}_${LABEL}_trim/trimmed_config.yaml
EXPECT roc_s0.sc.ReferenceVoltage.0.Inv_vref=400"
        inject "$S:TRIM" && out="TRIM-FAILED dry-run injected"
    fi
    cfgp=$(printf '%s\n' "$out" | sed -n 's/^TRIMMED //p' | tail -1)
    exp=$(printf '%s\n' "$out" | sed -n 's/^EXPECT //p' | tail -1)
    case "$cfgp$exp" in *[!A-Za-z0-9_./=,-]*) cfgp="" ;; esac     # both reach a client command line
    if [ -n "$cfgp" ]; then
        SLOT_CFG="$cfgp"; SLOT_EXPECT="$exp"; SLOT_SFX="_trimmed"; SLOT_LBL="${LABEL}_trimmed"
        SLOT_RETRIM=0
        say "$S: trimmed -- the bias scan runs on $cfgp"
    else
        SLOT_RETRIM=1
        say "$S: TRIMMING FAILED ($(printf '%s\n' "$out" | sed -n 's/^TRIM-FAILED //p' | tail -1)) -- the bias scan runs untrimmed unless the retry below works"
    fi
    # The trim's many starts can leave a link unaligned: bring up again before the first
    # low-bias pedestal, after a failed trim always, after a good one per TRIM_REUP.
    ref=$(printf '%s\n' "$out" | sed -n 's/^TRIM-STARTS refused \([0-9]*\) of .*/\1/p' | tail -1)
    if [ -z "$cfgp" ] || [ "$TRIM_REUP" = always ] || { [ "$TRIM_REUP" = refused ] && [ "${ref:-1}" != 0 ]; }; then
        SLOT_FRESH=1
        [ -n "$cfgp" ] && say "$S: REBRINGUP after the trim: a fresh bring-up before the first pedestal at ${LOWBIAS_V} V or less (trim_rebringup=$TRIM_REUP, ${ref:-?} refused starts in the trim)"
    else
        SLOT_FRESH=0
        say "$S: NO REBRINGUP after the trim (trim_rebringup=$TRIM_REUP, ${ref:-?} refused starts in the trim): the trims are on the chips; a failed or void first pedestal at ${LOWBIAS_V} V or less brings up and retries"
    fi
    return 0
}

# slot_bringup S: a fresh bring-up and nothing else. It cycles the module LV:
# the caller holds the bias at LOWBIAS_V or less.
slot_bringup() {
    local S="$1"
    if [ "$DRY" = "1" ]; then echo "[dry-run] bring-up $S"; return 0; fi
    client "
    set -u
    slot=$S; fam=$FAMILY; board=$BOARD; ext='$EXT'
"'
    . "$MM/lib.sh"
    nroc=$(grep -c "^roc_s[0-9_]*:" "$(slot_cfg "$slot" "$fam")")
    power_stagger
    x=""; [ "$ext" = 1 ] && x="--external-power"
    echo "      bring-up running (60 to 90 s) ..."
    ssh "$KRIA" "EXPECT_ROCS=$nroc ${MMTS_FW:+MMTS_FW=$MMTS_FW} ~/up_verified.sh $slot $x ${board:+--board $board}" \
        | tail -1 | grep -q "^READY"
'
}

# retrim S TRIM_BV: after a failed trim, at LOWBIAS_V (set by the caller) bring up,
# then the caller ramps to TRIM_BV and calls trim_only again. Here: the bring-up half.
retrim_bringup() {
    local S="$1"
    say "$S: trim retry: fresh bring-up at ${LOWBIAS_V} V"
    slot_bringup "$S" || { say "$S: trim retry: the bring-up failed -- the bias scan runs untrimmed"; SLOT_RETRIM=0; return 1; }
    return 0
}

# ileak_point S BV (HV at BV, this slot's pedestals there just taken): the single-module stand's
# leakage current estimate (InteractionGUI.estimate_leakage_current) when the box is ticked, BV is
# 500 V and the module's own IV at the run temperature reads >= 2 uA at 500 V (ileak_decide.py:
# in parallel bias the Keithley reads the total of every shelf). ileak_run.sh on the client:
# ToA/ToT thresholds to max, pedestal, inputdac scan 0..254 (all points, or once more, or the
# estimate fails), pedestal. The bias stays where it is: in parallel bias the round waits for
# this lane's "done" at this point. Sets SLOT_ILEAK (ok / failed: .. / not needed: ..) and, when
# ok, ILEAK_DIRS "<before> <inputdac> <after>" for ileak_upload. Never fails the slot.
SLOT_ILEAK=""; ILEAK_DIRS=""
ileak_point() {
    local S="$1" BV="$2" line verdict why tag base out ok
    ILEAK_DIRS=""
    [ "$ILEAK" = 1 ] && [ "$BV" = "$ILEAK_BV" ] || return 0
    case "$SLOT_ILEAK" in ok*|"not needed"*) return 0 ;; esac
    line=$(python3 "$HERE/ileak_decide.py" --conf "$CONF" --temp "$TEMP" "$SERIAL" 2>&1 | tail -1)
    verdict=$(printf '%s' "$line" | cut -f1); why=$(printf '%s' "$line" | cut -f2-)
    if [ "$verdict" = SKIP ]; then
        say "$S: leakage estimate not needed: $why"; SLOT_ILEAK="not needed: $why"; return 0
    fi
    [ "$verdict" = RUN ] || why="the decision failed (${line:-no answer}), so it runs"
    say "$S: LEAKAGE ESTIMATE at ${BV} V ($why): ToA/ToT thresholds to max, pedestal, inputdac scan 0..254, pedestal"
    tag="BV${BV}_RH${RH:-NA}_T${TEMP:-NA}_$([ -n "$SLOT_SFX" ] && echo trimmed || echo untrimmed)"
    if [ "$DRY" = "1" ]; then
        if inject "$S:ILEAK"; then out="ILEAK-FAILED injected (dry run)"
        else out="ILEAK-OK /dry-run/$S/before /dry-run/$S/inputdac /dry-run/$S/after"; fi
        echo "[dry-run] ileak_run.sh $S Mux${S}_${LABEL}_ileak tag $tag"
        # tests: MMTS_DRYRUN_ILEAK_S makes the estimate take that long (the round must wait for it)
        [ -n "${MMTS_DRYRUN_ILEAK_S:-}" ] && sleep "$MMTS_DRYRUN_ILEAK_S"
    else
        base="${SLOT_CFG:-\$(\"\$MM/slot_cfg.sh\" $S $FAMILY)}"
        out=$(client "PED_TRG_KEEP=$PED_TRG_KEEP ILEAK_BASECFG=\"$base\" ILEAK_TAG=$tag ILEAK_EXPECT='$SLOT_EXPECT' \"\$MM/ileak_run.sh\" $S Mux${S}_${LABEL}_ileak" 2>&1)
        printf '%s\n' "$out"
    fi
    ok=$(printf '%s\n' "$out" | sed -n 's/^ILEAK-OK //p' | tail -1)
    case "$ok" in *[!A-Za-z0-9_./\ -]*) ok="" ;; esac           # three paths, to a command line
    if [ -n "$ok" ] && [ "$(echo $ok | wc -w)" = 3 ]; then
        ILEAK_DIRS="$ok"; SLOT_ILEAK="ok"
        say "$S: leakage estimate done"
    else
        why=$(printf '%s\n' "$out" | sed -n 's/^ILEAK-FAILED //p' | tail -1)
        SLOT_ILEAK="failed: ${why:-no answer from ileak_run.sh}"
        say "$S: LEAKAGE ESTIMATE FAILED: ${why:-no answer from ileak_run.sh} -- nothing uploaded"
    fi
    return 0
}
# ileak_upload S BV [LEAK_UA]: the estimate's plots, CSV and module_ileak_estimate row
# (ileak_upload.sh; the database part obeys MMTS_bench.db.upload). LEAK_UA only when the module
# was alone on the Keithley. Never fails the run.
ileak_upload() {
    local S="$1" BV="$2" leak="${3:-}" b i a
    [ -n "$ILEAK_DIRS" ] || return 0
    read -r b i a <<EOF2
$ILEAK_DIRS
EOF2
    "$T4/ileak_upload.sh" --serial "$SERIAL" --slot "$S" --lane "${MMTS_LANE:-}" --runtag "${runTAG:-}" \
        --bv "$BV" --label "$LABEL" $([ -n "$SLOT_SFX" ] && echo --trimmed) ${leak:+--leak-ua="$leak"} \
        --temp "$TEMP" --rh "$RH" --before "$b" --idac "$i" --after "$a" 2>&1 \
        | grep -E "^leakage estimate|^\[dry-run\] leakage" || true
    ILEAK_DIRS=""
}

# ileak_watch FILE T0 BV: an estimate taken while the Keithley sat at its compliance is not used.
ileak_watch() {
    [ -n "$ILEAK_DIRS" ] || return 0
    if ! watch_check "$1" "$2" "$(date +%s)" "leakage estimate at ${3} V" ILEAK; then
        SLOT_ILEAK="failed: the bias was not held during the estimate"; ILEAK_DIRS=""
        say "$S: LEAKAGE ESTIMATE NOT USED: the bias was not held while it ran -- nothing uploaded"
    fi
    return 0
}
# ped_run.sh, not run_slot.sh: the slot is already up; a second bring-up re-rolls it.
# Trim state rides in SLOT_CFG (empty = slot file), SLOT_EXPECT and SLOT_LBL.
# A bring-up cycles the module LV, so only at a bias of LOWBIAS_V or less.
LOWBIAS_V=10
SLOT_CFG=""; SLOT_EXPECT=""; SLOT_SFX=""; SLOT_LBL="$LABEL"; SLOT_FRESH=0
pedestals_at() {
    local S="$1" TAG="$2" FAMILY="$3" BOARD="$4" EXT="$5" N="${6:-$NRUNS}"     # TAG: BV300, BV300_2
    local bv="${TAG#BV}" low=0 first=0
    if [ "$DRY" = "1" ] && inject "$S:$TAG$SLOT_SFX"; then
        echo "[dry-run] injected failure: pedestals $S $TAG$SLOT_SFX (try $SLOT_TRY)"; return 1
    fi
    bv="${bv%%_*}"
    case "$bv" in ''|*[!0-9]*) ;; *) [ "$bv" -le "$LOWBIAS_V" ] && low=1 ;; esac
    if [ "$SLOT_FRESH" = 1 ]; then
        if [ "$low" = 1 ]; then
            first=1; SLOT_FRESH=0
            echo "---- fresh bring-up before these pedestals (after the trim, bias ${bv} V)"
        else
            echo "---- no fresh bring-up at ${bv} V: it cycles the module LV under bias"
        fi
    fi
    client "
    set -u
    export PED_BRINGUP_FIRST=$first PED_RETRY_BRINGUP=$low PED_TRG_KEEP=$PED_TRG_KEEP
    slot=$S; fam=$FAMILY; board=$BOARD; ext='$EXT'; n=$N
    dut=Mux${S}_${SLOT_LBL}_${TAG}; lab=${SLOT_LBL}_${TAG}
    trimcfg='$SLOT_CFG'; expect='$SLOT_EXPECT'
    since='${START:-0}'; leak='${LEAK_UA:-}'; rtag='${runTAG:-}'
"'
    serial=$("$MM/module_of.py" "$slot" 2>/dev/null)
    [ -n "$serial" ] || { echo "slot $slot is not in the registry"; exit 3; }
    tmp=$(mktemp)
    PED_BASECFG="${trimcfg:-$("$MM/slot_cfg.sh" "$slot" "$fam" "$serial")}" PED_DUT="$dut" \
    PED_BOARD="$board" PED_EXTPOWER="$ext" PED_EXPECT="$expect" \
        "$MM/ped_run.sh" "$slot" "$n" "$lab" 10000 | tee "$tmp"
    rc=${PIPESTATUS[0]}
    void=$(grep -c "VOID:" "$tmp"); rm -f "$tmp"
    # the readback disagrees with the trimmed config: the trims are not on the chips
    [ "$void" -eq 0 ] || { echo "TRIMS NOT ON THE CHIPS: the ROC readback disagrees with the trimmed config"; exit 8; }
    [ "$rc" -eq 0 ] || exit "$rc"
    runs="$RESULTS_DIR/$serial/$dut/pedestal_run"
    echo "--- finder header positions (23 everywhere = right edge)"
    "$MM/finder_positions.sh" "$runs"/run_* 2>/dev/null | tail -3
    for d in "$runs"/run_*; do
        [ -f "$d/pedestal_run0.root" ] || continue
        echo "=== $(basename "$d")"
        # The bench venv: a bare python3 here is the GUI .venv, without uproot3.
        # MMTS_ARCHIVE: also copy the maps to <serial>/hexmaps/ for the gallery
        MMTS_ARCHIVE=1 MMTS_ARCHIVE_SINCE="$since" MMTS_LEAK_UA="$leak" MMTS_RUNTAG="$rtag" \
        "${MMTS_VENV:-$MMTS_ROOT/venv}/bin/python3" "$MM/hexmap_robust.py" "$d" 2>&1 \
            | grep -E "adc_stdd|above|Error|hexmap_archive" || true
    done   # a grep with no match must not turn a good pedestal into "failed"
'
}

# The slots, one at a time.
#
# DEFERRED RETRY (default since 2026-12-08, immRETRY=0): a slot that fails is NOT retried right
# away; the lane waits for the failed round's HV to be off, goes on with its next slot in step
# with the other shelves, and the slot gets its one retry at the END-OF-LANE RETRY below, where
# every shelf's retries share the parallel round(s). An immediate retry put the lane a round
# behind; it then waited for the Keithley and biased alone (12-08: a 29 min tail of lone rounds).
#
# IMMEDIATE RETRY (immRETRY=1, or always when endRETRY=0): a slot that fails -- the bring-up/gate,
# the reference pedestal, or the pedestals at any bias point -- is retried ONCE, right after its
# own scan and before the lane moves on to its next slot. Nobody else's bias moves for it: in parallel bias the retry waits until the
# round it was in has done every bias point, ramped down and opened every relay (until then
# this module's relay stays closed and it stays biased, so no bring-up). The retry is a fresh
# bring-up and gate at 0 V, then a new round (or, serial, its own HV) for the points it still
# lacks; points it already has are not taken again. A leakage abort is not retried.
#
# BIAS DROP: a bias point whose reading sits at the compliance (the voltage dropped), a voltage
# the Keithley could not reach, or a round that ended under the module: no pedestals there, the
# scan stops, and there is NO immediate retry (the same round would drop again).
#
# END-OF-LANE RETRY (endRETRY / MMTS_bench.hv.end_of_lane_retry, default on): when every slot
# of the lane has had its turn, each slot still missing points after a failure -- gate, void,
# reference pedestal or bias drop -- gets ONE more try, after a reset of this lane (daq-client
# restarted; every bring-up reloads the firmware and restarts the i2c and daq servers). The
# lane's retries go one after the other; other shelves' retries share the parallel rounds, one
# slot per shelf. A retry after a bias drop asks its round to check every module's leakage
# alone first, so a module that breaks down is left out. The end of the log lists every slot.
RAN=0
POINTS=0
PREV=""
REPORT="$PULLED_REPORT"      # modules the IV grade check pulled lead the slot report
SLOT_TRY=1
SLOT_DONE=""; SLOT_FAIL=""; SLOT_NOTE=""
PAR_LAST_RID=""; PAR_LAST_LEADER=""

# MMTS_DRYRUN_FAIL (dry runs only, for the tests): "A:BV300@1,B:GATE@*" fails slot A's
# untrimmed 300 V pedestals on the first try and slot B's gate on every try.
inject() { case ",${MMTS_DRYRUN_FAIL:-}," in *",$1@$SLOT_TRY,"*|*",$1@*,"*) return 0;; esac; return 1; }
has_step() { case " $SLOT_DONE " in *" $1 "*) return 0;; esac; return 1; }
skip_step() { [ "$SLOT_TRY" -gt 1 ] && has_step "$1"; }       # a retry skips what it has
step_ok() { has_step "$1" || SLOT_DONE="$SLOT_DONE $1"; }
npoints() { local t n=0; for t in $SLOT_DONE; do [ "$t" = TRIM ] || n=$((n + 1)); done; echo $n; }
missing_steps() {
    local st t out=""
    for st in $SCANSTEPS; do
        t=${st##*:}
        has_step "$t" && continue
        if [ "$t" = TRIM ]; then out="$out reference+trim"; else out="$out $t"; fi
    done
    echo "${out# }"
}

# slot_attempt S: one try at slot S, from the bring-up to the end of its bias scan, HV off.
# Sets SLOT_FAIL (a failure worth a retry) or SLOT_NOTE (why it stopped otherwise).
slot_attempt() {
    local S="$1" rc why srcw lrc STEP BV TAG out LEAK LEAK_UA prc SLOT_POINTS=0 WF="" W0 CMPL dwhy
    SLOT_FAIL=""; SLOT_NOTE=""; SLOT_BIASDROP=0; PAR_LAST_RID=""; PAR_LAST_LEADER=""

    # Cable: route before the bring-up so the operator moves it once (output off).
    # A retry finds the cable where it was.
    if [ "$HVSWITCH" = "none" ]; then
        hv_take "$S" || { say "$S: the Keithley never came free -- skipping this slot"
                          SLOT_NOTE="the Keithley never came free"; return 1; }
        if [ "$PREV" != "$S" ]; then
            say "$S: HV routing to slot $S"
            python3 "$SWITCH" none --to "$S" ${PREV:+--from "$PREV"} --timeout "$PAUSE_TIMEOUT"
            srcw=$?
            PREV="$S"
            if [ $srcw -ne 0 ]; then
                say "$S: HV could not be routed (hv_switch exited $srcw) -- skipping this slot"
                SLOT_NOTE="HV could not be routed"; hv_give; return 1
            fi
        fi
    fi

    if [ "$SLOT_TRY" = 1 ]; then
        say "$S: params $FAMILY $BOARD $NROCS ${POWERFLAG:---external-power}  ($SERIAL: $DESC)"
        SLOT_CFG=""; SLOT_EXPECT=""; SLOT_SFX=""; SLOT_LBL="$LABEL"; SLOT_FRESH=0; SLOT_ILEAK=""
    else
        # the trimmed config, label and readback stay: the points still to take use them
        SLOT_FRESH=0
    fi

    # bring-up + gate, no pedestal, no HV on this module. $MM stays literal: the client exports it.
    say "$S: bring-up and gate$([ "$SLOT_TRY" = 2 ] && echo " (RETRY)")$([ "$SLOT_TRY" -gt 2 ] && echo " (END-OF-LANE RETRY)")"
    START=$(date +%s)
    cmd=$(printf '%s SKIP_PROBE=%s BRINGUP_TRIES=%s "$MM/run_slot.sh" %s %s %s %s %s 0' \
          "$POWERFLAG" "$SKIP_PROBE" "$TRIES" "$S" "$FAMILY" "$BOARD" "$NROCS" "${LABEL}_gate")
    if [ "$DRY" = "1" ] && inject "$S:GATE"; then
        echo "[dry-run] injected failure: gate $S (try $SLOT_TRY)"; rc=1
    else
        client "$cmd"; rc=$?
    fi
    case $rc in
        0) why="gate passed" ;;
        1) why="bring-up failed" ;;
        2) why="probe gave no summary" ;;
        3) why="registry or link map refused" ;;
        4) why="delay scan gate failed -- no HV applied" ;;
        5) why="first pedestal stalled -- no HV applied" ;;
        *) why="run_slot.sh exited $rc" ;;
    esac
    say "$S: EXIT $rc ($why)"
    if [ $rc -ne 0 ]; then
        hv_give
        # a bring-up or link failure may go the next time; a refused config will not
        case $rc in 1|4|5) SLOT_FAIL="gate: $why" ;; *) SLOT_NOTE="gate: $why" ;; esac
        return 1
    fi

    # A trigger link that stayed unaligned under bias (no bring-up there, so no dead-half
    # check): the retry checks its chip now, at 0 V, the module freshly up (trg_diag.sh)
    if [ "$SLOT_TRY" -gt 1 ]; then
        client "PED_BOARD=$BOARD PED_EXTPOWER=$EXT TRG_DIAG_BRINGUP_OK=1 TRG_DIAG_DUT=Mux${S}_${LABEL}_trgdiag \"\$MM/trg_diag.sh\" --pending $S $FAMILY"
    fi

    # A retry of a trimmed slot: the gate's bring-up initialized the BASE config, and a config
    # reaches the ROCs only on a new i2c-server's first initialize (ped_run.sh). A bring-up under
    # bias is not allowed, so do it here at 0 V: the first pedestal then applies the trims.
    if [ "$SLOT_TRY" -gt 1 ] && [ -n "$SLOT_CFG" ]; then
        say "$S: fresh bring-up at 0 V for the trimmed config (the gate initialized the base config; only a new i2c-server's first initialize applies the trims)"
        if [ "$DRY" = "1" ] && inject "$S:REUP"; then
            echo "[dry-run] injected failure: bring-up for the trimmed config $S (try $SLOT_TRY)"; rc=1
        else
            slot_bringup "$S"; rc=$?
        fi
        if [ $rc -ne 0 ]; then
            say "$S: the bring-up for the trimmed config failed"
            SLOT_FAIL="gate: the bring-up for the trimmed config failed"; hv_give; return 1
        fi
    fi

    # Parallel bias: the lanes bias their slots together, one Keithley.
    if [ "$PARALLEL" = 1 ]; then
        parallel_slot "$S"
        return $?
    fi

    # Vitrek: the relay, after the gate, with the Keithley held.
    if [ "$HVSWITCH" = "vitrek" ]; then
        hv_take "$S" || { say "$S: the Keithley never came free -- no HV for this slot"
                          SLOT_NOTE="the Keithley never came free"; return 1; }
        say "$S: HV routing to slot $S (Vitrek)"
        python3 "$SWITCH" vitrek --to "$S"
        srcw=$?
        if [ $srcw -ne 0 ]; then
            say "$S: HV could not be routed (hv_switch exited $srcw) -- no HV for this slot"
            SLOT_NOTE="HV could not be routed"; hv_give; return 1
        fi
    fi

    # HV, and only now.
    say "$S: HV on, compliance ${LIMIT_UA} uA"
    hv on --limit-ua "$LIMIT_UA" || { say "$S: HV would not turn on -- skipping this slot"
                                      SLOT_NOTE="HV would not turn on"; hv_give; return 1; }

    if [ "$LEAKCHK" = 0 ] && [ "${SLOT_CHECK:-0}" = 0 ]; then
        say "$S: leakage check SKIPPED (leakCHECK=0) -- only the ${LIMIT_UA} uA compliance protects this module"
        lrc=0
    else
        [ "$LEAKCHK" = 0 ] && echo "---- leakage check on for this retry: the bias dropped before"
        say "$S: leakage check at ${LEAKV} V"
        hv leakcheck $LEAKV --limit-ua "$LIMIT_UA" --abort-ua "$MAXLEAK" --settle "$SETTLE"
        lrc=$?
    fi
    if [ $lrc -eq 3 ]; then
        say "$S: LEAKAGE ABORT -- more than ${MAXLEAK} uA below 500 V, no pedestals"
        SLOT_NOTE="leakage abort (over ${MAXLEAK} uA)"; hv_give; return 1
    elif [ $lrc -ne 0 ]; then
        say "$S: leakage check failed (exit $lrc) -- no pedestals"
        SLOT_NOTE="leakage check failed"; hv_give; return 1
    fi

    for STEP in $SCANSTEPS; do
        BV=${STEP%%:*}; TAG=${STEP##*:}
        skip_step "$TAG" && continue
        say "$S: BV ${BV} V$(step_note "$BV" "$TAG") -- ramp and read leakage"
        # captured for the archive, then printed for the progress parser
        out=$(hv set "$BV" --limit-ua "$LIMIT_UA" --settle "$SETTLE" 2>&1); src=$?
        printf '%s\n' "$out"
        [ $src -eq 0 ] || { say "$S: could not reach ${BV} V -- stopping this slot's scan"
                            bias_fail "could not reach ${BV} V"; break; }
        LEAK=$(printf '%s\n' "$out" | sed -n 's/^HV set ok .*"current_A": *\([-0-9.eE+]*\).*/\1/p' | tail -1)
        CMPL=$(set_cmpl "$out")
        dry_compliance "$TAG" && LEAK=$(dry_compliance_current)
        dry_cmpl_flag "$TAG" && { LEAK=$(dry_cmpl_current); CMPL=1; }
        LEAK_UA=$([ -n "$LEAK" ] && python3 -c "print('%.6g' % (float('$LEAK') * 1e6))" 2>/dev/null)
        dwhy=$(drop_why "$LEAK_UA" "$CMPL")
        if [ -n "$dwhy" ]; then
            say "$S: BIAS DROPPED at ${BV} V: $dwhy, so the module gets less than ${BV} V -- no pedestals here, stopping this slot's scan"
            bias_fail "the bias dropped at ${BV} V (the Keithley at its ${LIMIT_UA} uA compliance)"; break
        fi
        WF="$PAR_ROOT/solo/${HV_ME}_${runTAG:-run}_${S}_${TAG}.jsonl"
        watch_begin "$WF"
        if [ "$TAG" = TRIM ]; then
            W0=$(date +%s)
            trim_point "$S" "$BV" "$LEAK_UA" || {
                say "$S: reference pedestal failed -- stopping this slot's scan"
                SLOT_FAIL="the untrimmed reference pedestal at ${BV} V failed"; break; }
            if ! watch_check "$WF" "$W0" "$(date +%s)" "TRIM at ${BV} V" TRIM; then
                say "$S: BIAS NOT HELD during the trim at ${BV} V -- the trim is not used, stopping this slot's scan"
                bias_fail "the bias dropped during the trim at ${BV} V (the Keithley at its ${LIMIT_UA} uA compliance)"; break
            fi
            step_ok TRIM
            if [ "$SLOT_RETRIM" = 1 ]; then
                say "$S: BV ${LOWBIAS_V} V (trim retry) -- ramp and read leakage"
                hv set "$LOWBIAS_V" --limit-ua "$LIMIT_UA" --settle "$SETTLE" \
                    || { say "$S: could not reach ${LOWBIAS_V} V -- stopping this slot's scan"
                         SLOT_NOTE="could not reach ${LOWBIAS_V} V"; break; }
                if retrim_bringup "$S"; then
                    say "$S: BV ${BV} V (trim retry) -- ramp and read leakage"
                    hv set "$BV" --limit-ua "$LIMIT_UA" --settle "$SETTLE" \
                        || { say "$S: could not reach ${BV} V -- stopping this slot's scan"
                             SLOT_NOTE="could not reach ${BV} V"; break; }
                    trim_only "$S" "$BV"
                fi
            fi
            continue
        fi

        say "$S: pedestals 1..$NRUNS at ${TAG}$SLOT_SFX"
        START=$(date +%s)
        pedestals_at "$S" "$TAG" "$FAMILY" "$BOARD" "$EXT"
        prc=$?
        if [ $prc -ne 0 ]; then
            say "$S: pedestals at ${TAG} failed (exit $prc$(void_note $prc)) -- stopping this slot's scan"
            SLOT_FAIL="the pedestals at ${TAG}$SLOT_SFX failed (exit $prc$(void_note $prc))"
            break
        fi
        if ! watch_check "$WF" "$START" "$(date +%s)" "${TAG} pedestals" "$TAG"; then
            say "$S: BIAS NOT HELD during the ${TAG} pedestals -- this point is NOT counted, stopping this slot's scan"
            bias_fail "the bias dropped during the ${TAG} pedestals (the Keithley at its ${LIMIT_UA} uA compliance)"; break
        fi
        step_ok "$TAG"
        SLOT_POINTS=$((SLOT_POINTS + 1))
        POINTS=$((POINTS + 1))

        if [ "$DRY" = "1" ]; then
            echo "[dry-run] collect: $COLLECT $S ${RUNTAG}${SLOT_SFX}_${TAG} ${SLOT_LBL}_${TAG}"
        else
            "$COLLECT" "$S" "${RUNTAG}${SLOT_SFX}_${TAG}" "${SLOT_LBL}_${TAG}"
        fi
        # the module is alone on the Keithley here: its reading is its own current
        W0=$(date +%s)
        ileak_point "$S" "$BV"
        ileak_watch "$WF" "$W0" "$BV"
        ileak_upload "$S" "$BV" "$LEAK_UA"
    done

    say "$S: bias scan done, $SLOT_POINTS of $(echo $BVLIST | wc -w | tr -d ' ') points$([ "$SLOT_TRY" -gt 1 ] && echo " on the retry")"
    hv_give
    return 0
}

# retry_ready S: the module may be brought up again: its HV is off and its relay open.
retry_ready() {
    local S="$1"
    RETRY_WHY=""
    if [ "$PARALLEL" = 1 ] && [ -n "$PAR_LAST_RID" ] && [ "$PAR_LAST_LEADER" != "$HV_ME" ]; then
        say "$S: waiting for round $PAR_LAST_RID to finish its bias points and turn the HV off (this module stays biased until then) before the retry"
        par wait-released "$PAR_LAST_RID" || {
            RETRY_WHY="round $PAR_LAST_RID's HV was never confirmed off"; return 1; }
    fi
    return 0
}

NBV=$(echo $BVLIST | wc -w | tr -d ' ')
LAST_SLOT=""; for S in $FILLED; do LAST_SLOT="$S"; done
ENDLIST=""

# Per-slot state survives the other slots, for the end-of-lane retry and the report.
SLOT_VARS="SLOT_DONE SLOT_CFG SLOT_EXPECT SLOT_SFX SLOT_LBL SLOT_FAIL SLOT_NOTE SLOT_BIASDROP SLOT_TRY FIRST_FAIL RETRY_WHY PAR_LAST_RID PAR_LAST_LEADER SLOT_ILEAK SLOT_ALONE"
save_slot()    { local v; for v in $SLOT_VARS; do eval "${1}_S_$v=\${$v}"; done; }
restore_slot() { local v; for v in $SLOT_VARS; do eval "$v=\${${1}_S_$v}"; done; }
slot_params()  {
    eval "FAMILY=\${${1}_FAMILY}; BOARD=\${${1}_BOARD}; NROCS=\${${1}_NROCS}"
    eval "POWERFLAG=\${${1}_POWERFLAG}; DESC=\${${1}_DESC}; SERIAL=\${${1}_SERIAL}"
    # run_slot.sh's POWER= (board fitted) is ped_run.sh's PED_EXTPOWER= (empty).
    EXT=1; [ -n "$POWERFLAG" ] && EXT=""
}
# slot_line S: the slot report's line, from the restored state.
slot_line() {
    local S="$1" n miss
    n=$(npoints); miss=$(missing_steps)
    if [ -z "$miss" ]; then
        if [ "$SLOT_TRY" -gt 2 ]; then echo "$S $SERIAL: all $NBV points, on the end-of-lane retry (first try: $FIRST_FAIL)"
        else echo "$S $SERIAL: all $NBV points$([ -n "$FIRST_FAIL" ] && echo ", on the retry (first try: $FIRST_FAIL)")"; fi
    elif [ "$SLOT_TRY" -gt 2 ]; then
        echo "$S $SERIAL: DROPPED after the end-of-lane retry: ${SLOT_FAIL:-${SLOT_NOTE:-stopped}} (first try: $FIRST_FAIL); $n of $NBV points; missing: $miss"
    elif [ -n "$FIRST_FAIL" ] && [ "$SLOT_TRY" -gt 1 ]; then
        echo "$S $SERIAL: DROPPED after one retry: ${SLOT_FAIL:-${SLOT_NOTE:-stopped}} (first try: $FIRST_FAIL); $n of $NBV points; missing: $miss"
    elif [ -n "$FIRST_FAIL" ]; then
        echo "$S $SERIAL: DROPPED, not retried ($RETRY_WHY): $FIRST_FAIL; $n of $NBV points; missing: $miss"
    else
        echo "$S $SERIAL: ${SLOT_NOTE:-stopped}; $n of $NBV points; missing: $miss (not retried)"
    fi
}

for S in $FILLED; do
    slot_params "$S"
    [ "$PARALLEL" = 1 ] && par at "$S"

    SLOT_TRY=1; SLOT_DONE=""; SLOT_CHECK=0; SLOT_ALONE=0
    slot_attempt "$S"
    FIRST_FAIL="$SLOT_FAIL"; RETRY_WHY=""
    if [ -n "$FIRST_FAIL" ]; then
        if [ "$SLOT_ALONE" = 1 ]; then
            RETRY_WHY="it runs alone on the Keithley after the shared rounds"
            say "$S: NO IMMEDIATE RETRY: $RETRY_WHY -- the end of this lane takes it"
        elif [ "$SLOT_BIASDROP" = 1 ]; then
            RETRY_WHY="the bias dropped; the same round would drop again"
            say "$S: NO IMMEDIATE RETRY: $RETRY_WHY$([ "$ENDRETRY" = 1 ] && echo " -- it gets the end-of-lane retry, every module's leakage checked alone first")"
        elif [ "$IMMRETRY" = 0 ]; then
            # deferred: the lane keeps in step with the other shelves; the retry comes at the end,
            # in a round shared with every other shelf's retries. The module stays biased until
            # its round is off, so wait for that before the next slot's bring-up (the next round
            # could not start earlier anyway: one Keithley).
            say "$S: RETRY DEFERRED to the end of the lane ($SERIAL): $FIRST_FAIL -- the lane goes on with its next slot, in step with the other shelves"
            retry_ready "$S" || say "$S: WARNING: $RETRY_WHY"
        elif retry_ready "$S"; then
            say "$S: RETRY ($SERIAL): the first try stopped: $FIRST_FAIL. Fresh bring-up at 0 V, then: $(missing_steps)"
            SLOT_TRY=2
            slot_attempt "$S"
        else
            say "$S: NO RETRY: $RETRY_WHY"
        fi
    fi
    # still missing points after a failure worth another try: the end of the lane takes it
    if { [ "$ENDRETRY" = 1 ] || [ "$SLOT_ALONE" = 1 ]; } && [ -n "$SLOT_FAIL" ] && [ -n "$(missing_steps)" ]; then
        ENDLIST="$ENDLIST $S"
    fi
    save_slot "$S"
    # the lane is done with this slot: other lanes stop waiting for it -- unless the end-of-lane
    # retry will bring slots back, said in the same write so nobody stops waiting in between
    if [ "$PARALLEL" = 1 ]; then
        if [ "$S" = "$LAST_SLOT" ] && [ -n "$ENDLIST" ]; then par done "$S" --redo "${ENDLIST# }"; else par done "$S"; fi
    fi

    # HV is released: the upload holds nothing up but this lane's next slot
    [ "$(npoints)" -gt 0 ] && db_upload
done

if [ -n "$ENDLIST" ]; then
    say "END-OF-LANE RETRY for$ENDLIST: every slot of this lane has had its turn; one more try each, one after the other"
    say "reset: this lane's daq-client restarts and the Kria's i2c-server stops; each bring-up below reloads the firmware and restarts the i2c and daq servers"
    client '. "$MM/lib.sh"
    ssh -o BatchMode=yes -o ConnectTimeout=10 "$KRIA" "pkill -f \"[z]mq_server\"; true"
    puller_restart' || echo "WARNING: the reset did not finish cleanly -- the bring-up restarts the servers anyway"
    for S in $ENDLIST; do
        restore_slot "$S"; slot_params "$S"
        [ "$PARALLEL" = 1 ] && par at "$S"
        # its last round must be off: a member that left a round early stays biased until then
        if retry_ready "$S"; then
            if [ "$SLOT_ALONE" = 1 ] && [ "$PARALLEL" = 1 ]; then
                # taken out of the shared rounds by the IV budget: this module alone on the Keithley
                # (the lock held, the Vitrek routed to this slot only), its leakage checked first
                SLOT_CHECK=1
                say "$S: ALONE ($SERIAL): $SLOT_FAIL. It runs by itself on the Keithley now (the other lanes' rounds wait for the lock, not for this lane). Fresh bring-up at 0 V, then: $(missing_steps); its leakage checked first"
                SLOT_TRY=3
                par solo on
                PARALLEL=0
                slot_attempt "$S"
                PARALLEL=1
                par solo off
            else
                SLOT_CHECK="$SLOT_BIASDROP"
                say "$S: END-OF-LANE RETRY ($SERIAL): it stopped on: $SLOT_FAIL. Fresh bring-up at 0 V, then: $(missing_steps)$([ "$SLOT_CHECK" = 1 ] && echo "; every module's leakage checked alone first")"
                SLOT_TRY=3
                slot_attempt "$S"
            fi
        else
            say "$S: NO END-OF-LANE RETRY: $RETRY_WHY"
        fi
        SLOT_CHECK=0
        save_slot "$S"
        [ "$PARALLEL" = 1 ] && par done "$S"
        [ "$(npoints)" -gt 0 ] && db_upload
    done
fi

RAN=0; REPORT="$PULLED_REPORT"      # modules the IV grade check pulled lead the slot report
for S in $FILLED; do
    restore_slot "$S"; slot_params "$S"
    [ "$(npoints)" -gt 0 ] && RAN=$((RAN + 1))
    n=$(trg_note "$S")
    REPORT="$REPORT
  $(slot_line "$S")${n:+; TRIGGER LINK DROPPED: $n}"
done
trg_reset
say "ALL SLOTS DONE -- $RAN of $(echo $FILLED | wc -w | tr -d ' ') slots produced pedestals, $POINTS bias point(s) in total"
echo "SLOT REPORT:$REPORT"
if [ "$ILEAK" = 1 ]; then
    IREP=""
    for S in $FILLED; do
        restore_slot "$S"; slot_params "$S"
        [ -n "$SLOT_ILEAK" ] && IREP="$IREP
  $S $SERIAL: $SLOT_ILEAK"
    done
    [ -n "$IREP" ] && echo "LEAKAGE ESTIMATE REPORT:$IREP"
fi
[ "$RAN" -gt 0 ] && grade
[ "$RAN" -gt 0 ] && batch_folders
[ "$RAN" -gt 0 ]
