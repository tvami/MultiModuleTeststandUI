# hv_parallel.sh (sourced by run_slots_hv.sh): parallel bias, one Keithley for
# every lane's slot (MMTS_bench.hv.parallel_bias). The first lane on the roster
# leads: per module alone, relay + HV on + leakage check + HV off; leakiest left
# out until the sum fits parallel_sum_uA; then all relays closed, HV on once, and
# per BV every lane takes pedestals. Followers never touch the Keithley or Vitrek;
# stopping the LEADER ramps the whole round down. Relays move only with output off.
# leakCHECK=0 skips the checks: only the compliance protects the modules -- except in a
# round with an end-of-lane retry after a bias drop (a member entered with --check): that
# round checks every module alone first, so a module that breaks down is left out.
# A reading at the compliance stops the round: the modules got less than the set voltage.
# 2026-12-10: "at the compliance" is the Keithley's own flag too (not only the readings'
# level), every point is watched while it runs (bias_watch.py: a lane whose pedestals ran
# while the Keithley sat at its compliance does not count that point), and a round without
# leakage checks first sums the members' IVs (iv_budget.py): the module over the budget is
# taken out and runs alone at the end of its lane.

PAR_RID=""          # the round this lane is LEADING; the exit trap finishes it
ROUND_CHECK=0       # this round checks every module's leakage alone first

par() { python3 "$HERE/hv_parallel.py" --lane "$HV_ME" --pid $$ "$@"; }

parallel_on_exit() {
    [ "${PARALLEL:-0}" = 1 ] || return 0
    if [ -n "$PAR_RID" ]; then
        par finish "$PAR_RID" "the leader $HV_ME stopped" 2>/dev/null
        PAR_RID=""
    fi
    par leave 2>/dev/null
    return 0
}

