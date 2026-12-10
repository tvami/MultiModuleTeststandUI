#!/usr/bin/env python3
"""The fresh bring-up after the trim (trim_rebringup / trimREUP), dry run (MMTS_DRYRUN=1).

  - failed (default): a good trim, with or without refused starts, has no fresh bring-up before
    the first pedestal at <= 10 V; the low-bias pedestals still may bring up on a failure
    (PED_RETRY_BRINGUP=1)
  - refused: a good trim with refused starts brings up again; one with none does not
  - always: every trim brings up again (the behaviour before 2026-12-09)
  - a failed trim always brings up again (the retrim path does its own bring-up first)
  - a bad value stops the lane before anything runs
  - parallel: the setting applies per lane, in step with the round

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_trim_rebringup.py   (default: the one next to it)
"""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.environ.get('RUN_SLOTS', os.path.join(HERE, 'run_slots_hv.sh'))
os.chdir(ROOT)
fails = 0
M1, M2 = '320MLF3TDSB0022', '320MLF3TDSB0023'
FRESH = "---- fresh bring-up before these pedestals"


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")
for k in ("endRETRY", "immRETRY", "ivGATE", "trimREUP", "MMTS_DRYRUN_FAIL", "MMTS_DRYRUN_COMPLIANCE",
          "MMTS_DRYRUN_TRIMREFUSED"):
    BASE.pop(k, None)


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="1,10,300", nRUNS="1",
               label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000", leakCHECK="0",
               ivGATE="0", trimPEDS="1", moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def run(par, **kw):
    r = runner("K7", 7, "10.0.1.28", par, moduleIDA=M1, **kw)
    return r, r.communicate(timeout=300)[0]


def ped_env(o, tag):
    """PED_BRINGUP_FIRST / PED_RETRY_BRINGUP of the pedestals at TAG (e.g. BV1_trimmed)."""
    i = o.find(f"A: pedestals 1..1 at {tag}")
    j = o.find("export PED_BRINGUP_FIRST=", i)
    if i < 0 or j < 0:
        return None
    return " ".join(w for w in o[j:o.find("\n", j)].replace("export ", "").split()
                    if w.startswith(("PED_BRINGUP_FIRST=", "PED_RETRY_BRINGUP=")))


# 1. default (failed), no refused starts
r, o = run("t1")
check("default: exit 0", r.returncode, 0)
check("default: NO REBRINGUP said", "A: NO REBRINGUP after the trim (trim_rebringup=failed, 0 refused starts" in o, True)
check("default: no fresh bring-up line", FRESH in o, False)
check("default: 1 V pedestal: no bring-up first, retry bring-up on", ped_env(o, "BV1_trimmed"),
      "PED_BRINGUP_FIRST=0 PED_RETRY_BRINGUP=1")
check("default: 10 V pedestal the same", ped_env(o, "BV10_trimmed"), "PED_BRINGUP_FIRST=0 PED_RETRY_BRINGUP=1")
check("default: 300 V pedestal: no bring-up at all", ped_env(o, "BV300_trimmed"), "PED_BRINGUP_FIRST=0 PED_RETRY_BRINGUP=0")
check("default: all points", f"A {M1}: all 3 points" in o, True)

# 2. default with refused starts: still none
r, o = run("t2", MMTS_DRYRUN_TRIMREFUSED="3")
check("default, 3 refused: NO REBRINGUP", "A: NO REBRINGUP after the trim (trim_rebringup=failed, 3 refused starts" in o, True)
check("default, 3 refused: no fresh bring-up", FRESH in o, False)

# 3. refused, with refused starts: bring up at 1 V
r, o = run("t3", MMTS_DRYRUN_TRIMREFUSED="3", trimREUP="refused")
check("refused, 3: REBRINGUP said", "A: REBRINGUP after the trim" in o and "trim_rebringup=refused, 3 refused starts" in o, True)
check("refused, 3: fresh bring-up at 1 V", ped_env(o, "BV1_trimmed"), "PED_BRINGUP_FIRST=1 PED_RETRY_BRINGUP=1")
check("refused, 3: only once", ped_env(o, "BV10_trimmed"), "PED_BRINGUP_FIRST=0 PED_RETRY_BRINGUP=1")
check("refused, 3: one fresh line", o.count(FRESH), 1)

# 4. refused, none refused: no bring-up
r, o = run("t4", trimREUP="refused")
check("refused, 0: NO REBRINGUP", "A: NO REBRINGUP after the trim (trim_rebringup=refused, 0 refused starts" in o, True)
check("refused, 0: no fresh bring-up", FRESH in o, False)

# 5. always (from the config key's env override): the old way
r, o = run("t5", trimREUP="always")
check("always: REBRINGUP", "A: REBRINGUP after the trim" in o, True)
check("always: fresh bring-up at 1 V", ped_env(o, "BV1_trimmed"), "PED_BRINGUP_FIRST=1 PED_RETRY_BRINGUP=1")

# 6. a failed trim: the retrim brings up, and the low-bias pedestal after it too
r, o = run("t6", MMTS_DRYRUN_FAIL="A:TRIM@*")
check("failed trim: TRIMMING FAILED said", "A: TRIMMING FAILED" in o, True)
check("failed trim: no NO REBRINGUP line", "NO REBRINGUP" in o, False)
check("failed trim: fresh bring-up before the 1 V pedestal", ped_env(o, "BV1") is not None and
      ped_env(o, "BV1").startswith("PED_BRINGUP_FIRST=1"), True)

# 7. a bad value
r, o = run("t7", trimREUP="sometimes")
check("bad value: exit 2", r.returncode, 2)
check("bad value: said", "trim_rebringup must be failed, refused or always" in o, True)

# 8. parallel: two shelves, one with refused starts and trimREUP=refused, one default
r2 = runner("K2", 2, "10.0.1.21", "t8", hvParallel="1", moduleIDA=M1, MMTS_DRYRUN_TRIMREFUSED="2", trimREUP="refused")
r3 = runner("K3", 3, "10.0.1.22", "t8", hvParallel="1", moduleIDA=M2)
o2 = r2.communicate(timeout=600)[0]
o3 = r3.communicate(timeout=600)[0]
check("parallel: exit 0 both", (r2.returncode, r3.returncode), (0, 0))
check("parallel: K2 brings up at 1 V", ped_env(o2, "BV1_trimmed"), "PED_BRINGUP_FIRST=1 PED_RETRY_BRINGUP=1")
check("parallel: K3 does not", ped_env(o3, "BV1_trimmed"), "PED_BRINGUP_FIRST=0 PED_RETRY_BRINGUP=1")
check("parallel: all points both", f"A {M1}: all 3 points" in o2 and f"A {M2}: all 3 points" in o3, True)

print(f"\n{'ALL PASS' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
