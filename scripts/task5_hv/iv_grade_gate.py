#!/usr/bin/env python3
"""IV check before pedestals: does the module's LATEST IV hit the 1 mA limit before 500 V,
or is its IV grade F?

1. The latest IV in module_iv_test (newest date/time, any batch, iteration, temperature or
   status; rows marked INVALID are skipped): a reading at the 1 mA limit (>= 0.99 mA) at
   500 V or below pulls the module. This catches a module that went bad during a run (a
   closed-loop iteration) before any grade was written: 0083 on 12-10, graded A on 12-07,
   hit the limit at 250 V in its iteration_3 IV and pulled a whole parallel round into the
   Keithley compliance.
0. A module set aside (data/set_aside_modules.yaml, scripts/set_aside.py: e.g. corrupted
   readout) is always pulled, whatever its IV, also in dry runs and when the DB is down.
2. The IV grade (grade_modules.py / hgcal-module-testing-gui, module_qc_summary.iv_grade):
   a grade F entered by hand always pulls; a computed grade F pulls unless the module has an
   IV newer than the grade (then rule 1 decides: the latest IV wins).

run_slots_hv.sh treats a pulled module like an empty slot: no bring-up, no HV, no parallel
round, so it can neither drag a shared Keithley into its compliance nor make the other lanes
wait for it.

  iv_grade_gate.py --conf data/mmts_configurations.yaml 320MLF3TDSB0056 320MLF3TDSB0083

One line per serial, tab separated:  SERIAL  PULL|OK|UNKNOWN  reason
  PULL     the latest IV hits 1 mA at or before 500 V, or the IV grade is F (see above)
  OK       neither, or the module has no IV and no grade yet
  UNKNOWN  the database did not answer (the module runs as usual)
Read-only. Exit 0 whatever the verdicts.

Tests (no database):
  MMTS_IV_GATE_FIXTURE="SERIAL=F,SERIAL=A"      the grades
  MMTS_IV_GATE_IV_FIXTURE="SERIAL=275,SERIAL=ok" the latest IV: the voltage where it hits
      1 mA, or ok (never hits); a serial not listed has no IV. A listed IV counts as newer
      than the grade.
A dry run (MMTS_DRYRUN=1) without a fixture never touches the database.
"""
import argparse, os, sys

LIMIT_A = 0.99e-3       # the IV's 1 mA compliance: a reading at 99 % of it is "at the limit"
MAX_V = 500.0           # "before 500 V": at 500 V or below

ap = argparse.ArgumentParser()
ap.add_argument('--conf', required=True, help='mmts_configurations.yaml with DBHostname/DBDatabase/...')
ap.add_argument('serials', nargs='+')
a = ap.parse_args()


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import set_aside        # scripts/set_aside.py: the local list, read in every mode (no database)


def out(serial, verdict, why):
    aside = set_aside.get(serial)
    if aside:
        verdict, why = 'PULL', (f"set aside since {aside.get('since', '?')}: {aside.get('reason', '')} "
                                f"(scripts/set_aside.py remove {serial} puts it back)")
    print(f'{serial}\t{verdict}\t{why}')


def first_hit(program_v, meas_v, meas_i):
    """The first voltage (|V| <= 500) whose reading is at the 1 mA limit, else None."""
    volts = program_v if program_v else meas_v
    for v, i in zip(volts or [], meas_i or []):
        if v is None or i is None:
            continue
        if abs(v) <= MAX_V + 0.5 and abs(i) >= LIMIT_A:
            return abs(v)
    return None


def i_at(program_v, meas_i, target):
    for v, i in zip(program_v or [], meas_i or []):
        if v is not None and i is not None and abs(abs(v) - target) < 1:
            return abs(i)
    return None


def ua(i):
    x = i * 1e6
    return f'{x:.0f} uA' if abs(x) >= 10 else f'{x:.3g} uA'


def verdict(grade, iv):
    """grade: (g, when_txt, cur_txt, manual, ts) or None; iv: dict or None. Returns (verdict, why)."""
    g_txt = (f'IV grade {grade[0]} ({grade[1]}{grade[2]}{", entered by hand" if grade[3] else ""})'
             if grade else '')
    if iv is not None and iv['hit'] is not None:
        return 'PULL', (f"latest IV hits the 1 mA limit at {iv['hit']:g} V (before 500 V): {iv['desc']}"
                        + (f'; {g_txt}' if g_txt else ''))
    if grade and grade[0].strip().upper() == 'F':
        if grade[3] or iv is None or not iv['newer']:
            return 'PULL', g_txt
        return 'OK', f"{g_txt} -- superseded by a newer IV that stays under 1 mA up to 500 V: {iv['desc']}"
    if iv is not None:
        return 'OK', (f'{g_txt}; ' if g_txt else 'no IV grade yet; ') + f"latest IV under 1 mA up to 500 V: {iv['desc']}"
    return 'OK', g_txt or 'no IV grade yet, no IV yet'


