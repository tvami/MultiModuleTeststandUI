#!/usr/bin/env python3
"""hv_parallel.py: one Keithley biasing every lane's module at once (parallel bias).

Lanes meet here after their gate, whatever the slot, and the leader drives the Keithley
while each lane takes its own pedestals. Lanes meet through files under <dir> (members/,
rounds/P.<N>/; mkdir and rename are atomic). A round closes when no live member is still
coming or parallel_wait_s has passed; a dead pid, or a lane biasing in another round, counts
as not coming.

Commands (all take --lane, --pid): join, leave, at, done, enter, leak, wait-leak,
point, wait-point, pdone, quit, wait-pdone, finish, status, released, wait-released.
Exit 4 = timed out or cut short.

End-of-lane retry: "done SLOT --redo 'A C'" marks SLOT done and A and C to do again, in one
write, so the other lanes go on waiting for this one. "enter SLOT --check" asks the round's
leader for the per-module leakage check (a retry after the bias dropped): the roster says
"check": true for that member and the leader checks every module alone before biasing them.

"finished" comes BEFORE the leader ramps down; "released" after: HV off and every relay
open. A member that left the round early (its relay stays closed, it stays biased) waits
for "released" before it brings its module up again.
"""
import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
POLL = float(os.environ.get("MMTS_HV_PARALLEL_POLL", "2"))


def gdir():
    return os.environ.get("MMTS_HV_PARALLEL_DIR", os.path.join(ROOT, "logs", "hv_parallel"))


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def lane_key(name):
    m = re.search(r"(\d+)$", name or "")
    return (int(m.group(1)) if m else 10 ** 6, name)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def say(msg):
    print(f"parallel bias: {msg}", file=sys.stderr)
    sys.stderr.flush()


# --- members -----------------------------------------------------------------
def member_path(lane):
    return os.path.join(gdir(), "members", f"{lane}.json")


def members():
    d = os.path.join(gdir(), "members")
    out = {}
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.endswith(".json"):
            m = read_json(os.path.join(d, f))
            if m and alive(m.get("pid")):
                out[f[:-5]] = m
    return out


def mark_done(lane, slots, redo=()):
    m = read_json(member_path(lane))
    if not m:
        return
    m["done"] = sorted((set(m.get("done", [])) | set(slots)) - set(redo))
    m["slots"] = sorted(set(m.get("slots", [])) | set(redo))
    write_json(member_path(lane), m)


# --- rounds ------------------------------------------------------------------
def rdir(rid):
    return os.path.join(gdir(), "rounds", rid)


def rounds_of(prefix="P"):
    d = os.path.join(gdir(), "rounds")
    out = []
    for f in os.listdir(d) if os.path.isdir(d) else []:
        m = re.fullmatch(rf"{prefix}\.(\d+)", f)
        if m:
            out.append(int(m.group(1)))
    return sorted(out)


def open_round():
    """The open round, or a new one; any slot may join. Race-safe: mkdir decides."""
    while True:
        ns = rounds_of()
        for n in reversed(ns):
            if not os.path.isdir(os.path.join(rdir(f"P.{n}"), "closed")):
                return f"P.{n}"
        rid = f"P.{(ns[-1] + 1) if ns else 1}"
        try:
            os.makedirs(os.path.join(gdir(), "rounds"), exist_ok=True)
            os.mkdir(rdir(rid))
            write_json(os.path.join(rdir(rid), "opened.json"), {"t": time.time()})
            return rid
        except FileExistsError:
            continue


def ready_of(rid):
    d = os.path.join(rdir(rid), "ready")
    out = {}
    for f in os.listdir(d) if os.path.isdir(d) else []:
        if f.endswith(".json"):
            r = read_json(os.path.join(d, f))
            if r and alive(r.get("pid")):
                out[f[:-5]] = r
    return out


def busy_lanes():
    """Lanes biasing in a closed, unfinished round: they will not come soon."""
    d = os.path.join(gdir(), "rounds")
    out = set()
    for f in os.listdir(d) if os.path.isdir(d) else []:
        r = os.path.join(d, f)
        if not os.path.isdir(os.path.join(r, "closed")) or os.path.exists(os.path.join(r, "finished.json")):
            continue
        q = os.path.join(r, "quit")
        quit_ = set(os.listdir(q)) if os.path.isdir(q) else set()
        for m in (read_json(os.path.join(r, "roster.json")) or {}).get("members", []):
            if alive(m.get("pid")) and m["lane"] not in quit_:
                out.add(m["lane"])
    return out


