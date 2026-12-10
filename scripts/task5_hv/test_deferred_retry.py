#!/usr/bin/env python3
"""Deferred retry (the default since 2026-12-08, immRETRY=0), dry run (MMTS_DRYRUN=1).

A failed slot does not retry right away: its lane goes on with its next slot in step with the
other shelves, and the slot's one retry comes at the end of the lane, in a round shared with
the other shelves' retries.

  - K2 and K4 fail A's trimmed 300 V pedestals, K3 has no failure; all have A and B
  - no immediate retry: "RETRY DEFERRED", B runs before A's retry, no "A: RETRY ("
  - the B round holds all three shelves (nobody fell a round behind)
  - K2's and K4's end-of-lane retries of A share one round
  - every slot ends with all its points; the report says "on the end-of-lane retry"
  - a gate failure (no round joined yet): the shelf goes on to B in round 1 and its A retry
    rides round 2 with the other shelves' B -- no round of its own
  - endRETRY=0 keeps the immediate retry (a failure still gets its one retry)

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_deferred_retry.py
"""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.environ.get('RUN_SLOTS', os.path.join(HERE, 'run_slots_hv.sh'))
os.chdir(ROOT)
fails = 0


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")
for k in ("endRETRY", "immRETRY", "ivGATE", "MMTS_DRYRUN_FAIL", "MMTS_DRYRUN_COMPLIANCE"):
    BASE.pop(k, None)


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, useHV="1", hvSwitch="vitrek", hvParallel="1", biasVOLTS="0,300,300", nRUNS="1",
               label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000", leakCHECK="0",
               ivGATE="0", moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def report(out):
    return out.split("SLOT REPORT:")[-1] if "SLOT REPORT:" in out else ""


def pos(text, frag, start=0):
    return text.find(frag, start)


M = {k: f'320MLF3TDSB00{n}' for k, n in (('2A', 22), ('2B', 23), ('3A', 24), ('3B', 25), ('4A', 26), ('4B', 27))}

# 1. three shelves, parallel; K2 and K4 fail on A mid-scan, K3 does not
r2 = runner("K2", 2, "10.0.1.21", "d1", moduleIDA=M['2A'], moduleIDB=M['2B'], MMTS_DRYRUN_FAIL="A:BV300_trimmed@1")
r3 = runner("K3", 3, "10.0.1.22", "d1", moduleIDA=M['3A'], moduleIDB=M['3B'])
r4 = runner("K4", 4, "10.0.1.23", "d1", moduleIDA=M['4A'], moduleIDB=M['4B'], MMTS_DRYRUN_FAIL="A:BV300_trimmed@1")
o2, o3, o4 = (r.communicate(timeout=900)[0] for r in (r2, r3, r4))
check("exit 0 all three", (r2.returncode, r3.returncode, r4.returncode), (0, 0, 0))
for name, o in (("K2", o2), ("K4", o4)):
    check(f"{name}: the retry is deferred", "A: RETRY DEFERRED to the end of the lane" in o, True)
    check(f"{name}: no immediate retry", "A: RETRY (" in o, False)
    iB, iE = pos(o, "B: bring-up and gate"), pos(o, "A: END-OF-LANE RETRY (")
    check(f"{name}: B runs before A's retry", 0 < iB < iE, True)
rounds = [l for l in (o2 + o3 + o4).splitlines() if "biased together" in l]
check("the B round holds all three shelves (in step)",
      any("K2" in l and "K3" in l and "K4" in l for l in rounds[1:]), True)
end2 = o2[pos(o2, "A: END-OF-LANE RETRY ("):]
end4 = o4[pos(o4, "A: END-OF-LANE RETRY ("):]
check("K2's and K4's retries share one round",
      any("K2" in l and "K4" in l and "K3" not in l for l in (end2 + end4).splitlines() if "biased together" in l), True)
check("K2: every slot complete", f"A {M['2A']}: all 3 points, on the end-of-lane retry" in report(o2)
      and f"B {M['2B']}: all 3 points" in report(o2), True)
check("K3: every slot complete", f"A {M['3A']}: all 3 points" in report(o3) and f"B {M['3B']}: all 3 points" in report(o3), True)
check("K4: every slot complete", f"A {M['4A']}: all 3 points, on the end-of-lane retry" in report(o4)
      and f"B {M['4B']}: all 3 points" in report(o4), True)

# 3. a gate failure before any round: the retry fills the next round, no lone round
g2 = runner("K2", 2, "10.0.1.21", "d3", moduleIDA=M['2A'], moduleIDB=M['2B'])
g4 = runner("K4", 4, "10.0.1.23", "d3", moduleIDA=M['4A'], moduleIDB=M['4B'], MMTS_DRYRUN_FAIL="A:GATE@1")
p2, p4 = (r.communicate(timeout=900)[0] for r in (g2, g4))
check("gate: exit 0 both", (g2.returncode, g4.returncode), (0, 0))
rr = [l for l in p4[pos(p4, "A: END-OF-LANE RETRY ("):].splitlines() if "biased together" in l]
check("gate: K4's A retry shares K2's B round", bool(rr) and "K2" in rr[0], True)
check("gate: every K4 slot complete", f"A {M['4A']}: all 3 points, on the end-of-lane retry" in report(p4)
      and f"B {M['4B']}: all 3 points" in report(p4), True)

# 2. endRETRY=0: the immediate retry stays (one shelf, serial)
r = runner("K7", 7, "10.0.1.28", "d2", hvParallel="0", moduleIDA=M['2A'], endRETRY="0", MMTS_DRYRUN_FAIL="A:GATE@1")
o = r.communicate(timeout=600)[0]
check("endRETRY=0: exit 0", r.returncode, 0)
check("endRETRY=0: immediate retry kept", "A: RETRY (" in o and "RETRY DEFERRED" not in o, True)
check("endRETRY=0: recovered on the retry", f"A {M['2A']}: all 3 points, on the retry" in report(o), True)

if fails:
    print(f"deferred retry: {fails} failures")
    sys.exit(1)
print("ALL PASS")