# parallel_slot S: this lane's slot S, from the gate to the end of its bias scan.
parallel_slot() {
    local S="$1" relay roster rid leader members
    relay=$(python3 "$SWITCH" vitrek --to "$S" --print-relay 2>&1) || {
        say "$S: $relay -- no HV for this slot"; SLOT_NOTE="no Vitrek relay"; return 1; }
    say "$S: waiting for the other shelves (parallel bias, up to ${PAR_WAIT} s)"
    roster=$(par enter "$S" --relay "$relay" --serial "${SERIAL:-}" --wait "$PAR_WAIT" $([ "${SLOT_CHECK:-0}" = 1 ] && echo --check)) || {
        say "$S: could not join the parallel bias -- no HV for this slot"; SLOT_NOTE="could not join the parallel bias"; return 1; }
    read -r rid leader ROUND_CHECK members <<EOF
$(python3 -c 'import json, sys
r = json.loads(sys.argv[1])
print(r["rid"], r["leader"], int(any(m.get("check") for m in r["members"])),
      " ".join("%s:%s" % (m["lane"], m["relay"]) for m in r["members"]))' "$roster")
EOF
    PAR_LAST_RID="$rid"; PAR_LAST_LEADER="$leader"     # a retry waits for this round's HV off
    local dropped
    dropped=$(python3 -c 'import json, sys; print(" ".join(json.loads(sys.argv[1]).get("dropped", [])))' "$roster")
    echo "parallel bias round $rid: biased together:$(for m in $members; do printf ' %s (relay %s)' "${m%%:*}" "${m##*:}"; done); leader $leader${dropped:+; not waited for: $dropped}$([ "$ROUND_CHECK" = 1 ] && [ "$LEAKCHK" = 0 ] && echo "; every module's leakage checked alone first (a retry after the bias dropped)")"
    PAR_SERIALS=$(python3 -c 'import json, sys
print(" ".join("%s=%s" % (m["lane"], m.get("serial", "")) for m in json.loads(sys.argv[1])["members"] if m.get("serial")))' "$roster")
    if [ "$leader" = "$HV_ME" ]; then
        parallel_lead "$S" "$rid" "$members"
    else
        parallel_follow "$S" "$rid" "$leader"
    fi
}

parallel_lead() {
    local S="$1" rid="$2" members="$3" m lane r out lrc verdict line passed="" mine=0 followers=""
    local lc="$LEAKCHK" budget="$PAR_SUM_UA"
    # a check only for a retry after a bias drop: its aim is to stay out of the compliance, so
    # the sum may use 90% of it (each module alone still aborts above maxLEAK)
    if [ "$ROUND_CHECK" = 1 ] && [ "$LEAKCHK" = 0 ]; then
        lc=1; budget=$(python3 -c "print('%g' % (0.9 * float('$LIMIT_UA')))")
    fi
    PAR_RID="$rid"
    hv_take "$S" || {
        say "$S: the Keithley never came free -- no HV for this round"
        SLOT_NOTE="the Keithley never came free"
        par finish "$rid" "the Keithley never came free"; PAR_RID=""; par released "$rid"; return 1; }
    local ptmp; ptmp=$(mktemp -d "${TMPDIR:-/tmp}/hvpar.XXXXXX")

    if [ "$lc" = 0 ]; then
        # no checks: every module passes -- unless the modules' IVs say the sum will not fit
        # (iv_budget.py, MMTS_bench.hv.iv_budget): the module over it runs ALONE at its lane's end
        local alone="" bl bv_list
        if [ "$IVBUDGET" = 1 ] && [ -n "$PAR_SERIALS" ]; then
            bv_list=$(for st in $SCANSTEPS; do printf '%s ' "${st%%:*}"; done)
            bl=$(timeout 60 "${MMTS_VENV:-/data/hep/mmts/venv}/bin/python3" "$HERE/iv_budget.py" --conf "$CONF" \
                 --budget-ua "$(python3 -c "print('%g' % (0.9 * float('$LIMIT_UA')))")" --bv "$bv_list" \
                 ${TEMP:+--temp "$TEMP"} $PAR_SERIALS 2>&1)
            printf '%s\n' "$bl" | sed 's/^/---- parallel bias: IV budget: /'
            alone=$(printf '%s\n' "$bl" | sed -n 's/^alone \([^ ]*\) .*/\1/p' | tr '\n' ' ')
        fi
        [ -z "$alone" ] && echo "---- parallel bias: leakage check SKIPPED (leakCHECK=0): every module joins; only the ${LIMIT_UA} uA compliance protects them"
        passed=""
        for m in $members; do
            lane="${m%%:*}"
            case " $alone " in
                *" $lane "*)
                    local why; why=$(printf '%s\n' "$bl" | sed -n "s/^alone $lane [^ ]* //p" | head -1)
                    par leak "$rid" "$lane" fail --json "HV leakcheck fail {\"error\": \"alone: $why\"}"
                    if [ "$lane" = "$HV_ME" ]; then
                        say "$S: TAKEN OUT of the parallel bias: $why -- it runs ALONE at the end of this lane (still leading the round)"
                        SLOT_ALONE=1; SLOT_FAIL="taken out of the parallel bias, to run alone: $why"
                    fi ;;
                *)
                    par leak "$rid" "$lane" pass --json 'HV leakcheck skipped {"leakCHECK": 0}'
                    passed="$passed $m"
                    [ "$lane" = "$HV_ME" ] && mine=1 || followers="$followers,$lane" ;;
            esac
        done
    else
    # One module at a time: the per-module leakage the shared bias cannot give.
    for m in $members; do
        lane="${m%%:*}"; r="${m##*:}"
        if [ "$lane" = "$HV_ME" ]; then
            say "$S: leakage check at ${LEAKV} V (relay $r alone)"
        else
            echo "---- parallel bias: leakage check of $lane at ${LEAKV} V (relay $r alone)"
        fi
        if ! python3 "$SWITCH" vitrek --relays "$r"; then
            par leak "$rid" "$lane" fail --json "HV leakcheck fail {\"error\": \"relay $r would not close\"}"
            continue
        fi
        if ! hv on --limit-ua "$LIMIT_UA"; then
            par leak "$rid" "$lane" fail --json 'HV leakcheck fail {"error": "HV would not turn on"}'
            hv off --limit-ua "$LIMIT_UA"
            continue
        fi
        out=$(hv leakcheck $LEAKV --limit-ua "$LIMIT_UA" --abort-ua "$MAXLEAK" --settle "$SETTLE" 2>&1); lrc=$?
        printf '%s\n' "$out" | sed "s/^/[$lane] /;s/^\[$HV_ME\] //"
        # output off before the next relay moves
        hv off --limit-ua "$LIMIT_UA" || echo "WARNING: hv.py off failed between leakage checks"
        case $lrc in 0) verdict=pass ;; 3) verdict=abort ;; *) verdict=fail ;; esac
        line=$(printf '%s\n' "$out" | grep -E '^HV leakcheck ' | tail -1)
        if [ "$verdict" = pass ]; then
            # published after the sum check below
            printf '%s\n' "$line" > "$ptmp/$lane.json"
            passed="$passed $m"
        else
            par leak "$rid" "$lane" "$verdict" --json "$line"
        fi
        if [ "$verdict" != pass ] && [ "$lane" = "$HV_ME" ]; then
            if [ "$verdict" = abort ]; then
                say "$S: LEAKAGE ABORT -- more than ${MAXLEAK} uA below 500 V, no pedestals (still leading the round)"
                SLOT_NOTE="leakage abort (over ${MAXLEAK} uA)"
            else
                say "$S: leakage check failed (exit $lrc) -- no pedestals (still leading the round)"
                SLOT_NOTE="leakage check failed"
            fi
        fi
    done

    # The SUM must fit: leave out the leakiest until it does.
    local keep="" sumline
    sumline=$(python3 "$HERE/hv_parallel_sum.py" --budget-ua "$budget" --dir "$ptmp" \
        $([ "$DRY" = 1 ] && echo --unknown-ua 0) $passed)
    keep=$(printf '%s\n' "$sumline" | sed -n 's/^keep *//p')
    echo "---- parallel bias: $(printf '%s\n' "$sumline" | sed -n 's/^sum //p')"
    for m in $passed; do
        lane="${m%%:*}"
        case " $keep " in
            *" $m "*)
                par leak "$rid" "$lane" pass --json "$(cat "$ptmp/$lane.json")"
                [ "$lane" = "$HV_ME" ] && mine=1 || followers="$followers,$lane" ;;
            *)
                par leak "$rid" "$lane" fail --json "HV leakcheck fail {\"error\": \"left out: the round's summed leakage is over the parallel budget of ${budget} uA\"}"
                [ "$lane" = "$HV_ME" ] && { say "$S: LEFT OUT of the parallel bias: summed leakage over ${budget} uA, no pedestals; check this module by hand (still leading the round)"
                                            SLOT_NOTE="left out: summed leakage over ${budget} uA"; } ;;
        esac
    done
    passed="$keep"
    fi
    rm -rf "$ptmp"
    followers="${followers#,}"

    if [ -z "$passed" ]; then
        echo "---- parallel bias: no module passed the leakage check, no bias scan"
        par finish "$rid" "no module passed the leakage check"; PAR_RID=""
        hv_give; par released "$rid"; return 0
    fi

    # Every module that passed, together.
    local relays="" n=0
    for m in $passed; do relays="$relays,${m##*:}"; n=$((n + 1)); done
    relays="${relays#,}"
    say "$S: HV routing to every module of the round (Vitrek relays $relays)"
    python3 "$SWITCH" vitrek --relays "$relays" || {
        say "$S: the round's relays would not close -- no bias scan"
        SLOT_NOTE="the round's relays would not close"
        par finish "$rid" "the relays would not close"; PAR_RID=""; hv_give; par released "$rid"; return 1; }
    say "$S: HV on, compliance ${LIMIT_UA} uA (parallel bias: $n modules on one Keithley)"
    hv on --limit-ua "$LIMIT_UA" || {
        say "$S: HV would not turn on -- no bias scan"
        SLOT_NOTE="HV would not turn on"
        par finish "$rid" "HV would not turn on"; PAR_RID=""; hv_give; par released "$rid"; return 1; }

    local BV TAG STEP LEAK LEAK_UA prc SLOT_POINTS=0 START CMPL dwhy WF="" W0
    for STEP in $SCANSTEPS; do
        BV=${STEP%%:*}; TAG=${STEP##*:}
        # alone in the round: no ramp for nobody (own module out) or for a point it has (retry)
        if [ -z "$followers" ]; then
            [ "$mine" = 1 ] || { echo "---- parallel bias: no module left in the round, stopping its scan"; break; }
            skip_step "$TAG" && continue
        fi
        say "$S: BV ${BV} V$(step_note "$BV" "$TAG") -- ramp and read leakage (total of $n modules in parallel)"
        out=$(hv set "$BV" --limit-ua "$LIMIT_UA" --settle "$SETTLE" 2>&1); lrc=$?
        printf '%s\n' "$out"
        [ $lrc -eq 0 ] || { say "$S: could not reach ${BV} V -- stopping the round's scan"
                            [ "$mine" = 1 ] && bias_fail "could not reach ${BV} V"
                            par finish "$rid" "could not reach ${BV} V"; break; }
        LEAK=$(printf '%s\n' "$out" | sed -n 's/^HV set ok .*"current_A": *\([-0-9.eE+]*\).*/\1/p' | tail -1)
        CMPL=$(set_cmpl "$out")
        dry_compliance "$TAG" && LEAK=$(dry_compliance_current)
        dry_cmpl_flag "$TAG" && { LEAK=$(dry_cmpl_current); CMPL=1; }
        LEAK_UA=$([ -n "$LEAK" ] && python3 -c "print('%.6g' % (float('$LEAK') * 1e6))" 2>/dev/null)
        # "=": argparse takes -1.2e-08 for an option (Forward bias reads negative)
        par point "$rid" "$TAG" --current-a="$LEAK" --compliance "$CMPL"
        # at the compliance the modules get less than BV: no pedestals here or above
        dwhy=$(drop_why "$LEAK_UA" "$CMPL")
        if [ -n "$dwhy" ]; then
            say "$S: BIAS DROPPED at ${BV} V: $dwhy, so the modules get less than ${BV} V -- no pedestals at this point, the round stops here"
            [ "$mine" = 1 ] && bias_fail "the bias dropped at ${BV} V (the Keithley at its ${LIMIT_UA} uA compliance)"
            par finish "$rid" "the bias dropped at ${BV} V (compliance)"; break
        fi
        # watched until the next set point: every lane checks its own time window in this file
        WF="$PAR_ROOT/rounds/$rid/watch_${TAG}.jsonl"
        watch_begin "$WF"
        # the trim step: every lane trims its own module at this voltage
        if [ "$TAG" = TRIM ]; then
            local me_re=0 re=""
            if [ "$mine" = 1 ] && ! skip_step TRIM; then
                W0=$(date +%s)
                if ! trim_point "$S" "$BV" "$LEAK_UA"; then
                    say "$S: reference pedestal failed -- this module leaves the scan, the others go on"; mine=2
                    SLOT_FAIL="the untrimmed reference pedestal at ${BV} V failed"
                elif ! watch_check "$WF" "$W0" "$(date +%s)" "TRIM at ${BV} V" TRIM; then
                    say "$S: BIAS NOT HELD during the trim at ${BV} V -- the trim is not used, this module leaves the scan (still leading the round)"; mine=2
                    bias_fail "the bias dropped during the trim at ${BV} V (the Keithley at its ${LIMIT_UA} uA compliance)"
                else
                    step_ok TRIM
                fi
                [ "$mine" = 1 ] && [ "$SLOT_RETRIM" = 1 ] && me_re=1
            fi
            [ -n "$followers" ] && par wait-pdone "$rid" "$TAG" "$followers"
            [ -n "$followers" ] && re=$(par pdone-with "$rid" "$TAG" retrim "$followers")
            if [ "$me_re" = 1 ] || [ -n "$re" ]; then
                parallel_retrim_lead "$S" "$rid" "$BV" "$me_re" "$re" || break
            fi
            continue
        fi

        if [ "$mine" = 1 ] && ! skip_step "$TAG"; then
            say "$S: pedestals 1..$NRUNS at ${TAG}$SLOT_SFX"
            START=$(date +%s)
            pedestals_at "$S" "$TAG" "$FAMILY" "$BOARD" "$EXT"; prc=$?
            if [ $prc -ne 0 ]; then
                say "$S: pedestals at ${TAG} failed (exit $prc$(void_note $prc)) -- this module leaves the scan, the others go on"
                mine=2
                SLOT_FAIL="the pedestals at ${TAG}$SLOT_SFX failed (exit $prc$(void_note $prc))"
            elif ! watch_check "$WF" "$START" "$(date +%s)" "${TAG} pedestals" "$TAG"; then
                say "$S: BIAS NOT HELD during the ${TAG} pedestals -- this point is NOT counted, this module leaves the scan (still leading the round)"
                mine=2
                bias_fail "the bias dropped during the ${TAG} pedestals (the Keithley at its ${LIMIT_UA} uA compliance)"
            else
                step_ok "$TAG"
                SLOT_POINTS=$((SLOT_POINTS + 1)); POINTS=$((POINTS + 1))
                if [ "$DRY" = "1" ]; then
                    echo "[dry-run] collect: $COLLECT $S ${RUNTAG}${SLOT_SFX}_${TAG} ${SLOT_LBL}_${TAG}"
                else
                    "$COLLECT" "$S" "${RUNTAG}${SLOT_SFX}_${TAG}" "${SLOT_LBL}_${TAG}"
                fi
                # the leader holds the bias: the followers' estimates wait in wait-pdone below.
                # The reading is the round's total, not this module's: no current is stored.
                W0=$(date +%s)
                ileak_point "$S" "$BV"
                ileak_watch "$WF" "$W0" "$BV"
                ileak_upload "$S" "$BV"
            fi
        fi
        [ -n "$followers" ] && par wait-pdone "$rid" "$TAG" "$followers"
    done
    par finish "$rid" "done"; PAR_RID=""

    [ "$mine" != 0 ] && say "$S: bias scan done, $SLOT_POINTS of $(echo $BVLIST | wc -w | tr -d ' ') points$([ "$SLOT_TRY" -gt 1 ] && echo " on the retry")"
    hv_give
    par released "$rid"
    [ $SLOT_POINTS -gt 0 ] && RAN=$((RAN + 1))
    return 0
}

