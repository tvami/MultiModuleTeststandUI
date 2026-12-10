#!/usr/bin/env python3
"""Bias guard (2026-12-10), dry run (MMTS_DRYRUN=1): the Keithley's compliance flag, the bias
watch during a point, the IV budget before a parallel round.

  - compliance flag: a set point whose reading is under 99% of the compliance but which the
    Keithley flags in compliance (the 12-10 trim point: mean 2474.8 of 2500 uA) is a BIAS DROP
    (MMTS_DRYRUN_COMPLIANCE_FLAG), serial and parallel
  - bias watch: the Keithley at its compliance while a point's pedestals ran
    (MMTS_DRYRUN_WATCH_TRIP): that point is NOT counted, the end-of-lane retry retakes it;
    biasWATCH=0 turns it off; a trip during the trim: the trim is not used
  - IV budget: the modules' IVs (MMTS_IV_BUDGET_FIXTURE) predict the round's sum; over 90%
    of the compliance the highest module is taken out and runs ALONE at its lane's end, the
    rest of the round runs; also when the one taken out is the round's leader; ivBUDGET=0
  - iv_budget.py and bias_watch.py by themselves
  - the "left out ... over e uA" message reads the budget number

  RUN_SLOTS=path/to/run_slots_hv.sh python3 test_bias_guard.py   (default: the one next to it)
"""
import json, os, subprocess, sys, tempfile, time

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
for k in ("endRETRY", "ivGATE", "ivBUDGET", "biasWATCH", "MMTS_DRYRUN_FAIL", "MMTS_DRYRUN_COMPLIANCE",
          "MMTS_DRYRUN_COMPLIANCE_FLAG", "MMTS_DRYRUN_WATCH_TRIP", "MMTS_IV_BUDGET_FIXTURE"):
    BASE.pop(k, None)


