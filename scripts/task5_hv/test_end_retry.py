#!/usr/bin/env python3
"""End-of-lane retry and bias-drop handling, dry run (MMTS_DRYRUN=1).

MMTS_DRYRUN_FAIL injects gate/pedestal failures per try (@1 first, @2 the immediate retry,
@3 the end-of-lane retry); MMTS_DRYRUN_COMPLIANCE makes the HV reading at a step sit at the
compliance (a bias drop).

  - a slot that fails its try and its immediate retry gets one more try at the end of the lane,
    after the lane's other slots and a reset (daq-client restart, i2c-server stopped)
  - failing that too, it is DROPPED after the end-of-lane retry: three gate attempts, no fourth
  - endRETRY=0 turns it off
  - a bias drop: no pedestals at that point, no immediate retry, the end-of-lane retry checks
    the leakage first and takes the missing points
  - a retry of a trimmed slot brings up again at 0 V, so the trims reach the chips
  - parallel: two shelves' end-of-lane retries share one round (one slot per shelf), with the
    leakage check when the bias dropped; a shelf's own retries go one after the other

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_end_retry.py   (default: the one next to it)
"""
import os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.environ.get('RUN_SLOTS', os.path.join(HERE, 'run_slots_hv.sh'))
os.chdir(ROOT)
fails = 0
M1, M2, M3 = '320MLF3TDSB0022', '320MLF3TDSB0023', '320MLF3TDSB0024'


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")
for k in ("endRETRY", "ivGATE", "MMTS_DRYRUN_FAIL", "MMTS_DRYRUN_COMPLIANCE"):
    BASE.pop(k, None)


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, immRETRY="1", useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="0,300,300", nRUNS="1",
               label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000", leakCHECK="0",
               ivGATE="0", moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def report(out):
    return out.split("SLOT REPORT:")[-1] if "SLOT REPORT:" in out else ""


def pos(text, frag, start=0):
    return text.find(frag, start)


# 1. serial: A's gate fails twice; B runs; reset; A's end-of-lane retry passes
r = runner("K7", 7, "10.0.1.28", "e1", moduleIDA=M1, moduleIDB=M2, MMTS_DRYRUN_FAIL="A:GATE@1,A:GATE@2")
o = r.communicate(timeout=300)[0]
check("end retry: exit 0", r.returncode, 0)
check("end retry: A immediate retry still happens", "A: bring-up and gate (RETRY)" in o, True)
iB, iEnd = pos(o, "B: bring-up and gate"), pos(o, "END-OF-LANE RETRY for A")
check("end retry: B runs before A's end-of-lane retry", 0 < iB < iEnd, True)
iReset = pos(o, "reset: this lane's daq-client restarts")
check("end retry: the lane is reset first", iEnd < iReset < pos(o, "A: bring-up and gate (END-OF-LANE RETRY)"), True)
check("end retry: the reset restarts the daq-client", "puller_restart" in o[iReset:], True)
check("end retry: A gets its points on the end retry", "A: pedestals 1..1 at BV300_trimmed" in o[iEnd:], True)
check("end retry: report A", f"A {M1}: all 3 points, on the end-of-lane retry (first try: gate: bring-up failed" in report(o), True)
check("end retry: report B", f"B {M2}: all 3 points" in report(o), True)
check("end retry: 2 of 2 slots", "ALL SLOTS DONE -- 2 of 2 slots produced pedestals" in o, True)

# 2. serial: the gate fails every time: three tries, then dropped
r = runner("K7", 7, "10.0.1.28", "e2", moduleIDA=M1, MMTS_DRYRUN_FAIL="A:GATE@*")
o = r.communicate(timeout=300)[0]
check("end retry fails: three gate attempts", o.count("A: bring-up and gate"), 3)
check("end retry fails: dropped after the end-of-lane retry",
      f"A {M1}: DROPPED after the end-of-lane retry: gate: bring-up failed" in report(o), True)
check("end retry fails: exit 1 (no pedestals)", r.returncode, 1)

# 3. endRETRY=0: off
r = runner("K7", 7, "10.0.1.28", "e3", moduleIDA=M1, MMTS_DRYRUN_FAIL="A:GATE@*", endRETRY="0")
o = r.communicate(timeout=300)[0]
check("endRETRY=0: two gate attempts", o.count("A: bring-up and gate"), 2)
check("endRETRY=0: no end-of-lane retry", "END-OF-LANE" in o, False)
check("endRETRY=0: dropped after one retry", f"A {M1}: DROPPED after one retry" in report(o), True)

# 4. serial bias drop at BV300: no pedestals there, no immediate retry, end retry with leak check
r = runner("K7", 7, "10.0.1.28", "e4", moduleIDA=M1, MMTS_DRYRUN_COMPLIANCE="BV300@1")
o = r.communicate(timeout=300)[0]
check("bias drop: exit 0", r.returncode, 0)
check("bias drop: announced", "A: BIAS DROPPED at 300 V" in o, True)
iEnd = pos(o, "END-OF-LANE RETRY for A")
check("bias drop: no BV300 pedestals before the end retry", "A: pedestals 1..1 at BV300_trimmed" in o[:iEnd], False)
check("bias drop: no immediate retry", "A: NO IMMEDIATE RETRY: the bias dropped" in o and "(RETRY)" not in o, True)
check("bias drop: the end retry checks the leakage", "leakage check on for this retry" in o[iEnd:], True)
check("bias drop: the end retry trims no more", o.count('"$MM/trim_run.sh"'), 1)
check("bias drop: the end retry brings up again for the trimmed config",
      "A: fresh bring-up at 0 V for the trimmed config" in o[iEnd:], True)