# parallel_retrim_lead S RID TRIM_BV ME RETRIM_LANES: after failed trims, drop the
# round to LOWBIAS_V (those modules bring up there), back to TRIM_BV, retry the trims once.
parallel_retrim_lead() {
    local S="$1" rid="$2" TBV="$3" me="$4" re="$5" out lrc
    say "$S: BV ${LOWBIAS_V} V (trim retry for$([ "$me" = 1 ] && printf ' %s' "$HV_ME")$(printf ' %s' ${re//,/ })) -- ramp and read leakage (total of $n modules in parallel)"
    out=$(hv set "$LOWBIAS_V" --limit-ua "$LIMIT_UA" --settle "$SETTLE" 2>&1); lrc=$?
    printf '%s\n' "$out"
    [ $lrc -eq 0 ] || { say "$S: could not reach ${LOWBIAS_V} V -- stopping the round's scan"
                        par finish "$rid" "could not reach ${LOWBIAS_V} V"; return 1; }
    par point "$rid" RETRIM_LOW
    [ "$me" = 1 ] && retrim_bringup "$S"
    [ -n "$re" ] && par wait-pdone "$rid" RETRIM_LOW "$re"
    say "$S: BV ${TBV} V (trim retry) -- ramp and read leakage (total of $n modules in parallel)"
    out=$(hv set "$TBV" --limit-ua "$LIMIT_UA" --settle "$SETTLE" 2>&1); lrc=$?
    printf '%s\n' "$out"
    [ $lrc -eq 0 ] || { say "$S: could not reach ${TBV} V -- stopping the round's scan"
                        par finish "$rid" "could not reach ${TBV} V"; return 1; }
    par point "$rid" RETRIM
    [ "$me" = 1 ] && [ "$SLOT_RETRIM" = 1 ] && trim_only "$S" "$TBV"
    [ -n "$re" ] && par wait-pdone "$rid" RETRIM "$re"
    return 0
}

