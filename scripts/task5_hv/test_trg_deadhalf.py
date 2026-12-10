#!/usr/bin/env python3
"""Dead-half trigger link, dry run: the slot report names a dropped link
(MMTS_DRYRUN_TRG_DROPPED), a retry runs the pending dead-half check after the gate,
and a slot without a dropped link reports as before."""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
os.chdir(ROOT)
fails = 0


def check(what, got, want):
    global fails
    ok = got == want
    print(("PASS " if ok else "FAIL ") + what + ("" if ok else f": got {got!r} want {want!r}"))
    fails += not ok


tmp = tempfile.mkdtemp()


def run(**kw):
    env = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "s.lock"),
               MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "v.lock"),
               MMTS_DRYRUN="1", MMTS_HV_PARALLEL_DIR=os.path.join(tmp, "p"), MMTS_LANE="K7", MMTS_HV_ROW="7",
               MMTS_KRIA_IP="10.0.1.28", useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="0,300",
               nRUNS="1", label="ped", skipPROBE="1", runTAG="K7_trg", bringupTRIES="2", maxLEAK="1000",
               leakCHECK="0", moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.run(["bash", os.path.join(HERE, "run_slots_hv.sh")], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600).stdout


rep = lambda o: o.split("SLOT REPORT:")[-1] if "SLOT REPORT:" in o else ""

o = run(moduleIDB="320MLF3TDSB0092", MMTS_DRYRUN_TRG_DROPPED="B:link8 chip 2 half 1 dead")
check("report names the dropped link", "TRIGGER LINK DROPPED: link8 chip 2 half 1 dead" in rep(o), True)

o = run(moduleIDA="320MLF3TDSB0022")
check("no note without a dropped link", "TRIGGER LINK DROPPED" in rep(o), False)

o = run(moduleIDA="320MLF3TDSB0022", MMTS_DRYRUN_FAIL="A:BV300@1")
check("retry runs the pending dead-half check", "trg_diag.sh\" --pending A" in o or "trg_diag.sh --pending A" in o, True)
first = o.find("trg_diag.sh")
check("no dead-half check before the retry", first > o.find("BV300") if first >= 0 else False, True)

o = run(moduleIDB="320MLF3TDSB0092", moduleIDC="320MLF3TDSB0078",
        MMTS_DEADHALF_FIXTURE="320MLF3TDSB0092=2.1;320MLF3TDSB0078=")
check("database line for the dead half", "DEADHALF B database: chip 2 half 1 dead (the fixture)" in o, True)
check("database line for a healthy module", "DEADHALF C database: none (the fixture)" in o, True)
check("database line before any hardware", o.find("DEADHALF B database") < o.find("B: params"), True)
# known dead in the database: the chip's trigger links are dropped before the first bring-up
pre = o.find("DEADHALF B trigger [dry-run] links of chip 2 half 1 dropped from the start")
check("database dead half: dropped from the start", pre >= 0, True)
check("database dead half: after the registry, before the bring-up",
      o.find("registering boards") < pre < o.find("B: bring-up"), True)
check("healthy module: nothing dropped from the start", "DEADHALF C trigger" in o, False)

# the page: lanes.py folds the DEADHALF lines into the slot, a Run clears them
sys.path.insert(0, os.path.join(ROOT, "flask_apps"))
import lanes
L = lanes.Lane("T1", kria="1.2.3.4", port=6199, root=tmp)
for line in ["DEADHALF B database: chip 2 half 1 dead (single-stand pedestal 2026-12-01)",
             "########## B: params LD Full",
             "DEADHALF B this run: chip 2 half 1 dead (run_x)",
             "      DEADHALF B trigger link8 dropped: chip 2 half 1 dead",
             "DEADHALF C this run: none"]:
    L.parse_progress(line, None)
check("page: database", L.slots["B"]["deadhalf"].get("db"), "chip 2 half 1 dead (single-stand pedestal 2026-12-01)")
check("page: this run", L.slots["B"]["deadhalf"].get("run"), "chip 2 half 1 dead (run_x)")
check("page: dropped link", L.slots["B"]["deadhalf"].get("trg"), "trigger link8 dropped: chip 2 half 1 dead")
check("page: healthy slot", L.slots["C"]["deadhalf"], {"run": "none"})
check("page: banner state kept", L.slots["B"]["state"], "starting")
L.parse_progress("DEADHALF B trigger link8,link9,link10,link11 dropped from the start: chip 2 half 1 dead "
                 "(database, no check needed)", None)
check("page: dropped from the start", L.slots["B"]["deadhalf"].get("trg"),
      "trigger link8,link9,link10,link11 dropped from the start: chip 2 half 1 dead (database, no check needed)")

print("trg deadhalf:", fails, "failures")
sys.exit(1 if fails else 0)