def pending(rid):
    """Live members with a slot still to do, on their way (not biasing elsewhere)."""
    rdy, busy = ready_of(rid), busy_lanes()
    # a lane biasing a module alone (solo, the Keithley lock held) will not come soon either
    return sorted((n for n, m in members().items()
                   if set(m.get("slots", [])) - set(m.get("done", [])) and n not in rdy and n not in busy
                   and not m.get("solo")),
                  key=lane_key)


def try_close(rid, wait_s):
    """Close the round if nobody is on the way or the wait is over."""
    opened = (read_json(os.path.join(rdir(rid), "opened.json")) or {}).get("t", time.time())
    late = pending(rid)
    if late and time.time() - opened < wait_s:
        return False, late
    try:
        os.mkdir(os.path.join(rdir(rid), "closed"))
    except FileExistsError:
        return True, late       # someone else closed it; their roster stands
    rdy = ready_of(rid)
    names = sorted(rdy, key=lane_key)
    roster = {"rid": rid, "leader": names[0] if names else "",
              "members": [{"lane": n, "pid": rdy[n]["pid"], "relay": rdy[n]["relay"],
                           "slot": rdy[n].get("slot", ""), "check": bool(rdy[n].get("check")),
                           "serial": rdy[n].get("serial", "")} for n in names],
              "dropped": late, "closed_at": time.time()}
    write_json(os.path.join(rdir(rid), "roster.json"), roster)
    return True, late


def cmd_enter(a):
    mark_done_before(a.lane, a.slot)
    while True:
        rid = open_round()
        write_json(os.path.join(rdir(rid), "ready", f"{a.lane}.json"),
                   {"pid": a.pid, "relay": a.relay, "slot": a.slot, "check": a.check,
                    "serial": a.serial, "t": time.time()})
        last = None
        while True:
            closed, late = try_close(rid, a.wait)
            if closed:
                break
            if late != last:
                say(f"round {rid}: waiting for {' '.join(late)} (at most {a.wait:.0f} s from the first ready)")
                last = late
            time.sleep(POLL)
        roster = None
        for _ in range(60):
            roster = read_json(os.path.join(rdir(rid), "roster.json"))
            if roster:
                break
            time.sleep(0.5)
        if roster and any(m["lane"] == a.lane for m in roster["members"]):
            print(json.dumps(roster))
            return 0
        say(f"round {rid} closed without {a.lane}; joining the next round")


def mark_done_before(lane, slot):
    mark_done(lane, [s for s in "ABC" if s < slot])


# --- the leader and the members during a round -----------------------------
def roster_of(rid):
    return read_json(os.path.join(rdir(rid), "roster.json")) or {}


def leader_alive(rid):
    r = roster_of(rid)
    for m in r.get("members", []):
        if m["lane"] == r.get("leader"):
            return alive(m["pid"])
    return False


def finished(rid):
    return read_json(os.path.join(rdir(rid), "finished.json"))


def wait_until(pred, rid, timeout, need_leader=True):
    """pred() -> value or None. Returns (value, why) where why is '' or the reason it gave up."""
    end = time.time() + timeout
    while True:
        v = pred()
        if v is not None:
            return v, ""
        f = finished(rid)
        if f:
            return None, f"the round is over ({f.get('reason', '?')})"
        if need_leader and not leader_alive(rid):
            return None, "the bias leader is gone"
        if time.time() >= end:
            return None, f"no answer in {timeout:.0f} s"
        time.sleep(POLL)


def cmd_leak(a):
    write_json(os.path.join(rdir(a.rid), "leak", f"{a.target}.json"),
               {"status": a.status, "line": a.json, "t": time.time()})
    return 0


