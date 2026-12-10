#!/usr/bin/env python3
"""IV grade check before pedestals, dry run (MMTS_DRYRUN=1; MMTS_IV_GATE_FIXTURE gives the grades).

  - a module graded F is pulled: no bring-up, no HV, listed first in the slot report
  - the other slots of the lane run as usual
  - every module pulled: the lane says so and ends with exit 0, nothing touched
  - ivGATE=0 turns the check off
  - a dry run without a fixture never asks the database and pulls nothing
  - parallel: a lane whose module is pulled never joins, the other lane does not wait for it

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_iv_grade_gate.py   (default: the one next to it)
"""
import os, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.environ.get('RUN_SLOTS', os.path.join(HERE, 'run_slots_hv.sh'))
os.chdir(ROOT)
fails = 0
GOOD, BAD = '320MLF3TDSB0022', '320MLF3TDSB0056'


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")
BASE.pop("ivGATE", None)


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="0,300", nRUNS="1",
               label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000", leakCHECK="0",
               moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def report(out):
    return out.split("SLOT REPORT:")[-1] if "SLOT REPORT:" in out else ""


# 1. slot B graded F is pulled, slot A runs
r = runner("K7", 7, "10.0.1.28", "p1", moduleIDA=GOOD, moduleIDB=BAD, MMTS_IV_GATE_FIXTURE=f"{BAD}=F,{GOOD}=A")
o = r.communicate(timeout=300)[0]
check("pull: exit 0", r.returncode, 0)
check("pull: B announced as pulled", f"B: {BAD} PULLED from pedestal testing: IV grade F" in o, True)
check("pull: B is never brought up", "B: bring-up and gate" in o, False)
check("pull: B never gets pedestals", "B: pedestals" in o, False)
check("pull: A is checked and runs", f"IV grade check: slot A {GOOD}: IV grade A" in o and "A: bring-up and gate" in o, True)
check("pull: A gets its pedestals", "A: pedestals 1..1 at BV300" in o, True)
check("pull: B listed in the slot report", f"B {BAD}: PULLED before the run, IV grade F" in report(o), True)
check("pull: A listed in the slot report", f"A {GOOD}: all" in report(o), True)

# 2. every module pulled: nothing touched, exit 0
r = runner("K7", 7, "10.0.1.28", "p2", moduleIDA=BAD, MMTS_IV_GATE_FIXTURE=f"{BAD}=F")
o = r.communicate(timeout=300)[0]
check("all pulled: exit 0", r.returncode, 0)
check("all pulled: says nothing to run", "every module of this lane was pulled by the IV grade check" in o, True)
check("all pulled: no bring-up, no HV", "bring-up and gate" in o or "HV on, compliance" in o or "on_client" in o, False)
check("all pulled: slot report", f"A {BAD}: PULLED before the run" in report(o), True)

# 3. ivGATE=0: the F module runs
r = runner("K7", 7, "10.0.1.28", "p3", moduleIDA=BAD, ivGATE="0", MMTS_IV_GATE_FIXTURE=f"{BAD}=F")
o = r.communicate(timeout=300)[0]
check("ivGATE=0: exit 0", r.returncode, 0)
check("ivGATE=0: no check", "IV grade check" in o or "PULLED" in o, False)
check("ivGATE=0: the module runs", "A: bring-up and gate" in o, True)

# 4. dry run, no fixture: no database, nothing pulled
r = runner("K7", 7, "10.0.1.28", "p4", moduleIDA=BAD)
o = r.communicate(timeout=300)[0]
check("no fixture: exit 0", r.returncode, 0)
check("no fixture: runs as usual", f"IV grade check: slot A {BAD}: dry run: no database -- runs as usual" in o, True)
check("no fixture: the module runs", "A: bring-up and gate" in o, True)

