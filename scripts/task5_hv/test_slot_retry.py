#!/usr/bin/env python3
"""One retry per failed slot, dry run (MMTS_DRYRUN=1, MMTS_DRYRUN_FAIL injects failures).

  - serial: a failed bias point is retried after the slot's scan, only the points still missing
  - parallel: the follower that failed waits for its round's HV off (released) before its retry
    bring-up; the leader's bias never drops for it; the retry joins a new round
  - a second failure drops the slot; the end of the log reports every slot
  - a failed gate is retried; the leader's own failure is retried after it finishes leading
"""
import os, re, subprocess, sys, tempfile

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
BASE = dict(os.environ, MMTS_HV_PARALLEL_POLL="0.1", MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
            MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
            MMTS_DRYRUN="1")


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, immRETRY="1", useHV="1", hvSwitch="vitrek", hvParallel="1", biasVOLTS="0,300,300", nRUNS="1",
               label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000", leakCHECK="0",
               moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", os.path.join(HERE, "run_slots_hv.sh")], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def idx(text, frag, after=0):
    i = text.find(frag, after)
    return i


def report(out):
    return out.split("SLOT REPORT:")[-1] if "SLOT REPORT:" in out else ""


# 1. serial: trimmed BV300 fails on the first try; the retry takes BV300 and BV300_2, not BV0
r = runner("K7", 7, "10.0.1.28", "p1", hvParallel="0", moduleIDA="320MLF3TDSB0022", MMTS_DRYRUN_FAIL="A:BV300_trimmed@1")
o = r.communicate(timeout=300)[0]
check("serial: exit 0", r.returncode, 0)
check("serial: retry announced", "A: RETRY (320MLF3TDSB0022): the first try stopped: the pedestals at BV300_trimmed failed" in o, True)
check("serial: retry says what is left", "then: BV300 BV300_2" in o, True)
rt = o.find("A: bring-up and gate (RETRY)")
check("serial: HV off before the retry bring-up", 0 < o.rfind("HV off (ramp to 0", 0, rt), True)
check("serial: the retry does not take BV0 again", o.count("pedestals 1..1 at BV0_trimmed"), 1)
check("serial: the retry does not trim again", o.count('"$MM/trim_run.sh"'), 1)
check("serial: BV300_trimmed twice (fail, then retry)", o.count("A: pedestals 1..1 at BV300_trimmed"), 2)
check("serial: report: all points on the retry", "A 320MLF3TDSB0022: all 3 points, on the retry" in report(o), True)

# 2. serial: fails twice -> dropped, reported (end-of-lane retry off: test_end_retry.py has it on)
r = runner("K7", 7, "10.0.1.28", "p2", hvParallel="0", moduleIDA="320MLF3TDSB0022", MMTS_DRYRUN_FAIL="A:BV300_trimmed@*",
           endRETRY="0")
o = r.communicate(timeout=300)[0]
check("serial twice: report says DROPPED, 1 of 3, missing", bool(re.search(
    r"A 320MLF3TDSB0022: DROPPED after one retry: the pedestals at BV300_trimmed failed .*1 of 3 points; missing: BV300 BV300_2", report(o))), True)
check("serial twice: no third try", o.count("A: pedestals 1..1 at BV300_trimmed"), 2)

# 3. gate fails once: retried, then the full scan
r = runner("K7", 7, "10.0.1.28", "p3", hvParallel="0", moduleIDA="320MLF3TDSB0022", MMTS_DRYRUN_FAIL="A:GATE@1")
o = r.communicate(timeout=300)[0]
check("gate: retried and complete", "A 320MLF3TDSB0022: all 3 points, on the retry (first try: gate: bring-up failed)" in report(o), True)

# 4. parallel: K8 (follower) fails its reference pedestal; K7 leads, slots A and C
a7 = runner("K7", 7, "10.0.1.28", "p4", moduleIDA="320MLF3TDSB0022", moduleIDC="320MLF3TDSB0017")
a8 = runner("K8", 8, "10.0.1.44", "p4", moduleIDA="320MLF3TDSB0018", MMTS_DRYRUN_FAIL="A:BV300@1")
o7, o8 = a7.communicate(timeout=400)[0], a8.communicate(timeout=400)[0]
check("parallel: both exit 0", (a7.returncode, a8.returncode), (0, 0))
check("parallel: K7 leads round 1", "leader K7" in o8, True)
w = o8.find("A: waiting for round P.1 to finish its bias points")
g = o8.find("A: bring-up and gate (RETRY)")
check("parallel: K8 waits for round P.1's HV off, then the retry bring-up", 0 < w < g, True)
rel = os.path.join(tmp, "p4", "rounds", "P.1", "released.json")
check("parallel: round P.1 released by its leader", os.path.exists(rel), True)
# K7 never dropped its bias for K8: no low-bias retrim step, its module's points all taken in P.1
check("parallel: no bias drop for the retry in K7's round", "trim retry" in o7, False)
check("parallel: K7 slot A complete on the first try", "A 320MLF3TDSB0022: all 3 points" in report(o7)
      and "on the retry" not in report(o7).split("\n")[1], True)
check("parallel: K8 retry in a later round", bool(re.search(r"parallel bias round P\.[2-9]: biased together:.*K8", o8)), True)
check("parallel: K8 complete on the retry", "A 320MLF3TDSB0018: all 3 points, on the retry (first try: the untrimmed reference pedestal at 300 V failed)" in report(o8), True)
check("parallel: K8 trimmed on the retry", o8.count('"$MM/trim_run.sh"'), 1)

# 5. parallel: the LEADER's own module fails at BV300_trimmed once; it leads to the end, then retries
b7 = runner("K7", 7, "10.0.1.28", "p5", moduleIDA="320MLF3TDSB0022", MMTS_DRYRUN_FAIL="A:BV300_trimmed@1")
b8 = runner("K8", 8, "10.0.1.44", "p5", moduleIDA="320MLF3TDSB0018")
q7, q8 = b7.communicate(timeout=400)[0], b8.communicate(timeout=400)[0]
check("leader fails: both exit 0", (b7.returncode, b8.returncode), (0, 0))
check("leader fails: K8 complete, first try", "A 320MLF3TDSB0018: all 3 points" in report(q8) and "retry" not in report(q8), True)
i_end = q7.find("A: bias scan done")
i_retry = q7.find("A: bring-up and gate (RETRY)")
check("leader fails: retry after leading the round to its end", 0 < i_end < i_retry, True)
check("leader fails: no wait for its own round", "waiting for round" in q7, False)
check("leader fails: retry takes only BV300 and BV300_2", "then: BV300 BV300_2" in q7, True)
check("leader fails: complete on the retry", "A 320MLF3TDSB0022: all 3 points, on the retry" in report(q7), True)
check("leader fails: alone on the retry, no ramp to BV0", q7[i_retry:].count('"$MM/hv.py" set 0 '), 0)

print(f"slot retry: {fails} failures")
sys.exit(1 if fails else 0)