def runner(lane, row, kria, par, **kw):
    env = dict(BASE, MMTS_HV_PARALLEL_DIR=os.path.join(tmp, par), MMTS_LANE=lane, MMTS_HV_ROW=str(row),
               MMTS_KRIA_IP=kria, useHV="1", hvSwitch="vitrek", hvParallel="0", biasVOLTS="0,300,500",
               trimPEDS="0", nRUNS="1", label="ped", skipPROBE="1", runTAG=f"{lane}_test", bringupTRIES="2",
               maxLEAK="1000", leakCHECK="0", ivGATE="0", temperature="20", moduleIDA="", moduleIDB="", moduleIDC="")
    env.update(kw)
    return subprocess.Popen(["bash", SCRIPT], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def report(out):
    return out.split("SLOT REPORT:")[-1] if "SLOT REPORT:" in out else ""


def after(text, frag):
    i = text.find(frag)
    return text[i:] if i >= 0 else ""


# 1. serial: the Keithley flags its compliance at 500 V while the reading is 2474.8 uA
r = runner("K7", 7, "10.0.1.28", "g1", moduleIDA=M1, MMTS_DRYRUN_COMPLIANCE_FLAG="BV500@1")
o = r.communicate(timeout=300)[0]
check("flag serial: exit 0", r.returncode, 0)
check("flag serial: BIAS DROPPED at 500 V on the flag",
      "A: BIAS DROPPED at 500 V: the Keithley reads -2474.8 uA and says it is AT its 2500.0 uA compliance" in o, True)
check("flag serial: no BV500 pedestals on the first try",
      "A: pedestals 1..1 at BV500" in o.split("END-OF-LANE RETRY for")[0], False)
check("flag serial: the end-of-lane retry takes BV500", "A: pedestals 1..1 at BV500" in after(o, "END-OF-LANE RETRY for"), True)
check("flag serial: report", f"A {M1}: all 3 points, on the end-of-lane retry (first try: the bias dropped at 500 V" in report(o), True)

# 2. serial: the bias watch sees the compliance during the BV300 pedestals
r = runner("K7", 7, "10.0.1.28", "g2", moduleIDA=M1, MMTS_DRYRUN_WATCH_TRIP="BV300@1")
o = r.communicate(timeout=300)[0]
check("watch serial: exit 0", r.returncode, 0)
check("watch serial: BV300 not counted", "A: BIAS NOT HELD during the BV300 pedestals -- this point is NOT counted" in o, True)
check("watch serial: no collect of the void point on the first try",
      "collect: " in o.split("BIAS NOT HELD during the BV300")[0].split("pedestals 1..1 at BV300")[-1], False)
check("watch serial: BV500 not taken on the first try (the scan stopped)",
      "A: pedestals 1..1 at BV500" in o.split("END-OF-LANE RETRY for")[0], False)
check("watch serial: the end-of-lane retry retakes BV300 and BV500",
      "pedestals 1..1 at BV300" in after(o, "END-OF-LANE RETRY for") and "pedestals 1..1 at BV500" in after(o, "END-OF-LANE RETRY for"), True)
check("watch serial: report", f"A {M1}: all 3 points, on the end-of-lane retry (first try: the bias dropped during the BV300 pedestals" in report(o), True)

# 3. serial: biasWATCH=0 -> the injected trip is not looked at
r = runner("K7", 7, "10.0.1.28", "g3", moduleIDA=M1, MMTS_DRYRUN_WATCH_TRIP="BV300@1", biasWATCH="0")
o = r.communicate(timeout=300)[0]
check("watch off: all points on the first try", f"A {M1}: all 3 points" in report(o) and "end-of-lane" not in report(o), True)

# 4. serial: a trip during the trim: the trim is not used
r = runner("K7", 7, "10.0.1.28", "g4", moduleIDA=M1, trimPEDS="1", MMTS_DRYRUN_WATCH_TRIP="TRIM@1")
o = r.communicate(timeout=300)[0]
check("watch trim: exit 0", r.returncode, 0)
check("watch trim: said", "A: BIAS NOT HELD during the trim at 300 V -- the trim is not used" in o, True)
check("watch trim: no trimmed pedestals on the first try", "at BV0_trimmed" in o.split("END-OF-LANE RETRY for")[0], False)

# 5. parallel: the flag at 300 V drops the round for both lanes
r2 = runner("K2", 2, "10.0.1.21", "g5", hvParallel="1", moduleIDA=M1, MMTS_DRYRUN_COMPLIANCE_FLAG="BV300@1")
r3 = runner("K3", 3, "10.0.1.22", "g5", hvParallel="1", moduleIDA=M2, MMTS_DRYRUN_COMPLIANCE_FLAG="BV300@1")
o2, o3 = r2.communicate(timeout=600)[0], r3.communicate(timeout=600)[0]
check("flag parallel: exits 0", (r2.returncode, r3.returncode), (0, 0))
check("flag parallel: leader drops on the flag", "A: BIAS DROPPED at 300 V: the Keithley reads -2474.8 uA and says it is AT" in o2, True)
check("flag parallel: follower drops on the flag", "A: BIAS DROPPED at 300 V: the Keithley reads -2474.8 uA and says it is AT" in o3, True)
check("flag parallel: both complete on the end retry",
      f"A {M1}: all 3 points, on the end-of-lane retry" in report(o2) and f"A {M2}: all 3 points, on the end-of-lane retry" in report(o3), True)

# 6. parallel: the watch trips during BV300: neither lane counts BV300
r2 = runner("K2", 2, "10.0.1.21", "g6", hvParallel="1", moduleIDA=M1, MMTS_DRYRUN_WATCH_TRIP="BV300@1")
r3 = runner("K3", 3, "10.0.1.22", "g6", hvParallel="1", moduleIDA=M2, MMTS_DRYRUN_WATCH_TRIP="BV300@1")
o2, o3 = r2.communicate(timeout=600)[0], r3.communicate(timeout=600)[0]
check("watch parallel: exits 0", (r2.returncode, r3.returncode), (0, 0))
check("watch parallel: leader's BV300 not counted", "A: BIAS NOT HELD during the BV300 pedestals -- this point is NOT counted" in o2, True)
check("watch parallel: follower's BV300 not counted", "A: BIAS NOT HELD during the BV300 pedestals -- this point is NOT counted" in o3, True)
check("watch parallel: both complete on the end retry",
      f"A {M1}: all 3 points, on the end-of-lane retry (first try: the bias dropped during the BV300 pedestals" in report(o2)
      and f"A {M2}: all 3 points, on the end-of-lane retry (first try: the bias dropped during the BV300 pedestals" in report(o3), True)

# 7. parallel IV budget: IVs to 500 V, pedestals to 850 V: K3 extrapolates to 1950 uA, K2 to
#    925 uA, 2875 uA together -> K3 runs alone; K2 runs in the round
FIX = f"{M1}=300:100/500:400,{M2}=300:300/500:900"
r2 = runner("K2", 2, "10.0.1.21", "g7", hvParallel="1", moduleIDA=M1, MMTS_IV_BUDGET_FIXTURE=FIX, biasVOLTS="0,300,850")
r3 = runner("K3", 3, "10.0.1.22", "g7", hvParallel="1", moduleIDA=M2, MMTS_IV_BUDGET_FIXTURE=FIX, biasVOLTS="0,300,850")
o2, o3 = r2.communicate(timeout=600)[0], r3.communicate(timeout=600)[0]
check("budget: exits 0", (r2.returncode, r3.returncode), (0, 0))
check("budget: the leader says why", "IV budget: alone K3 320MLF3TDSB0023 the IVs add up to more than (2875 uA) the 2250 uA parallel budget at 850 V; this module alone 1950 uA (extrapolated)" in o2, True)
check("budget: K3 taken out", "A: TAKEN OUT of the parallel bias: the IVs add up to more than (2875 uA)" in o3, True)
check("budget: K2 gets its points in the round", f"A {M1}: all 3 points" in report(o2), True)
check("budget: K3 never biased in the shared round", "BV 300 V -- set by the bias leader" in o3, False)
iA = o3.find(f"A: ALONE ({M2})")
check("budget: K3 runs ALONE at its lane's end", iA > 0 and "A: pedestals 1..1 at BV850" in o3[iA:], True)
check("budget: K3 alone has its leakage checked first", "leakage check" in o3[iA:], True)
check("budget: K3 report", f"A {M2}: all 3 points, on the end-of-lane retry (first try: taken out of the parallel bias, to run alone" in report(o3), True)

# 8. parallel IV budget: the module taken out is the LEADER's; it still leads, then runs alone
FIX = f"{M1}=300:300/500:900,{M2}=300:100/500:400"
r2 = runner("K2", 2, "10.0.1.21", "g8", hvParallel="1", moduleIDA=M1, MMTS_IV_BUDGET_FIXTURE=FIX, biasVOLTS="0,300,850")
r3 = runner("K3", 3, "10.0.1.22", "g8", hvParallel="1", moduleIDA=M2, MMTS_IV_BUDGET_FIXTURE=FIX, biasVOLTS="0,300,850")
o2, o3 = r2.communicate(timeout=600)[0], r3.communicate(timeout=600)[0]
check("budget leader: exits 0", (r2.returncode, r3.returncode), (0, 0))
check("budget leader: taken out, still leading", "A: TAKEN OUT of the parallel bias: the IVs add up" in o2 and "(still leading the round)" in o2, True)
check("budget leader: K3 gets its points", f"A {M2}: all 3 points" in report(o3), True)
check("budget leader: K2 alone at its end", f"A {M1}: all 3 points, on the end-of-lane retry (first try: taken out" in report(o2), True)

# 9. ivBUDGET=0: everyone joins
FIX = f"{M1}=300:100/500:400,{M2}=300:300/500:900"
r2 = runner("K2", 2, "10.0.1.21", "g9", hvParallel="1", moduleIDA=M1, MMTS_IV_BUDGET_FIXTURE=FIX, ivBUDGET="0", biasVOLTS="0,300,850")
r3 = runner("K3", 3, "10.0.1.22", "g9", hvParallel="1", moduleIDA=M2, MMTS_IV_BUDGET_FIXTURE=FIX, ivBUDGET="0", biasVOLTS="0,300,850")
o2, o3 = r2.communicate(timeout=600)[0], r3.communicate(timeout=600)[0]
check("budget off: nobody taken out", "TAKEN OUT" in o2 + o3, False)
check("budget off: both in one round", f"A {M1}: all 3 points" in report(o2) and f"A {M2}: all 3 points" in report(o3), True)

# 10. iv_budget.py alone
def budget(members, fix, bv="1 300 500 850", b=2250):
    env = dict(os.environ, MMTS_IV_BUDGET_FIXTURE=fix); env.pop("MMTS_DRYRUN", None)
    return subprocess.run([sys.executable, os.path.join(HERE, "iv_budget.py"), "--conf", "data/mmts_configurations.yaml",
                           "--budget-ua", str(b), "--bv", bv] + members, env=env, capture_output=True, text=True).stdout
o = budget(["S2=A1", "S3=A2", "S4=A3"], "A1=300:100/500:800,A2=300:100/500:700,A3=300:100/500:600", bv="300 500")
check("iv_budget: 2100 uA at 500 V fits", "keep S2 S3 S4" in o and "alone" not in o, True)
o = budget(["S2=A1", "S3=A2", "S4=A3"], "A1=300:100/500:900,A2=300:100/500:800,A3=300:100/500:700", bv="300 500")
check("iv_budget: 2400 uA at 500 V -> the highest alone", "alone S2 A1" in o and "keep S3 S4" in o, True)
o = budget(["S2=A1", "S3=A2", "S4=A3"], "A1=300:100/500:900,A2=300:100/500:800,A3=300:100/500:700", bv="300 500", b=3000)
check("iv_budget: the budget is the one given", "alone" not in o, True)
o = budget(["S2=A1", "S3=A2"], "A1=300:10/500:20,A2=300:1000/500:1000")
check("iv_budget: an IV at its 1 mA limit is over by itself", "alone S3 A2" in o and "at its IV's 1 mA limit" in o, True)
o = budget(["S2=A1", "S3=A2"], "A1=300:100/500:1000.0001,A2=300:1/500:2", bv="300 500 850")
check("iv_budget: extrapolated above the IV's last point", "alone S2 A1" in o, True)
o = budget(["S2=A1", "S3=NOIV"], "A1=300:1/500:2")
check("iv_budget: a module without an IV counts 0", "member S3 NOIV no IV" in o and "keep S2 S3" in o, True)

# 11. bias_watch.py alone
wf = os.path.join(tmp, "w.jsonl")
t = time.time()
with open(wf, "w") as f:
    for dt, cm in ((0, False), (10, False), (20, True), (30, False)):
        f.write(json.dumps({"t": t + dt, "output": True, "current_A": -2.49e-3 if cm else -1e-3,
                            "in_compliance": cm, "status": "ok"}) + "\n")
def watch(t0, t1):
    p = subprocess.run([sys.executable, os.path.join(HERE, "bias_watch.py"), "check", wf, str(t0), str(t1),
                        "--wait", "1", "--what", "BV500 pedestals"], capture_output=True, text=True)
    return p.returncode, p.stdout
rc, out = watch(t - 1, t + 5)
check("bias_watch: a clean window -> 0", (rc, "never at the compliance" in out), (0, True))
rc, out = watch(t - 1, t + 12)
check("bias_watch: the first reading after the end counts too (the gap)", rc, 1)
rc, out = watch(t + 5, t + 22)
check("bias_watch: a reading at the compliance -> 1", (rc, "the bias was NOT held" in out), (1, True))
rc, out = watch(t + 100, t + 110)
check("bias_watch: no reading -> 2 (kept)", rc, 2)

# 12. the left-out message reads the budget number (was "over e uA")
line = 'HV leakcheck fail {"error": "left out: the round\'s summed leakage is over the parallel budget of 2250 uA"}'
lo = subprocess.run(["bash", "-c", "printf '%s' \"$1\" | grep -oE 'budget of [0-9][0-9.e+]* uA' | grep -oE '[0-9][0-9.e+]*' | head -1",
                     "x", line], capture_output=True, text=True).stdout.strip()
check("left out: the budget number", lo, "2250")

print("ALL PASS" if fails == 0 else f"{fails} FAILED")
sys.exit(1 if fails else 0)
