#!/usr/bin/env python3
"""Parallel bias with no bench and no instrument: hv_parallel.py, then two real runners.

Part 1, the meeting point (hv_parallel.py) with stand-in processes:
  - lanes meet per slot; the lowest lane number leads
  - a slow lane is waited for at most parallel_wait_s, then runs in a later round
  - a dead lane is never waited for
  - members give up when the leader dies; the leader stops waiting for a
    member that quit or died

Part 2, two run_slots_hv.sh at once under MMTS_DRYRUN=1 (on_client.sh prints
every bench command), K7 with slots A and C, K8 with slot A only:
  - one leader per round, and only the leader calls hv.py or vitrek.py
  - every module's relay alone, with its own leakage check, BEFORE the relays
    close together; HV off between those checks
  - all relays together, then HV on, then the bias points, then off and open
  - both lanes take pedestals at every bias point
  - K7's slot C does not wait for K8, which has no slot C
  - parallel bias is refused without the Vitrek

    python3 scripts/task5_hv/test_hv_parallel.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
os.chdir(ROOT)
PAR = [sys.executable, os.path.join(HERE, "hv_parallel.py")]

fails = 0


def check(what, got, want):
    global fails
    if got != want:
        print("FAIL %-56s got %r want %r" % (what, got, want))
        fails += 1


tmp = tempfile.mkdtemp()
ENV = dict(os.environ, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, "parallel"), MMTS_HV_PARALLEL_POLL="0.1",
           MMTS_HV_SESSION_LOCK=os.path.join(tmp, "hv_session.lock"),
           MMTS_HV_LOCK=os.path.join(tmp, "hv.lock"), MMTS_VITREK_LOCK=os.path.join(tmp, "vitrek.lock"),
           MMTS_DRYRUN="1")


def g(lane, pid, *args, env=None, **kw):
    return subprocess.run(PAR + ["--lane", lane, "--pid", str(pid)] + list(args),
                          env=env or ENV, capture_output=True, text=True, **kw)


def gp(lane, pid, *args):
    return subprocess.Popen(PAR + ["--lane", lane, "--pid", str(pid)] + list(args),
                            env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def stand_in():
    """A live pid for a pretend lane."""
    return subprocess.Popen(["sleep", "300"])


# --- part 1: the meeting point ------------------------------------------------
k7, k8, k5 = stand_in(), stand_in(), stand_in()
g("K7", k7.pid, "join", "--slots", "A C")
g("K8", k8.pid, "join", "--slots", "A")
### K8 enters first, K7 second: the leader is still K7, by lane number
p8 = gp("K8", k8.pid, "enter", "A", "--relay", "22", "--wait", "30")
time.sleep(0.5)
check("K8 waits while K7 is on its way", p8.poll(), None)
p7 = gp("K7", k7.pid, "enter", "A", "--relay", "19", "--wait", "30")
r7, r8 = json.loads(p7.communicate(timeout=20)[0]), json.loads(p8.communicate(timeout=20)[0])
check("both lanes got one roster", r7, r8)
check("leader is the lowest lane", r7["leader"], "K7")
check("members and relays", [(m["lane"], m["relay"]) for m in r7["members"]], [("K7", 19), ("K8", 22)])
check("nobody dropped", r7["dropped"], [])

### a slow lane: K5 has slot B too, but is still bringing up when K7 gets there
g("K5", k5.pid, "join", "--slots", "B")
g("K7", k7.pid, "join", "--slots", "B")
t0 = time.time()
r = g("K7", k7.pid, "enter", "B", "--relay", "20", "--wait", "2", timeout=30)
waited = time.time() - t0
rb = json.loads(r.stdout)
check("K7 did not wait forever for K5", 1.5 < waited < 10, True)
check("K5 dropped from round B.1", (rb["rid"], rb["dropped"], [m["lane"] for m in rb["members"]]),
      ("B.1", ["K5"], ["K7"]))
r = g("K5", k5.pid, "enter", "B", "--relay", "14", "--wait", "2", timeout=30)
check("K5 runs later, in round B.2", json.loads(r.stdout)["rid"], "B.2")

### a dead member is never waited for
k6 = stand_in()
g("K6", k6.pid, "join", "--slots", "C")
k6.kill(); k6.wait()
t0 = time.time()
r = g("K7", k7.pid, "enter", "C", "--relay", "21", "--wait", "60", timeout=30)
check("dead K6 not waited for", time.time() - t0 < 5, True)
rc = json.loads(r.stdout)

### point / pdone between a leader and a member
rid = r7["rid"]
check("leak verdict", g("K7", k7.pid, "leak", rid, "K8", "pass", "--json", 'HV leakcheck ok {}').returncode, 0)
r = g("K8", k8.pid, "wait-leak", rid, "--timeout", "5")
check("K8 reads its pass", (r.returncode, r.stdout.strip()), (0, "HV leakcheck ok {}"))
g("K7", k7.pid, "point", rid, "300", "--current-a", "2.5e-06")
r = g("K8", k8.pid, "wait-point", rid, "300", "--timeout", "5")
check("K8 sees 300 V", (r.returncode, json.loads(r.stdout)["current_A"]), (0, "2.5e-06"))
### 2026-11-23 bench: Forward bias reads a negative current in e-notation
check("a negative current passes", g("K7", k7.pid, "point", rid, "BV1", "--current-a=-1.28e-08").returncode, 0)
check("...and reaches K8", json.loads(g("K8", k8.pid, "wait-point", rid, "BV1", "--timeout", "5").stdout)["current_A"], "-1.28e-08")
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hv_parallel.sh")).read()
check("hv_parallel.sh passes the current with '='", ('--current-a="$LEAK"' in src, '--current-a "$' in src), (True, False))
w = gp("K7", k7.pid, "wait-pdone", rid, "300", "K8", "--timeout", "20")
time.sleep(0.5)
check("leader waits for K8's pedestals", w.poll(), None)
g("K8", k8.pid, "pdone", rid, "300", "ok")
check("...and goes on once K8 reported", w.wait(timeout=10), 0)
g("K8", k8.pid, "quit", rid)
check("a member that quit is not waited for",
      g("K7", k7.pid, "wait-pdone", rid, "500", "K8", "--timeout", "5").returncode, 0)

### a member asks after its pedestals whether the bias stayed up
check("status while the round runs", g("K8", k8.pid, "status", rid).returncode, 0)
r10 = stand_in()
g("K10", r10.pid, "join", "--slots", "A")
rid10 = json.loads(g("K10", r10.pid, "enter", "A", "--relay", "26", "--wait", "1", timeout=30).stdout)["rid"]
g("K10", r10.pid, "finish", rid10, "the leader K10 stopped")
r = g("K10", r10.pid, "status", rid10)
check("status after a cut-short round", (r.returncode, r.stdout.strip()), (4, "the leader K10 stopped"))
g("K10", r10.pid, "finish", rid10, "done")
check("finish is written once (first reason stands)", g("K10", r10.pid, "status", rid10).returncode, 4)
r10.kill(); r10.wait()

### the leader dies: a member waiting for the next point gives up
k7.kill(); k7.wait()
check("status once the leader is gone", g("K8", k8.pid, "status", rid).returncode, 4)
r = g("K8", k8.pid, "wait-point", rid, "500", "--timeout", "30")
check("leader gone: the member gives up", r.returncode, 4)
check("...and says why", "leader is gone" in r.stderr, True)
### a dead member is not waited for by a live leader
k9 = stand_in()
g("K9", k9.pid, "join", "--slots", "A")
r = g("K9", k9.pid, "enter", "A", "--relay", "25", "--wait", "1", timeout=30)
rid9 = json.loads(r.stdout)["rid"]
k8.kill(); k8.wait()
check("finished round: the member gives up",
      (g("K9", k9.pid, "finish", rid9, "done").returncode,
       g("K9", k9.pid, "wait-point", rid9, "1", "--timeout", "5").returncode), (0, 4))
for p in (k5, k9):
    p.kill(); p.wait()

# --- part 1b: the summed-leakage budget ---------------------------------------------
sd = os.path.join(tmp, "sum")
os.makedirs(sd, exist_ok=True)
for lane, r in (("K1", {"0": 1.5e-06, "300": 4e-04}), ("K2", {"0": 2e-06, "300": 3e-04}),
                ("K3", {"0": 2e-06, "300": -5e-05})):
    with open(os.path.join(sd, lane + ".json"), "w") as f:
        f.write("HV leakcheck ok " + json.dumps({"readings": r}) + "\n")
with open(os.path.join(sd, "K4.json"), "w") as f:
    f.write("no reading\n")


def psum(*args):
    r = subprocess.run([sys.executable, os.path.join(HERE, "hv_parallel_sum.py"), "--dir", sd] + list(args),
                       capture_output=True, text=True)
    return r.stdout.split("keep", 1)[1].split()


check("sum fits: everyone kept", psum("--budget-ua", "1000", "K1:1", "K2:4", "K3:7"), ["K1:1", "K2:4", "K3:7"])
check("over budget: the leakiest left out", psum("--budget-ua", "525", "K1:1", "K2:4", "K3:7"), ["K2:4", "K3:7"])
check("|negative| current counts", psum("--budget-ua", "340", "K2:4", "K3:7"), ["K3:7"])
check("no reading = left out first", psum("--budget-ua", "1000", "K4:10", "K2:4"), ["K2:4"])
check("dry run: no reading counts 0", psum("--budget-ua", "1000", "--unknown-ua", "0", "K4:10", "K2:4"),
      ["K4:10", "K2:4"])
check("nobody fits", psum("--budget-ua", "10", "K1:1", "K2:4"), [])

# --- part 2: two real runners, dry run -------------------------------------------
par2 = os.path.join(tmp, "par2")


def runner(lane, row, kria, **mods):
    env = dict(ENV, MMTS_HV_PARALLEL_DIR=par2, MMTS_LANE=lane, MMTS_HV_ROW=str(row), MMTS_KRIA_IP=kria,
               useHV="1", hvSwitch="vitrek", hvParallel="1", biasVOLTS="0,300,300", nRUNS="1", label="ped",
               skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2", maxLEAK="1000",
               moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(mods)
    return subprocess.Popen(["bash", os.path.join(HERE, "run_slots_hv.sh")], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


a7 = runner("K7", 7, "10.0.1.28", moduleIDA="320MLF3TDSB0022", moduleIDC="320MLF3TDSB0017")
a8 = runner("K8", 8, "10.0.1.44", moduleIDA="320MLF3TDSB0018")
o7, o8 = a7.communicate(timeout=240)[0], a8.communicate(timeout=240)[0]
check("K7 runner exit", a7.returncode, 0)
check("the leader logs the summed leakage", "parallel bias: summed leakage 0 uA of 2 modules" in o7, True)
check("K8 runner exit", a8.returncode, 0)
l7 = o7.split("\n")


def idx(lines, frag, after=0):
    for i in range(after, len(lines)):
        if frag in lines[i]:
            return i
    return -1


### the start-of-run instrument check (idn, under the lock) is every lane's; after
### that a follower never changes the HV and never moves a relay
import re  # noqa: E402
check("K8 never drives the Keithley",
      re.search(r'"\$MM/hv\.py" (on|set|off|leakcheck|zero|read)', o8) is not None, False)
check("K8 never moves a relay", re.search(r'"\$MM/vitrek\.py" (route|route-many|reset)', o8) is not None, False)
check("K7 leads round A", "leader K7" in o7 and "leader K7" in o8, True)
### the safety order, in the leader's log
i19 = idx(l7, '"$MM/vitrek.py" route-many 19 ')
i_on1 = idx(l7, '"$MM/hv.py" on', max(i19, 0))
i_lk1 = idx(l7, '"$MM/hv.py" leakcheck', max(i_on1, 0))
i_off1 = idx(l7, '"$MM/hv.py" off', max(i_lk1, 0))
i22 = idx(l7, '"$MM/vitrek.py" route-many 22 ', max(i_off1, 0))
i_lk2 = idx(l7, '"$MM/hv.py" leakcheck', max(i22, 0))
i_off2 = idx(l7, '"$MM/hv.py" off', max(i_lk2, 0))
i_both = idx(l7, '"$MM/vitrek.py" route-many 19,22 ', max(i_off2, 0))
i_on = idx(l7, '"$MM/hv.py" on', max(i_both, 0))
i_set0 = idx(l7, '"$MM/hv.py" set 0 ', max(i_on, 0))
i_set300 = idx(l7, '"$MM/hv.py" set 300 ', max(i_set0, 0))
i_off = idx(l7, '"$MM/hv.py" off', max(i_set300, 0))
i_rst = idx(l7, '"$MM/vitrek.py" reset', max(i_off, 0))
check("K7's own module checked alone first", i19 >= 0 and i_lk1 > i_on1 > i19, True)
check("HV off before K8's relay moves", i_off1 > i_lk1 and i22 > i_off1, True)
check("K8's module checked alone", i_lk2 > i22, True)
check("HV off before the relays close together", i_off2 > i_lk2 and i_both > i_off2, True)
check("then HV on, then the bias points", i_on > i_both and i_set300 > i_set0 > i_on, True)
check("then off, then every relay open", i_off > i_set300 and i_rst > i_off, True)
### pedestals at every point, in BOTH lanes
for lane, out in (("K7", o7), ("K8", o8)):
    for tag in ("BV0", "BV300", "BV300_2"):
        check(f"{lane} trimmed pedestals at {tag}", f"dut=MuxA_ped_trimmed_{tag};" in out, True)
    ### trimming, as on the single-module stand: reference pedestal, trim, then the list
    o = out.split("\n")
    i_ref = idx(o, "A: pedestals 1..1 at BV300, untrimmed reference")
    i_trim = idx(o, '"$MM/trim_run.sh" A MuxA_ped_trim', max(i_ref, 0))
    i_first = idx(o, "A: pedestals 1..1 at BV0_trimmed")
    check(f"{lane} reference, trim, then the trimmed list", i_ref >= 0 and i_first > i_trim > i_ref, True)
    check(f"{lane} reference archived untrimmed", "dut=MuxA_ped_BV300;" in out and "MMTS_ARCHIVE=1" in out, True)
    check(f"{lane} trimmed pedestals read the trims back",
          "PED_EXPECT=\"$expect\"" in out and "expect='roc_s0.sc.ReferenceVoltage.0.Inv_vref=400'" in out, True)
    check(f"{lane} slot A scan complete", "A: bias scan done, 3 of 3 points" in out, True)
### the repeated 300 V is its own step: the follower waits for the leader's SECOND ramp
i_2nd = idx(l7, "A: BV 300 V (BV300_2) -- ramp")
check("leader ramps a second time to 300 V", i_2nd > idx(l7, "pedestals 1..1 at BV300_trimmed"), True)
check("the trim step ramps first", idx(l7, "A: BV 300 V (trim) -- ramp") < idx(l7, "A: BV 0 V -- ramp"), True)
check("follower names the second 300 V", "waiting for K7 to reach 300 V (BV300_2)" in o8, True)
check("K8 knows its leakage came from the leader", "measured by the bias leader K7" in o8, True)
### slot C: K7 alone, nobody waited for
check("K7 slot C in parallel alone", "C.1: biased together: K7 (relay 21); leader K7" in o7, True)
check("K7 slot C scan complete", "C: bias scan done, 3 of 3 points" in o7, True)
check("K7 never routed K8's C relay", "route-many 24" in o7, False)
check("nothing left in the meeting point", os.listdir(os.path.join(par2, "members")), [])

### refused without the Vitrek, before anything runs
r = runner("K7", 7, "10.0.1.28", moduleIDA="320MLF3TDSB0022", hvSwitch="none")
out = r.communicate(timeout=60)[0]
check("parallel bias with the cable refused", (r.returncode, "needs the Vitrek" in out), (2, True))

# --- part 3: leakCHECK=0, no leakage check -----------------------------------------
par3 = os.path.join(tmp, "par3")
n7 = runner("K7", 7, "10.0.1.28", moduleIDA="320MLF3TDSB0022", leakCHECK="0", trimPEDS="0",
            biasVOLTS="1", MMTS_HV_PARALLEL_DIR=par3)
n8 = runner("K8", 8, "10.0.1.44", moduleIDA="320MLF3TDSB0018", leakCHECK="0", trimPEDS="0",
            biasVOLTS="1", MMTS_HV_PARALLEL_DIR=par3)
q7, q8 = n7.communicate(timeout=240)[0], n8.communicate(timeout=240)[0]
check("no check: runners exit 0", (n7.returncode, n8.returncode), (0, 0))
check("no check: banner says so", "NO LEAKAGE CHECK" in q7, True)
check("no check: hv.py leakcheck never called", '"$MM/hv.py" leakcheck' in q7 + q8, False)
check("no check: no per-module relay", "route-many 19 " in q7 or "route-many 22 " in q7, False)
check("no check: both join the round", '"$MM/vitrek.py" route-many 19,22 ' in q7, True)
check("no check: no summed leakage", "summed leakage" in q7, False)
check("no check: the follower is told", "A: leakage check SKIPPED" in q8, True)
for lane, out in (("K7", q7), ("K8", q8)):
    check(f"no check: {lane} pedestals at BV1", "dut=MuxA_ped_BV1;" in out and "A: bias scan done, 1 of 1 points" in out, True)
### serial mode skips it too
s7 = runner("K7", 7, "10.0.1.28", moduleIDA="320MLF3TDSB0022", leakCHECK="0", trimPEDS="0",
            biasVOLTS="1", hvParallel="0", MMTS_HV_PARALLEL_DIR=os.path.join(tmp, "par4"))
q = s7.communicate(timeout=240)[0]
check("serial, no check: exit 0, no leakcheck",
      (s7.returncode, '"$MM/hv.py" leakcheck' in q, "A: leakage check SKIPPED" in q), (0, False, True))
check("serial, no check: still ramps and takes pedestals",
      '"$MM/hv.py" set 1 ' in q and "dut=MuxA_ped_BV1;" in q, True)

print("hv parallel: %d failures" % fails)
sys.exit(1 if fails else 0)
