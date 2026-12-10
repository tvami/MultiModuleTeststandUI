#!/usr/bin/env python3
"""bias_watch.py: was the bias held while a point's pedestals (or trim, or leakage estimate) ran?

While a point is biased, the lane holding the Keithley appends one `hv.py peek` result per
WATCH_EVERY seconds to a file (one JSON per line: t, output, current_A, in_compliance, ...).
peek changes nothing (no pre-ramp, no *RST). A module whose leakage grows under bias can pull
the Keithley into its compliance halfway through a point (0083, 12-10: 2475 uA at 05:21, at the
compliance at 05:28) -- the set-point reading alone cannot see that.

  bias_watch.py check FILE START END [--every 10] [--wait 40] [--what "BV500 pedestals"]

Waits until a reading taken after END is in FILE (or --wait passes, or FILE.stop exists),
then looks at the readings from START to the first one after END:
  exit 0  every reading had the output on and was not at the compliance
  exit 1  a reading at the compliance (or the output off): the point did not get its voltage
  exit 2  no reading in the window (the watcher failed): unknown, the point is kept
One line on stdout says which.
"""
import argparse, json, os, sys, time


def load(path):
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return [r for r in out if isinstance(r.get("t"), (int, float))]


def hms(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("file"); p.add_argument("start", type=float); p.add_argument("end", type=float)
    p.add_argument("--every", type=float, default=10.0)
    p.add_argument("--wait", type=float, default=40.0)
    p.add_argument("--what", default="the point")
    a = ap.parse_args()

    deadline = time.time() + a.wait
    while True:
        rows = load(a.file)
        if any(r["t"] >= a.end for r in rows) or os.path.exists(a.file + ".stop") or time.time() >= deadline:
            break
        time.sleep(1.0)

    after = [r for r in rows if r["t"] >= a.end]
    stop = after[0]["t"] if after else a.end
    win = [r for r in rows if a.start - 0.5 <= r["t"] <= stop + 0.5 and r.get("status", "ok") == "ok"]
    if not win:
        print(f"bias watch {a.what}: no reading between {hms(a.start)} and {hms(a.end)} -- unknown, the point is kept")
        return 2
    bad = [r for r in win if r.get("output") is False or r.get("in_compliance")]
    curs = [abs(r["current_A"]) * 1e6 for r in win if isinstance(r.get("current_A"), (int, float))]
    top = f", highest {max(curs):.1f} uA" if curs else ""
    if bad:
        r = bad[0]
        why = ("the output was OFF" if r.get("output") is False
               else f"the Keithley at its compliance ({abs(r.get('current_A') or 0) * 1e6:.1f} uA)")
        print(f"bias watch {a.what}: {why} at {hms(r['t'])} ({len(bad)} of {len(win)} readings, "
              f"{hms(win[0]['t'])}-{hms(win[-1]['t'])}{top}) -- the bias was NOT held")
        return 1
    print(f"bias watch {a.what}: {len(win)} readings {hms(win[0]['t'])}-{hms(win[-1]['t'])}{top}, "
          f"never at the compliance")
    return 0


if __name__ == "__main__":
    sys.exit(main())