fixture = os.environ.get('MMTS_IV_GATE_FIXTURE')
ivfix = os.environ.get('MMTS_IV_GATE_IV_FIXTURE')
if fixture is not None or ivfix is not None:
    grades = {k.upper(): v for k, v in (x.split('=', 1) for x in (fixture or '').split(',') if '=' in x)}
    ivs = {k.upper(): v for k, v in (x.split('=', 1) for x in (ivfix or '').split(',') if '=' in x)}
    for s in a.serials:
        g = grades.get(s.upper())
        grade = (g, 'fixture', '', False, None) if g else None
        iv = None
        if s.upper() in ivs:
            hv = ivs[s.upper()]
            iv = {'hit': None if hv.lower() == 'ok' else float(hv), 'newer': True, 'desc': 'IV fixture'}
        out(s, *verdict(grade, iv))
    sys.exit(0)

if os.environ.get('MMTS_DRYRUN') == '1':
    for s in a.serials:
        out(s, 'UNKNOWN', 'dry run: no database')
    sys.exit(0)

try:
    import yaml, psycopg2
    c = yaml.safe_load(open(a.conf))
    con = psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=str(c['DBPassword']),
                           host=c['DBHostname'], port=5432, connect_timeout=15)
    cur = con.cursor()
    cur.execute("set time zone 'America/Los_Angeles'")
    cur.execute("""
        SELECT DISTINCT ON (upper(module_name)) upper(module_name), iv_grade, grade_timestamp, i_at_ref_a, ref_volt_a,
               coalesce(comments_all, '') LIKE '%%User manually entered grade%%'
        FROM module_qc_summary
        WHERE upper(module_name) = ANY(%s)
        ORDER BY upper(module_name), grade_timestamp DESC NULLS LAST, mod_qc_no DESC
    """, ([s.upper() for s in a.serials],))
    latest = {r[0]: r[1:] for r in cur.fetchall()}
    cur.execute("""
        SELECT DISTINCT ON (k) k, date_test, time_test, (date_test + time_test) AS ts, program_v, meas_v, meas_i,
               iteration, batch_name, temp_c, status_desc
        FROM (SELECT replace(upper(module_name), '-', '') AS k, * FROM module_iv_test) t
        WHERE k = ANY(%s) AND coalesce(status_desc, '') NOT ILIKE '%%invalid%%'
          AND meas_i IS NOT NULL AND array_length(meas_i, 1) > 0
        ORDER BY k, date_test DESC NULLS LAST, time_test DESC NULLS LAST, mod_ivtest_no DESC
    """, ([s.upper().replace('-', '') for s in a.serials],))
    ivrows = {r[0]: r[1:] for r in cur.fetchall()}
    con.close()
except Exception as e:
    msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    for s in a.serials:
        out(s, 'UNKNOWN', f'database did not answer ({msg})')
    sys.exit(0)

for s in a.serials:
    row = latest.get(s.upper())
    grade = None
    if row is not None and row[0]:
        g, ts, i_a, v_a, manual = row
        when = f"graded {ts.strftime('%Y-%m-%d %H:%M')}" if ts else 'graded, no date'
        cur_txt = f', I({v_a:g} V) = {ua(i_a)}' if i_a is not None and v_a is not None else ''
        grade = (g, when, cur_txt, manual, ts)
    iv = None
    r = ivrows.get(s.upper().replace('-', ''))
    if r is not None:
        d, t, ts_iv, pv, mv, mi, it, batch, temp, st = r
        hit = first_hit(pv, mv, mi)
        i500 = i_at(pv, mi, 500)
        where = ', '.join(x for x in (it, f'batch {batch}' if batch else '') if x)
        desc = (f"{d} {str(t)[:5]}{', ' + where if where else ''}, {temp} C, {st}"
                + (f', I(500 V) = {ua(i500)}' if i500 is not None and hit is None else ''))
        g_ts = grade[4] if grade else None
        newer = g_ts is None or ts_iv is None or ts_iv > g_ts.replace(tzinfo=None)
        iv = {'hit': hit, 'newer': newer, 'desc': desc}
    out(s, *verdict(grade, iv))
