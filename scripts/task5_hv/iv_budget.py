#!/usr/bin/env python3
"""iv_budget.py: before a parallel round is biased, will the modules' summed current fit?

Each member's current at each bias point is predicted from its LATEST IV in module_iv_test
(newest date/time, INVALID rows skipped; the same row iv_grade_gate.py reads). While the
predicted sum at any point is over the budget (90% of the Keithley compliance), the module
with the highest predicted current there is taken out: it runs ALONE after the round instead
of pulling the whole round into the compliance (12-10: 0083 cost every B-slot module its
first try, twice).

  iv_budget.py --conf data/mmts_configurations.yaml --budget-ua 2250 --bv "1 300 500 850" \\
               S2=320ML53TDSB0088 S3=320ML53TDSB0091 ...

Which IV: with --temp T, the newest IV taken within 10 C of T (a warm IV says little about a
cold run: 0089 drew 875 uA at 850 V warm, 665 uA cold), else the newest of all. The newest IV
still counts too when it hits the 1 mA limit at or below the round's highest bias point (a
module damaged since, as 0083 on 12-10): then the module is over the budget by itself. A module
that only drifts up during the round is caught by the per-point compliance flag and the bias
watch. Prediction at V: linear between the IV's points; above the
IV's last point (an IV to 500 V, pedestals to 850 V) the last current scaled up with V (at least
proportional), marked "extrapolated". A reading at the IV's 1 mA limit (>= 0.99 mA) at or below
V is a floor, not a value: that module counts as over the budget by itself at V ("at the IV
limit"). A module without an IV counts 0 (and is said so).

Output (stdout):
  member LANE SERIAL I(bv1)/I(bv2)/... uA (the IV it came from)
  sum BV300 123 uA, BV500 456 uA ... of N modules, budget B uA
  alone LANE SERIAL reason          (one per module taken out)
  keep LANE LANE ...
Read-only. Exit 0 whatever the verdict; a database that does not answer keeps everyone
(line "unknown ...").

Tests: MMTS_IV_BUDGET_FIXTURE="SERIAL=300:100/500:800/850:2000,SERIAL2=..." (V:uA points), no database.
"""
import argparse, os, sys


IV_LIMIT_A = 0.99e-3
OVER = float('inf')