check("bias drop: the end retry takes BV300 and BV300_2",
      o[iEnd:].count("A: pedestals 1..1 at BV300_trimmed") == 1 and "A: pedestals 1..1 at BV300_2_trimmed" in o[iEnd:], True)
check("bias drop: the end retry does not take BV0 again", o.count("A: pedestals 1..1 at BV0_trimmed"), 1)
check("bias drop: report", f"A {M1}: all 3 points, on the end-of-lane retry (first try: the bias dropped at 300 V" in report(o), True)

# 5. the immediate retry of a trimmed slot brings up again at 0 V before its pedestals
r = runner("K7", 7, "10.0.1.28", "e5", moduleIDA=M1, MMTS_DRYRUN_FAIL="A:BV300_trimmed@1")
o = r.communicate(timeout=300)[0]
iR = pos(o, "A: bring-up and gate (RETRY)")
iUp = pos(o, "A: fresh bring-up at 0 V for the trimmed config", iR)
check("trim fix: bring-up for the trimmed config after the retry gate", iR < iUp, True)
check("trim fix: before the HV and the retry's pedestals",
      iUp < pos(o, "A: pedestals 1..1 at BV300_trimmed", iR) and iUp < pos(o, "HV on, compliance", iR), True)
check("trim fix: the first try has no extra bring-up", "fresh bring-up at 0 V for the trimmed config" in o[:iR], False)
check("trim fix: all points on the retry", f"A {M1}: all 3 points, on the retry" in report(o), True)
r = runner("K7", 7, "10.0.1.28", "e5b", moduleIDA=M1, MMTS_DRYRUN_FAIL="A:BV300_trimmed@1,A:REUP@2")
o = r.communicate(timeout=300)[0]
check("trim fix: its failure counts as a failed gate, end retry takes it",
      "A: the bring-up for the trimmed config failed" in o and f"A {M1}: all 3 points, on the end-of-lane retry" in report(o), True)

# 6. parallel: both shelves' bias drops at BV300; their end retries share one round with the check
r2 = runner("K2", 2, "10.0.1.21", "e6", hvParallel="1", moduleIDA=M1, MMTS_DRYRUN_COMPLIANCE="BV300@1")
r3 = runner("K3", 3, "10.0.1.22", "e6", hvParallel="1", moduleIDA=M2, MMTS_DRYRUN_COMPLIANCE="BV300@1")
o2 = r2.communicate(timeout=600)[0]
o3 = r3.communicate(timeout=600)[0]
check("parallel drop: exit 0 both", (r2.returncode, r3.returncode), (0, 0))
check("parallel drop: the leader stops the round", "A: BIAS DROPPED at 300 V" in o2 and "the round stops here" in o2, True)
check("parallel drop: the follower sees the drop", "A: BIAS DROPPED at 300 V" in o3, True)
check("parallel drop: no follower pedestals at the dropped point",
      "A: pedestals 1..1 at BV300_trimmed" in o3[:pos(o3, "END-OF-LANE RETRY")], False)
rounds = [l for l in (o2 + o3).splitlines() if "biased together" in l and "checked alone first" in l]
check("parallel drop: an end-retry round with the leakage check", len(rounds) > 0, True)
check("parallel drop: both shelves in it (one slot each)",
      bool(rounds) and all(re.search(r"K2 \(relay \d+\) K3 \(relay \d+\)", l) for l in rounds), True)
check("parallel drop: the leader checks each module alone",
      "leakage check of K3" in o2[pos(o2, "END-OF-LANE RETRY"):], True)
check("parallel drop: the check round's sum budget is 90% of the compliance (2250 uA)",
      "budget 2250 uA" in o2[pos(o2, "END-OF-LANE RETRY"):], True)
check("parallel drop: both complete on the end retry",
      f"A {M1}: all 3 points, on the end-of-lane retry" in report(o2) and
      f"A {M2}: all 3 points, on the end-of-lane retry" in report(o3), True)

# 7. parallel: K3 retries A then B in series; K2's A shares a round with one of them
r2 = runner("K2", 2, "10.0.1.21", "e7", hvParallel="1", moduleIDA=M1, MMTS_DRYRUN_FAIL="A:GATE@1,A:GATE@2")
r3 = runner("K3", 3, "10.0.1.22", "e7", hvParallel="1", moduleIDA=M2, moduleIDB=M3,
            MMTS_DRYRUN_FAIL="A:GATE@1,A:GATE@2,B:GATE@1,B:GATE@2")
o2 = r2.communicate(timeout=600)[0]
o3 = r3.communicate(timeout=600)[0]
check("parallel series: exit 0 both", (r2.returncode, r3.returncode), (0, 0))
iA, iB = pos(o3, "A: END-OF-LANE RETRY"), pos(o3, "B: END-OF-LANE RETRY")
check("parallel series: K3 retries A, then B", 0 < iA < iB, True)
check("parallel series: B waits until A's scan is done", pos(o3, "A: bias scan done", iA) < iB, True)
shared = [l for l in o3.splitlines() if "biased together" in l and "K2" in l and "K3" in l]
check("parallel series: K2's retry shares a round with K3's", len(shared) >= 1, True)
check("parallel series: every slot recovered",
      f"A {M1}: all 3 points, on the end-of-lane retry" in report(o2) and
      f"A {M2}: all 3 points, on the end-of-lane retry" in report(o3) and
      f"B {M3}: all 3 points, on the end-of-lane retry" in report(o3), True)

print("ALL PASS" if fails == 0 else f"{fails} FAILED")
sys.exit(1 if fails else 0)
