#!/usr/bin/env python3
"""Leakage current estimate in the HV runner, dry run (MMTS_DRYRUN=1).

MMTS_ILEAK_FIXTURE gives each module's I(500 V) from its IV (ileak_decide.py), no database;
MMTS_DRYRUN_FAIL="A:ILEAK@1" fails slot A's estimate; MMTS_DRYRUN_ILEAK_S makes it slow.

  - at 500 V, after that point's pedestals, for a module at >= 2 uA: the estimate, then the upload
  - below 2 uA: "not needed"; ileakESTIMATE=0: nothing at all; no 500 V point: nothing
  - a failed estimate is reported and not uploaded, and does not fail the slot
  - parallel: the leader and the followers estimate at 500 V while the leader holds the bias
    (a follower's slow estimate finds the round still open)

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_ileak.py   (default: the one next to it)
"""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.environ.get('RUN_SLOTS', os.path.join(HERE, 'run_slots_hv.sh'))
os.chdir(ROOT)
fails = 0
M1, M2 = '320MLF3TDSB0022', '320MLF3TDSB0023'


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")
for k in ("endRETRY", "ivGATE", "ileakESTIMATE", "MMTS_DRYRUN_FAIL", "MMTS_DRYRUN_COMPLIANCE",
          "MMTS_ILEAK_FIXTURE", "MMTS_DRYRUN_ILEAK_S"):
    BASE.pop(k, None)


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="0,300,500", nRUNS="1",
               label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000", leakCHECK="0",
               ivGATE="0", temperature="20", humidity="10", moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def run(*a, **kw):
    r = runner(*a, **kw)
    return r, r.communicate(timeout=300)[0]


def ireport(out):
    return out.split("LEAKAGE ESTIMATE REPORT:")[-1] if "LEAKAGE ESTIMATE REPORT:" in out else ""


# 1. serial, a leaky module: the estimate after the 500 V pedestals, then the upload
r, o = run("K7", 7, "10.0.1.28", "i1", moduleIDA=M1, MMTS_ILEAK_FIXTURE=f"{M1}=80")
check("serial: exit 0", r.returncode, 0)
iP, iE = o.find("A: pedestals 1..1 at BV500_trimmed"), o.find("A: LEAKAGE ESTIMATE at 500 V")
check("serial: estimate after the 500 V pedestals", 0 < iP < iE, True)
check("serial: says why", "I(500 V) 80 uA from the fixture" in o, True)
check("serial: run name tag", "[dry-run] ileak_run.sh A MuxA_ped_ileak tag BV500_RH10_T20_trimmed" in o, True)
iU = o.find("[dry-run] leakage estimate upload:")
check("serial: uploaded after the estimate, before the scan ends", iE < iU < o.find("A: bias scan done"), True)
# a dry run's Keithley gives no reading: no current is passed (a real serial reading is the module's own)
check("serial: no current passed without a Keithley reading", "--leak-ua" in o[iU:iU + 400], False)
check("serial: no estimate at 0 or 300 V", o.count("LEAKAGE ESTIMATE at"), 1)
check("serial: report", f"A {M1}: ok" in ireport(o), True)
check("serial: slot report unchanged", f"A {M1}: all 3 points" in o, True)

# 2. a module below 2 uA: not needed
r, o = run("K7", 7, "10.0.1.28", "i2", moduleIDA=M1, MMTS_ILEAK_FIXTURE=f"{M1}=0.3")
check("low current: not needed", "A: leakage estimate not needed: I(500 V) 0.3 uA" in o, True)
check("low current: no scan", "ileak_run.sh" in o, False)
check("low current: report", f"A {M1}: not needed" in ireport(o), True)

# 3. the box unticked: nothing
r, o = run("K7", 7, "10.0.1.28", "i3", moduleIDA=M1, MMTS_ILEAK_FIXTURE=f"{M1}=80", ileakESTIMATE="0")
check("unticked: nothing", "LEAKAGE ESTIMATE" in o or "leakage estimate" in o, False)
check("unticked: exit 0", r.returncode, 0)

# 4. no 500 V point: nothing
r, o = run("K7", 7, "10.0.1.28", "i4", moduleIDA=M1, MMTS_ILEAK_FIXTURE=f"{M1}=80", biasVOLTS="0,300,300")
check("no 500 V: nothing", "LEAKAGE ESTIMATE at" in o, False)

# 5. the estimate fails: reported, not uploaded, slot fine
r, o = run("K7", 7, "10.0.1.28", "i5", moduleIDA=M1, MMTS_ILEAK_FIXTURE=f"{M1}=80", MMTS_DRYRUN_FAIL="A:ILEAK@1")
check("failed: announced", "A: LEAKAGE ESTIMATE FAILED: injected (dry run) -- nothing uploaded" in o, True)
check("failed: no upload", "leakage estimate upload" in o, False)
check("failed: no retry of the slot", "(RETRY)" in o, False)
check("failed: slot still complete", f"A {M1}: all 3 points" in o and r.returncode == 0, True)
check("failed: report", f"A {M1}: failed: injected (dry run)" in ireport(o), True)

# 6. no fixture in a dry run: the decision has no database and says skip
r, o = run("K7", 7, "10.0.1.28", "i6", moduleIDA=M1)
check("dry run without fixture: not needed (no database)", "leakage estimate not needed: dry run: no database" in o, True)

# 7. two slots: each decides for itself
r, o = run("K7", 7, "10.0.1.28", "i7", moduleIDA=M1, moduleIDB=M2, MMTS_ILEAK_FIXTURE=f"{M1}=80,{M2}=0.2")
check("two slots: A estimated, B not", f"A {M1}: ok" in ireport(o) and f"B {M2}: not needed" in ireport(o), True)

# 8. parallel: leader K2 and follower K3 both estimate at 500 V; the follower's slow estimate
#    finds the round still open (the leader holds 500 V for it)
r2 = runner("K2", 2, "10.0.1.21", "i8", hvParallel="1", moduleIDA=M1, MMTS_ILEAK_FIXTURE=f"{M1}=80,{M2}=80")
r3 = runner("K3", 3, "10.0.1.22", "i8", hvParallel="1", moduleIDA=M2, MMTS_ILEAK_FIXTURE=f"{M1}=80,{M2}=80",
            MMTS_DRYRUN_ILEAK_S="3")
o2 = r2.communicate(timeout=600)[0]
o3 = r3.communicate(timeout=600)[0]
check("parallel: exit 0 both", (r2.returncode, r3.returncode), (0, 0))
lead, foll = (o2, o3) if "biased together" in o2 and "leader K2" in o2 else (o3, o2)
check("parallel: both estimate", "A: leakage estimate done" in o2 and "A: leakage estimate done" in o3, True)
check("parallel: the follower's estimate is not cut by the round's end",
      "round ended during the leakage estimate" in o3, False)
check("parallel: follower estimates after its 500 V pedestals",
      0 < o3.find("A: pedestals 1..1 at BV500_trimmed") < o3.find("A: LEAKAGE ESTIMATE at 500 V"), True)
check("parallel: no per-module current stored (the reading is the round's total)",
      "--leak-ua" in o2[o2.find("leakage estimate upload"):] or "--leak-ua" in o3[o3.find("leakage estimate upload"):], False)
check("parallel: reports", f"A {M1}: ok" in ireport(o2) and f"A {M2}: ok" in ireport(o3), True)

print("ALL PASS" if fails == 0 else f"{fails} FAILED")
sys.exit(1 if fails else 0)