def predict(pts, v):
    """pts: [(V, A)]. -> (A, extrapolated); A is inf when the IV sat at its 1 mA limit at or below V."""
    pts = [(abs(a), abs(b)) for a, b in pts if a is not None and b is not None]
    if not pts:
        return 0.0, False
    pts.sort()
    if any(i >= IV_LIMIT_A and pv <= v + 0.5 for pv, i in pts):
        return OVER, False
    if v <= pts[0][0]:
        return pts[0][1] * (v / pts[0][0] if pts[0][0] > 0 else 1.0), False
    for (v0, i0), (v1, i1) in zip(pts, pts[1:]):
        if v0 <= v <= v1:
            return i0 + (i1 - i0) * (v - v0) / (v1 - v0) if v1 > v0 else i1, False
    vl, il = pts[-1]
    lin = il
    if len(pts) >= 2:
        vp, ip = pts[-2]
        if vl > vp:
            lin = il + (il - ip) * (v - vl) / (vl - vp)
    return max(lin, il * v / vl if vl > 0 else il), True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--conf', required=True)
    ap.add_argument('--budget-ua', type=float, required=True)
    ap.add_argument('--bv', required=True, help='bias points in V, space separated')
    ap.add_argument('--temp', type=float, default=None, help='the pedestal temperature (C): prefer an IV within 10 C')
    ap.add_argument('members', nargs='*', help='LANE=SERIAL')
    a = ap.parse_args()
    bvs = sorted({abs(float(x)) for x in a.bv.replace(',', ' ').split() if x.strip()})   # '1 300 500' or '1,300,500'
    mem = [m.split('=', 1) for m in a.members if '=' in m]
    if not mem:
        print('keep')
        return 0

    ivs, src = {}, {}
    fix = os.environ.get('MMTS_IV_BUDGET_FIXTURE')
    if fix is not None:
        for item in (x for x in fix.split(',') if '=' in x):
            s, spec = item.split('=', 1)
            pts = []
            for p in spec.split('/'):
                v, i = p.split(':')
                pts.append((float(v), float(i) * 1e-6))
            ivs[s.upper()] = [pts]
            src[s.upper()] = 'fixture'
    elif os.environ.get('MMTS_DRYRUN') == '1':
        print('unknown dry run: no database, every module joins')
        print('keep ' + ' '.join(l for l, _ in mem))
        return 0
    else:
        try:
            import yaml, psycopg2
            c = yaml.safe_load(open(a.conf))
            con = psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=str(c['DBPassword']),
                                   host=c['DBHostname'], port=5432, connect_timeout=15)
            cur = con.cursor()
            cur.execute("set time zone 'America/Los_Angeles'")
            cur.execute("""
                SELECT k, program_v, meas_v, meas_i, date_test, time_test, iteration, temp_c
                FROM (SELECT replace(upper(module_name), '-', '') AS k, * FROM module_iv_test) t
                WHERE k = ANY(%s) AND coalesce(status_desc, '') NOT ILIKE '%%invalid%%'
                  AND meas_i IS NOT NULL AND array_length(meas_i, 1) > 0
                ORDER BY k, date_test DESC NULLS LAST, time_test DESC NULLS LAST, mod_ivtest_no DESC
            """, ([s.upper().replace('-', '') for _, s in mem],))

            def tnum(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return None
            rows = {}
            for r in cur.fetchall():                                  # newest first
                rows.setdefault(r[0], []).append(r)
            vmax = max(bvs) if bvs else 0.0

            def hits_limit(r):
                pts = zip((r[1] if r[1] else r[2]) or [], r[3] or [])
                return any(v is not None and i is not None and abs(i) >= IV_LIMIT_A and abs(v) <= vmax + 0.5
                           for v, i in pts)
            for k, rs in rows.items():
                near = None
                if a.temp is not None:
                    near = next((r for r in rs if tnum(r[7]) is not None and abs(tnum(r[7]) - a.temp) <= 10), None)
                if near is None:
                    picks = [(rs[0], 'newest' + ('' if a.temp is None else f', none within 10 C of {a.temp:g} C'))]
                else:
                    picks = [(near, 'newest' if near is rs[0] else f'newest within 10 C of {a.temp:g} C')]
                    if near is not rs[0] and hits_limit(rs[0]):
                        picks.append((rs[0], f'newest, at the 1 mA limit by {vmax:g} V'))
                ivs[k] = [list(zip((r[1] if r[1] else r[2]) or [], r[3] or [])) for r, _ in picks]
                src[k] = ' + '.join(f"{r[4]} {str(r[5])[:5]} {r[6] or ''} {r[7]} C ({why})".replace('  ', ' ')
                                    for r, why in picks)
            con.close()
        except Exception as e:
            msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            print(f'unknown the database did not answer ({msg}): every module joins')
            print('keep ' + ' '.join(l for l, _ in mem))
            return 0

    pred = {}
    for lane, s in mem:
        pts = ivs.get(s.upper().replace('-', ''))
        if pts is None:
            pred[lane] = {v: (0.0, False) for v in bvs}
            print(f'member {lane} {s} no IV in the database: counted 0')
            continue
        # several IVs (the newest, and the newest near the run's temperature): the higher prediction
        pred[lane] = {v: max((predict(p, v) for p in pts), key=lambda x: x[0]) for v in bvs}
        vals = '/'.join(('LIMIT' if pred[lane][v][0] == OVER else f'{pred[lane][v][0] * 1e6:.3g}')
                        + ('*' if pred[lane][v][1] else '') for v in bvs)
        print(f'member {lane} {s} {vals} uA at {"/".join(f"{v:g}" for v in bvs)} V '
              f'(IV {src.get(s.upper().replace("-", ""), "?")}; * extrapolated, LIMIT = at the IV\'s 1 mA limit)')

    keep = [l for l, _ in mem]
    serial = dict(mem)
    budget = a.budget_ua * 1e-6
    out = []
    while True:
        over = None
        for v in bvs:
            tot = sum(pred[l][v][0] for l in keep)
            if tot > budget and len(keep) > 1:
                over = v
                break
        if over is None:
            break
        worst = max(keep, key=lambda l: pred[l][over][0])
        tot = sum(pred[l][over][0] for l in keep)
        alone_txt = ('at its IV\'s 1 mA limit' if pred[worst][over][0] == OVER
                     else f'{pred[worst][over][0] * 1e6:.0f} uA' + (' (extrapolated)' if pred[worst][over][1] else ''))
        tot_txt = '' if tot == OVER else f' ({tot * 1e6:.0f} uA)'
        out.append((worst, f'the IVs add up to more than{tot_txt} the {a.budget_ua:g} uA parallel budget at {over:g} V; '
                           f'this module alone {alone_txt}'))
        keep.remove(worst)
    def fmt(x):
        return 'LIMIT' if x == OVER else f'{x * 1e6:.3g} uA'
    sums = ', '.join(f'BV{v:g} {fmt(sum(pred[l][v][0] for l in keep))}' for v in bvs)
    print(f'sum {sums} of {len(keep)} modules (from their IVs), budget {a.budget_ua:g} uA')
    for lane, why in out:
        print(f'alone {lane} {serial[lane]} {why}')
    print('keep ' + ' '.join(keep))
    return 0


if __name__ == '__main__':
    sys.exit(main())