def cmd_wait_leak(a):
    p = os.path.join(rdir(a.rid), "leak", f"{a.lane}.json")
    v, why = wait_until(lambda: read_json(p), a.rid, a.timeout)
    if v is None:
        say(f"no leakage verdict for {a.lane}: {why}")
        return 4
    if v.get("line"):
        print(v["line"])
    return {"pass": 0, "abort": 3}.get(v.get("status"), 1)


def step_name(v):
    """A bias step: BV300, BV300_2 (a repeated voltage); also a bare number."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", v):
        raise argparse.ArgumentTypeError(f"bad bias step {v!r}")
    return v


def cmd_point(a):
    write_json(os.path.join(rdir(a.rid), f"point_{a.bv}.json"),
               {"bv": a.bv, "current_A": a.current_a, "compliance": bool(a.compliance), "t": time.time()})
    return 0


def cmd_wait_point(a):
    p = os.path.join(rdir(a.rid), f"point_{a.bv}.json")
    v, why = wait_until(lambda: read_json(p), a.rid, a.timeout)
    if v is None:
        say(f"{a.bv}: {why}")
        return 4
    print(json.dumps(v))
    return 0


def cmd_pdone(a):
    d = os.path.join(rdir(a.rid), "pdone")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{a.bv}_{a.lane}"), "w") as f:
        f.write(a.status + "\n")
    return 0


def cmd_pdone_with(a):
    """Print the lanes of LANES whose report for BV is STATUS, comma separated."""
    out = []
    for n in (x for x in a.lanes.split(",") if x):
        try:
            with open(os.path.join(rdir(a.rid), "pdone", f"{a.bv}_{n}")) as f:
                if f.read().strip() == a.status:
                    out.append(n)
        except OSError:
            pass
    print(",".join(out))
    return 0


def cmd_quit(a):
    d = os.path.join(rdir(a.rid), "quit")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, a.lane), "w").close()
    return 0


def cmd_wait_pdone(a):
    """Every member in LANES has reported BV, quit, or died."""
    pids = {m["lane"]: m["pid"] for m in roster_of(a.rid).get("members", [])}
    want = [x for x in a.lanes.split(",") if x]

    def missing():
        out = []
        for n in want:
            if os.path.exists(os.path.join(rdir(a.rid), "pdone", f"{a.bv}_{n}")):
                continue
            if os.path.exists(os.path.join(rdir(a.rid), "quit", n)) or not alive(pids.get(n)):
                continue
            out.append(n)
        return out

    end = time.time() + a.timeout
    last = None
    while True:
        m = missing()
        if not m:
            return 0
        if m != last:
            say(f"{a.bv}: waiting for the pedestals of {' '.join(m)}")
            last = m
        if time.time() >= end:
            say(f"{a.bv}: {' '.join(m)} did not finish in {a.timeout:.0f} s; moving on")
            return 4
        time.sleep(POLL)


def cmd_finish(a):
    p = os.path.join(rdir(a.rid), "finished.json")
    if not os.path.exists(p):
        write_json(p, {"reason": a.reason, "t": time.time()})
    return 0


def cmd_released(a):
    write_json(os.path.join(rdir(a.rid), "released.json"), {"by": a.lane, "t": time.time()})
    return 0


def cmd_wait_released(a):
    """The round's HV is off and its relays open (the leader said so). Exit 4 if the leader
    died without saying it, or on timeout: then nobody knows the bias is gone."""
    p = os.path.join(rdir(a.rid), "released.json")
    end = time.time() + a.timeout
    while True:
        if os.path.exists(p):
            return 0
        if not leader_alive(a.rid):
            time.sleep(POLL)                     # it may have written it on its way out
            if os.path.exists(p):
                return 0
            say(f"round {a.rid}: the bias leader is gone without turning the HV off")
            return 4
        if time.time() >= end:
            say(f"round {a.rid}: HV not off after {a.timeout:.0f} s")
            return 4
        time.sleep(POLL)


def cmd_status(a):
    f = finished(a.rid)
    if f and f.get("reason") != "done":
        print(f.get("reason", "?"))
        return 4
    if not f and not leader_alive(a.rid):
        print("the bias leader is gone")
        return 4
    return 0


def cmd_join(a):
    write_json(member_path(a.lane), {"pid": a.pid, "slots": a.slots.split(), "done": [], "t": time.time()})
    return 0


def cmd_solo(a):
    """solo on|off: this lane biases a module alone (the Keithley lock held, no round); the
    other lanes' rounds do not wait for it meanwhile."""
    m = read_json(member_path(a.lane))
    if m:
        m["solo"] = a.state == "on"
        write_json(member_path(a.lane), m)
    return 0