parallel_follow() {
    local S="$1" rid="$2" leader="$3" line lrc lo pt BV TAG STEP LEAK LEAK_UA prc SLOT_POINTS=0 START CMPL dwhy WF W0
    if [ "$LEAKCHK" = 0 ] && [ "$ROUND_CHECK" = 0 ]; then
        say "$S: leakage check SKIPPED (leakCHECK=0) -- only the ${LIMIT_UA} uA compliance protects this module"
    else
        say "$S: leakage check at ${LEAKV} V (measured by the bias leader $leader)"
    fi
    line=$(par wait-leak "$rid"); lrc=$?
    [ -n "$line" ] && printf '%s\n' "$line"
    case $lrc in
        0) ;;
        3) say "$S: LEAKAGE ABORT -- more than ${MAXLEAK} uA below 500 V, no pedestals"
           SLOT_NOTE="leakage abort (over ${MAXLEAK} uA)"; return 0 ;;
        4) say "$S: the round ended before this module's leakage check -- no pedestals"
           bias_fail "the round ended before the leakage check"; return 1 ;;
        *) case "$line" in
               *"alone:"*) local aw; aw=$(printf '%s' "$line" | sed -n 's/.*"error": "alone: \(.*\)"}.*/\1/p')
                           say "$S: TAKEN OUT of the parallel bias: ${aw:-the IVs say the sum will not fit} -- it runs ALONE at the end of this lane"
                           SLOT_ALONE=1; SLOT_FAIL="taken out of the parallel bias, to run alone: ${aw:-the IVs say the sum will not fit}"
                           return 1 ;;
               *"left out:"*) lo=$(printf '%s' "$line" | grep -oE 'budget of [0-9][0-9.e+]* uA' | grep -oE '[0-9][0-9.e+]*' | head -1)
                              say "$S: LEFT OUT of the parallel bias: summed leakage over ${lo:-$PAR_SUM_UA} uA, no pedestals; check this module by hand"
                              SLOT_NOTE="left out: summed leakage over ${lo:-$PAR_SUM_UA} uA" ;;
               *) say "$S: leakage check failed -- no pedestals"; SLOT_NOTE="leakage check failed" ;;
           esac
           return 1 ;;
    esac

    for STEP in $SCANSTEPS; do
        BV=${STEP%%:*}; TAG=${STEP##*:}
        # a retry: this module has that point already; the leader only needs to hear so
        if skip_step "$TAG"; then par pdone "$rid" "$TAG" ok; continue; fi
        echo "---- parallel bias: waiting for $leader to reach ${BV} V ($TAG)"
        pt=$(par wait-point "$rid" "$TAG") || {
            say "$S: the round stopped before ${BV} V -- ending this slot's scan"
            bias_fail "the round stopped before ${BV} V"; break; }
        LEAK=$(python3 -c 'import json, sys; print(json.loads(sys.argv[1]).get("current_A") or "")' "$pt")
        CMPL=$(python3 -c 'import json, sys; print(1 if json.loads(sys.argv[1]).get("compliance") else 0)' "$pt")
        LEAK_UA=$([ -n "$LEAK" ] && python3 -c "print('%.6g' % (float('$LEAK') * 1e6))" 2>/dev/null)
        say "$S: BV ${BV} V -- set by the bias leader $leader (current is the total of every in parallel module)"
        [ -n "$LEAK" ] && printf 'HV set ok {"current_A": %s, "volts": %s, "in parallel": true, "in_compliance": %s}\n' "$LEAK" "$BV" "$([ "$CMPL" = 1 ] && echo true || echo false)"
        dwhy=$(drop_why "$LEAK_UA" "$CMPL")
        WF="$PAR_ROOT/rounds/$rid/watch_${TAG}.jsonl"
        if [ -n "$dwhy" ]; then
            say "$S: BIAS DROPPED at ${BV} V: $dwhy, so this module gets less than ${BV} V -- no pedestals here, stopping this slot's scan"
            bias_fail "the bias dropped at ${BV} V (the Keithley at its ${LIMIT_UA} uA compliance)"
            par pdone "$rid" "$TAG" fail; par quit "$rid"; break
        fi
        if [ "$TAG" = TRIM ]; then
            W0=$(date +%s)
            if ! trim_point "$S" "$BV" "$LEAK_UA"; then
                par pdone "$rid" "$TAG" fail; par quit "$rid"
                say "$S: reference pedestal failed -- stopping this slot's scan"
                SLOT_FAIL="the untrimmed reference pedestal at ${BV} V failed"; break
            fi
            local cut
            if ! cut=$(par status "$rid"); then
                say "$S: the round ended during the trim ($cut) -- the bias may have dropped, stopping this slot's scan"
                bias_fail "the round ended during the trim ($cut)"
                par quit "$rid"; break
            fi
            if ! watch_check "$WF" "$W0" "$(date +%s)" "TRIM at ${BV} V" TRIM; then
                say "$S: BIAS NOT HELD during the trim at ${BV} V -- the trim is not used, stopping this slot's scan"
                bias_fail "the bias dropped during the trim at ${BV} V (the Keithley at its ${LIMIT_UA} uA compliance)"
                par pdone "$rid" "$TAG" fail; par quit "$rid"; break
            fi
            step_ok TRIM
            if [ "$SLOT_RETRIM" = 1 ]; then
                par pdone "$rid" "$TAG" retrim
                echo "---- parallel bias: waiting for $leader to drop to ${LOWBIAS_V} V for the trim retry"
                par wait-point "$rid" RETRIM_LOW >/dev/null || {
                    say "$S: the round stopped before the trim retry -- ending this slot's scan"
                    SLOT_NOTE="the round stopped before the trim retry"; break; }
                say "$S: BV ${LOWBIAS_V} V (trim retry) -- set by the bias leader $leader"
                retrim_bringup "$S"
                par pdone "$rid" RETRIM_LOW ok
                par wait-point "$rid" RETRIM >/dev/null || {
                    say "$S: the round stopped before the trim retry -- ending this slot's scan"
                    SLOT_NOTE="the round stopped before the trim retry"; break; }
                say "$S: BV ${BV} V (trim retry) -- set by the bias leader $leader"
                [ "$SLOT_RETRIM" = 1 ] && trim_only "$S" "$BV"
                if ! cut=$(par status "$rid"); then
                    say "$S: the round ended during the trim retry ($cut) -- stopping this slot's scan"
                    SLOT_NOTE="the round ended during the trim retry ($cut)"
                    par quit "$rid"; break
                fi
                par pdone "$rid" RETRIM ok
            else
                par pdone "$rid" "$TAG" ok
            fi
            continue
        fi

        say "$S: pedestals 1..$NRUNS at ${TAG}$SLOT_SFX"
        START=$(date +%s)
        pedestals_at "$S" "$TAG" "$FAMILY" "$BOARD" "$EXT"; prc=$?
        # If the leader stopped DURING these pedestals the bias dropped: do not count them.
        local cut
        if cut=$(par status "$rid"); then :; else
            say "$S: the round ended during the ${TAG} pedestals ($cut) -- the bias may have dropped, this point is NOT counted"
            bias_fail "the round ended during the ${TAG} pedestals ($cut)"
            par quit "$rid"
            break
        fi
        if [ $prc -ne 0 ]; then
            par pdone "$rid" "$TAG" fail; par quit "$rid"
            say "$S: pedestals at ${TAG} failed (exit $prc$(void_note $prc)) -- stopping this slot's scan"
            SLOT_FAIL="the pedestals at ${TAG}$SLOT_SFX failed (exit $prc$(void_note $prc))"
            break
        fi
        if ! watch_check "$WF" "$START" "$(date +%s)" "${TAG} pedestals" "$TAG"; then
            say "$S: BIAS NOT HELD during the ${TAG} pedestals -- this point is NOT counted, stopping this slot's scan"
            bias_fail "the bias dropped during the ${TAG} pedestals (the Keithley at its ${LIMIT_UA} uA compliance)"
            par pdone "$rid" "$TAG" fail; par quit "$rid"; break
        fi
        step_ok "$TAG"
        SLOT_POINTS=$((SLOT_POINTS + 1)); POINTS=$((POINTS + 1))
        if [ "$DRY" = "1" ]; then
            echo "[dry-run] collect: $COLLECT $S ${RUNTAG}${SLOT_SFX}_${TAG} ${SLOT_LBL}_${TAG}"
        else
            "$COLLECT" "$S" "${RUNTAG}${SLOT_SFX}_${TAG}" "${SLOT_LBL}_${TAG}"
        fi
        # leakage estimate BEFORE "done": the leader holds this voltage until every lane is done
        W0=$(date +%s)
        ileak_point "$S" "$BV"
        ileak_watch "$WF" "$W0" "$BV"
        if [ -n "$ILEAK_DIRS" ] && ! cut=$(par status "$rid"); then
            say "$S: the round ended during the leakage estimate ($cut) -- the bias may have dropped, the estimate is NOT used"
            SLOT_ILEAK="failed: the round ended during the estimate ($cut)"; ILEAK_DIRS=""
        fi
        par pdone "$rid" "$TAG" ok
        ileak_upload "$S" "$BV"
    done
    par quit "$rid"
    say "$S: bias scan done, $SLOT_POINTS of $(echo $BVLIST | wc -w | tr -d ' ') points$([ "$SLOT_TRY" -gt 1 ] && echo " on the retry")"
    [ $SLOT_POINTS -gt 0 ] && RAN=$((RAN + 1))
    return 0
}
