#!/usr/bin/env python3
"""Trigger links in the pedestals (ped_trg_keep / pedTRGKEEP), dry run (MMTS_DRYRUN=1).

  - default 2: every pedestal runs with PED_TRG_KEEP=2, and the lane says so
  - pedTRGKEEP=0: every trigger link
  - a bad value stops the lane before anything runs
  (ped_run.sh's own choice of links needs the hardware: tested offline on a real gate scan)

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_ped_trg_keep.py   (default: the one next to it)
"""
import os, re, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.environ.get('RUN_SLOTS', os.path.join(HERE, 'run_slots_hv.sh'))
os.chdir(ROOT)
fails = 0
M1 = '320MLF3TDSB0022'


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")
for k in ("endRETRY", "immRETRY", "ivGATE", "trimREUP", "pedTRGKEEP", "MMTS_DRYRUN_FAIL",
          "MMTS_DRYRUN_COMPLIANCE", "MMTS_DRYRUN_TRIMREFUSED"):
    BASE.pop(k, None)


def run(par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE="K7", MMTS_HV_ROW="7",
               MMTS_KRIA_IP="10.0.1.28", useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="1,10,300",
               nRUNS="1", label="ped", skipPROBE="1", runTAG="K7_test", bringupTRIES="2", maxLEAK="1000",
               leakCHECK="0", ivGATE="0", trimPEDS="1", moduleIDA=M1, moduleIDB="", moduleIDC="")
    env.update(kw)
    r = subprocess.run(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       timeout=300)
    return r, r.stdout


def keeps(o):
    return sorted(set(re.findall(r"PED_TRG_KEEP=(\S+)", o)))


r, o = run("k1")
check("default: exit 0", r.returncode, 0)
check("default: every pedestal with PED_TRG_KEEP=2", keeps(o), ["2"])
check("default: said", "pedestals list the 2 widest-window trigger link(s)" in o, True)
check("default: all points", f"A {M1}: all 3 points" in o, True)

r, o = run("k2", pedTRGKEEP="0")
check("pedTRGKEEP=0: exit 0", r.returncode, 0)
check("pedTRGKEEP=0: every pedestal with 0", keeps(o), ["0"])
check("pedTRGKEEP=0: said", "every trigger link (ped_trg_keep=0)" in o, True)

r, o = run("k3", pedTRGKEEP="two")
check("bad value: exit 2", r.returncode, 2)
check("bad value: said", "ped_trg_keep must be a whole number" in o, True)

print(f"\n{'ALL PASS' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