def cmd_leave(a):
    m = read_json(member_path(a.lane))
    if m and int(m.get("pid", -1)) == a.pid:
        try:
            os.remove(member_path(a.lane))
        except OSError:
            pass
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--lane", default=os.environ.get("MMTS_LANE", "solo"))
    ap.add_argument("--pid", type=int, default=os.getppid())
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("join"); p.add_argument("--slots", required=True)
    sub.add_parser("leave")
    p = sub.add_parser("at"); p.add_argument("slot", choices="ABC")
    p = sub.add_parser("done"); p.add_argument("slot", choices="ABC")
    p.add_argument("--redo", default="", help="slots to do again (end-of-lane retry), e.g. 'A C'")
    p = sub.add_parser("enter"); p.add_argument("slot", choices="ABC")
    p.add_argument("--relay", type=int, required=True)
    p.add_argument("--wait", type=float, default=900.0)
    p.add_argument("--check", action="store_true", help="ask the leader for the per-module leakage check")
    p.add_argument("--serial", default="", help="the module's serial (the leader's IV budget reads its latest IV)")
    p = sub.add_parser("solo"); p.add_argument("state", choices=["on", "off"])
    p = sub.add_parser("leak"); p.add_argument("rid"); p.add_argument("target")
    p.add_argument("status", choices=["pass", "abort", "fail"]); p.add_argument("--json", default="")
    p = sub.add_parser("wait-leak"); p.add_argument("rid"); p.add_argument("--timeout", type=float, default=18000)
    p = sub.add_parser("point"); p.add_argument("rid"); p.add_argument("bv", type=step_name)
    p.add_argument("--current-a", default="")
    p.add_argument("--compliance", type=int, default=0, help="1: the Keithley said it is at its compliance")
    p = sub.add_parser("wait-point"); p.add_argument("rid"); p.add_argument("bv", type=step_name)
    p.add_argument("--timeout", type=float, default=7200)
    p = sub.add_parser("pdone"); p.add_argument("rid"); p.add_argument("bv", type=step_name)
    p.add_argument("status", choices=["ok", "fail", "retrim"])
    p = sub.add_parser("pdone-with"); p.add_argument("rid"); p.add_argument("bv", type=step_name)
    p.add_argument("status", choices=["ok", "fail", "retrim"]); p.add_argument("lanes")
    p = sub.add_parser("quit"); p.add_argument("rid")
    p = sub.add_parser("wait-pdone"); p.add_argument("rid"); p.add_argument("bv", type=step_name)
    p.add_argument("lanes"); p.add_argument("--timeout", type=float, default=7200)
    p = sub.add_parser("finish"); p.add_argument("rid"); p.add_argument("reason")
    p = sub.add_parser("status"); p.add_argument("rid")
    p = sub.add_parser("released"); p.add_argument("rid")
    p = sub.add_parser("wait-released"); p.add_argument("rid"); p.add_argument("--timeout", type=float, default=14400)
    a = ap.parse_args()

    if a.cmd == "at":
        mark_done_before(a.lane, a.slot)
        return 0
    if a.cmd == "done":
        redo = a.redo.split()
        if any(r not in ("A", "B", "C") for r in redo):
            ap.error(f"--redo takes slots A B C, got {a.redo!r}")
        mark_done(a.lane, [a.slot], redo)
        return 0
    return {"join": cmd_join, "leave": cmd_leave, "enter": cmd_enter, "leak": cmd_leak,
            "wait-leak": cmd_wait_leak, "point": cmd_point, "wait-point": cmd_wait_point,
            "pdone": cmd_pdone, "pdone-with": cmd_pdone_with, "quit": cmd_quit, "wait-pdone": cmd_wait_pdone,
            "finish": cmd_finish, "status": cmd_status, "released": cmd_released, "solo": cmd_solo,
            "wait-released": cmd_wait_released}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