# 5. parallel: lane K2's module is pulled; lane K3 runs alone without waiting for K2
t0 = time.time()
r2 = runner("K2", 2, "10.0.1.21", "p5", hvParallel="1", moduleIDA=BAD, MMTS_IV_GATE_FIXTURE=f"{BAD}=F")
r3 = runner("K3", 3, "10.0.1.22", "p5", hvParallel="1", moduleIDA=GOOD, MMTS_IV_GATE_FIXTURE=f"{BAD}=F")
o2 = r2.communicate(timeout=600)[0]
o3 = r3.communicate(timeout=600)[0]
dt = time.time() - t0
check("parallel: pulled lane exit 0", r2.returncode, 0)
check("parallel: pulled lane never joins", "par join" in o2 or "biased together" in o2, False)
check("parallel: other lane exit 0", r3.returncode, 0)
check("parallel: other lane gets its pedestals", "A: pedestals 1..1 at BV300" in o3, True)
check("parallel: K2 is not in K3's round", "K2" in "".join(l for l in o3.splitlines() if "biased together" in l), False)
check("parallel: no wait for the pulled lane (well under the 300 s parallel wait)", dt < 240, True)

# 6. the latest IV decides (2026-12-10): the gate alone, from the fixtures
GATE = os.path.join(HERE, "iv_grade_gate.py")


def gate(serials, grades=None, ivs=None):
    env = dict(os.environ)
    env.pop("MMTS_IV_GATE_FIXTURE", None); env.pop("MMTS_IV_GATE_IV_FIXTURE", None)
    if grades is not None: env["MMTS_IV_GATE_FIXTURE"] = grades
    if ivs is not None: env["MMTS_IV_GATE_IV_FIXTURE"] = ivs
    o = subprocess.run([sys.executable, GATE, "--conf", "data/mmts_configurations.yaml"] + serials,
                       env=env, capture_output=True, text=True).stdout
    return {l.split("\t")[0]: l.split("\t")[1:] for l in o.splitlines() if "\t" in l}


S1, S2, S3, S4, S5 = "320ML53TDSB0083", "320ML53TDSB0089", "320MLF3TDSB0056", "320MLF3TDSB0022", "320ML53TDSB9999"
g = gate([S1, S2, S3, S4, S5], grades=f"{S1}=A,{S2}=B,{S3}=F,{S4}=F", ivs=f"{S1}=275,{S2}=ok,{S4}=ok,{S5}=500")
check("last IV: grade A but the latest IV hits 1 mA at 275 V -> PULL", g[S1][0], "PULL")
check("last IV: the reason names the voltage", "latest IV hits the 1 mA limit at 275 V (before 500 V)" in g[S1][1], True)
check("last IV: grade B, latest IV under 1 mA -> OK", g[S2][0], "OK")
check("last IV: grade F, no IV -> PULL", g[S3][0], "PULL")
check("last IV: grade F superseded by a newer clean IV -> OK", g[S4][0], "OK")
check("last IV: the superseded F is said", "superseded by a newer IV" in g[S4][1], True)
check("last IV: no grade, latest IV hits at 500 V (at or before 500 V) -> PULL", g[S5][0], "PULL")
g = gate([S1], ivs=f"{S1}=ok")
check("last IV: no grade, clean IV -> OK", g[S1][0], "OK")

# 7. the lane: a grade-A module whose latest IV hits the limit is pulled, the other runs
r = runner("K7", 7, "10.0.1.28", "p6", moduleIDA=GOOD, moduleIDB=BAD,
           MMTS_IV_GATE_FIXTURE=f"{BAD}=A,{GOOD}=A", MMTS_IV_GATE_IV_FIXTURE=f"{BAD}=250,{GOOD}=ok")
o = r.communicate(timeout=300)[0]
check("last IV lane: exit 0", r.returncode, 0)
check("last IV lane: B pulled on its latest IV",
      f"B: {BAD} PULLED from pedestal testing: latest IV hits the 1 mA limit at 250 V" in o, True)
check("last IV lane: B never brought up", "B: bring-up and gate" in o, False)
check("last IV lane: A runs", "A: pedestals 1..1 at BV300" in o, True)
check("last IV lane: B in the slot report", f"B {BAD}: PULLED before the run, latest IV hits" in report(o), True)

print("ALL PASS" if fails == 0 else f"{fails} FAILED")
sys.exit(1 if fails else 0)
