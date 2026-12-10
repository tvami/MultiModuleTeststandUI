#!/usr/bin/env python3
"""Closed-loop batch report: each module's IV at the four iterations and its final grade.

  batch_report.py --batch 20261202-171952      write the report
  batch_report.py --batch latest               the newest closed-loop batch
  batch_report.py --batch ... --stdout         print the text report, write no file

READ-ONLY on the database: it only reads module_iv_test, module_qc_summary and
mmts_batch_logging. The report is a local file on this PC, in the batch folder (batch_folders.py):
  /data/hep/mmts/Batches/<id>/batch_<id>.md    short, readable
  /data/hep/mmts/Batches/<id>/batch_<id>.csv   one row per module

Per iteration the IV is graded by hgcal-module-testing-gui's own single-curve grading
(DBTools.grade_iv, the module grading's rule at 500 V), computed here and not stored:
  A  I(500 V) < 100 uA        B  I(500 V) < 1 mA
  C  hits the 1 mA limit, but low current at V_dep/2 (breakdown at high voltage)
  F  hits the 1 mA limit with high current from the start of the sweep  -> IV FAIL
"1mA@NNNV" = the sweep hit the 1 mA limit at NNN V (iterations 3 and 4 go to 850 V).
The final grade is the module's latest module_qc_summary row, as it is in the database;
a grade older than the module's iteration_4 IV is flagged in the notes.
"""
import argparse
import contextlib
import csv
import io
import os
import re
import sys
import warnings
from datetime import datetime

import numpy as np
import psycopg2
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GUI_DIR = os.environ.get('AndrewModuleTestingGUI_BASE') or \
    os.path.join(ROOT, 'external_packages', 'hgcal-module-testing-gui')
BATCHES_DIR = os.environ.get('MMTS_BATCHES_DIR', os.path.join(os.environ.get('MMTS_ROOT', '/data/hep/mmts'), 'Batches'))
ITERATIONS = ('iteration_1', 'iteration_2', 'iteration_3', 'iteration_4')
LIMIT_A = 0.98e-3           ### a point at or above this is at the 1 mA compliance (DBTools.grade_iv's cut)
WARM_READOUT = ('room temperat', 'no complete cold')   ### readout_grade_def of a grade from warm pedestals


def grade_iv_function():
    """DBTools.grade_iv, so the per-iteration grade follows the package; None if it cannot load."""
    cwd = os.getcwd()
    try:
        os.chdir(GUI_DIR)
        sys.path.insert(0, GUI_DIR)
        os.environ.setdefault('MPLBACKEND', 'Agg')
        warnings.filterwarnings('ignore', category=RuntimeWarning)
        with contextlib.redirect_stdout(io.StringIO()):
            import DBTools
        return DBTools.grade_iv
    except Exception as e:
        print(f'batch report: hgcal-module-testing-gui DBTools.grade_iv not available ({e}); '
              'per-iteration grades left as ?', file=sys.stderr)
        return None
    finally:
        os.chdir(cwd)


def connect(conf):
    c = yaml.safe_load(open(conf))
    con = psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=str(c['DBPassword']),
                           host=c['DBHostname'], port=5432, connect_timeout=15)
    con.set_session(readonly=True)          ### this report never writes to the database
    con.cursor().execute("set time zone 'America/Los_Angeles'")
    return con


def latest_batch(cur):
    cur.execute("""SELECT batch_name FROM mmts_batch_logging
                    WHERE description LIKE '%closed-loop test started%'
                    ORDER BY log_timestamp DESC LIMIT 1""")
    r = cur.fetchone()
    return r[0] if r else None


def station_key(st):
    """MMTS_2L < MMTS_2C < MMTS_2R < MMTS_3L ..."""
    m = re.match(r'.*?(\d+)([LCR])$', st or '')
    return (int(m.group(1)), 'LCR'.index(m.group(2))) if m else (99, 9)


def fetch_ivs(cur, batch):
    """{module: {'station': .., iteration: row}}, the latest row of each module and iteration."""
    cur.execute("""SELECT module_name, station_name, iteration, temp_c, date_test, time_test,
                          program_v, meas_v, meas_i, meas_r
                     FROM module_iv_test WHERE batch_name = %s
                    ORDER BY date_test, time_test""", (batch,))
    mods = {}
    for name, st, it, temp, d, t, pv, mv, mi, mr in cur.fetchall():
        m = mods.setdefault(name, {'station': st})
        m['station'] = st or m['station']
        m[it] = dict(temp=temp, when=datetime.combine(d, t), pv=pv or [], mv=mv or [], mi=mi or [], mr=mr or [])
    return mods


def iv_result(row, serial, grade_iv):
    """grade, I(500 V) in uA (None if not reached), voltage of the first 1 mA point (None)."""
    n = min(len(row['pv']), len(row['mv']), len(row['mi']))
    pv = np.abs(np.array(row['pv'][:n], dtype=float))
    mi = np.abs(np.array(row['mi'][:n], dtype=float))
    i500 = float(mi[pv == 500][0]) * 1e6 if np.any(pv == 500) else None
    at_limit = np.nonzero(mi >= LIMIT_A)[0]
    limit_v = float(pv[at_limit[0]]) if len(at_limit) else None
    grade = '?'
    if grade_iv and n:
        mr = list(row['mr'])[:n] + [0.0] * max(0, n - len(row['mr']))
        data = np.column_stack([row['pv'][:n], row['mv'][:n], row['mi'][:n], mr]).astype(float)
        try:
            grade = grade_iv(data, serial) or '?'
        except Exception:
            grade = '?'
    return grade, i500, limit_v


def fmt_ua(x):
    return '' if x is None else (f'{x:.2g}' if x < 10 else f'{x:.0f}')


def iv_cell(res):
    if res is None:
        return '-'
    grade, i500, limit_v = res
    parts = [grade]
    if grade not in ('F', 'C') and i500 is not None:
        parts.append(fmt_ua(i500))
    if limit_v is not None:
        parts.append(f'1mA@{limit_v:.0f}V')
    return ' '.join(parts)


def fetch_grades(cur, serials):
    cur.execute("""SELECT DISTINCT ON (module_name) module_name, final_grade, iv_grade, readout_grade,
                          count_bad_cells, grade_timestamp, coalesce(readout_grade_def, ''),
                          coalesce(comments_all, '') LIKE '%%User manually entered grade%%'
                     FROM module_qc_summary WHERE module_name = ANY(%s)
                    ORDER BY module_name, grade_timestamp DESC NULLS LAST, mod_qc_no DESC""", (list(serials),))
    return {r[0]: dict(final=r[1], iv=r[2], readout=r[3], bad=r[4], when=r[5], readout_def=r[6], manual=r[7])
            for r in cur.fetchall()}


def batch_log(cur, batch):
    cur.execute("""SELECT log_timestamp, description, cycle_count FROM mmts_batch_logging
                    WHERE batch_name = %s ORDER BY log_timestamp""", (batch,))
    rows = cur.fetchall()
    if not rows:
        return None
    done = any('Test completed successfully' in (d or '') for _, d, _ in rows)
    errors = [d.strip() for _, d, _ in rows if d and '[ERROR]' in d]
    return dict(start=rows[0][0], end=rows[-1][0], done=done, last_error=errors[-1] if errors else '',
                cycles=max((c or 0) for _, _, c in rows))


def stale(mod, grade):
    """True if the module has an iteration_4 IV newer than its latest grade."""
    it4 = mod.get('iteration_4')
    return bool(it4) and (grade is None or grade['when'] is None or grade['when'] < it4['when'])


def build(mods, grades, grade_iv):
    """One dict per module, in station order."""
    rows = []
    for serial in sorted(mods, key=lambda s: (station_key(mods[s]['station']), s)):
        m = mods[serial]
        g = grades.get(serial)
        res = {it: iv_result(m[it], serial, grade_iv) if it in m else None for it in ITERATIONS}
        fails = [str(k + 1) for k, it in enumerate(ITERATIONS) if res[it] and res[it][0] == 'F']
        breakdowns = [str(k + 1) for k, it in enumerate(ITERATIONS) if res[it] and res[it][0] == 'C']
        limits = [f'it{k + 1} {res[it][2]:.0f} V' for k, it in enumerate(ITERATIONS)
                  if res[it] and res[it][2] is not None and res[it][0] not in ('F', 'C')]
        notes = []
        if g is None:
            notes.append('not graded')
        else:
            if stale(m, g):
                notes.append(f'latest grade ({g["when"]:%Y-%m-%d %H:%M}) is older than the iteration_4 IV')
            if any(w in g['readout_def'] for w in WARM_READOUT):
                notes.append('readout graded from warm pedestals')
            if g['manual']:
                notes.append('grade entered by hand')
        missing = [str(k + 1) for k, it in enumerate(ITERATIONS) if it not in m]
        if missing:
            notes.append(f'no IV at iteration {",".join(missing)}')
        rows.append(dict(serial=serial, station=m['station'] or '', res=res, fails=fails,
                         breakdowns=breakdowns, limits=limits, grade=g, notes=notes))
    return rows


def iteration_headers(mods):
    out = []
    for k, it in enumerate(ITERATIONS):
        temps, vmax = set(), 0
        for m in mods.values():
            if it in m:
                temps.add(str(m[it]['temp']).strip())
                if len(m[it]['pv']):
                    vmax = max(vmax, int(max(abs(float(v)) for v in m[it]['pv'])))
        t = '/'.join(sorted(temps)) if temps else '?'
        out.append(f'It{k + 1} {t}C {vmax}V' if vmax else f'It{k + 1}')
    return out


def table(header, body):
    w = [max(len(str(x)) for x in col) for col in zip(header, *body)]
    line = lambda r: '| ' + ' | '.join(str(x).ljust(n) for x, n in zip(r, w)) + ' |'
    return '\n'.join([line(header), '|' + '|'.join('-' * (n + 2) for n in w) + '|'] + [line(r) for r in body])


def text_report(batch, rows, mods, blog):
    L = [f'# MMTS batch {batch}', '']
    if blog:
        status = 'completed' if blog['done'] else 'did NOT complete'
        L.append(f'Run {blog["start"]:%Y-%m-%d %H:%M} -> {blog["end"]:%Y-%m-%d %H:%M}, {status}, '
                 f'{len(rows)} modules, {blog["cycles"]} thermal cycles.')
        if not blog['done'] and blog['last_error']:
            L.append(f'Last error: {blog["last_error"]}')
    else:
        L.append(f'{len(rows)} modules (no batch log found).')
    L.append(f'Report written {datetime.now():%Y-%m-%d %H:%M}.')
    L.append('')

    finals = {}
    for r in rows:
        k = (r['grade'] or {}).get('final') or 'not graded'
        finals[k] = finals.get(k, 0) + 1
    order = sorted(finals, key=lambda k: (k == 'not graded', k))
    L.append('Final grades: ' + ', '.join(f'{k} {finals[k]}' for k in order))
    L.append('')

    L.append('## IV problems')
    problems = []
    for r in rows:
        who = f'{r["serial"]} ({r["station"]})'
        fg = (r['grade'] or {}).get('final') or 'not graded'
        if r['fails']:
            first = int(r['fails'][0])
            passed = [str(k + 1) for k, it in enumerate(ITERATIONS[:first - 1]) if r['res'][it]]
            was = f' (passed iteration {",".join(passed)})' if passed else ''
            problems.append(f'- {who}: IV FAIL at iteration {", ".join(r["fails"])}{was}. Final grade {fg}.')
        if r['breakdowns']:
            problems.append(f'- {who}: breakdown, 1 mA limit before 500 V (grade C) at iteration '
                            f'{", ".join(r["breakdowns"])}. Final grade {fg}.')
        if r['limits']:
            problems.append(f'- {who}: hit the 1 mA limit above 500 V: {", ".join(r["limits"])}. Final grade {fg}.')
    L += problems or ['- none: every module passed the IV at all iterations.']
    L.append('')

    noted = [r for r in rows if r['notes']]
    if noted:
        L.append('## Notes')
        L += [f'- {r["serial"]}: {"; ".join(r["notes"])}' for r in noted]
        L.append('')

    L.append('## Modules')
    L.append('Each iteration: IV grade at 500 V and I(500 V) in uA; 1mA@V = hit the 1 mA limit at that voltage.')
    L.append('')
    head = ['Module', 'Station'] + iteration_headers(mods) + ['IV', 'Readout', 'FINAL']
    body = []
    for r in rows:
        g = r['grade'] or {}
        ro = g.get('readout') or '-'
        if g.get('bad') is not None:
            ro += f' ({g["bad"]} bad)'
        body.append([r['serial'], r['station']] + [iv_cell(r['res'][it]) for it in ITERATIONS]
                    + [g.get('iv') or '-', ro, g.get('final') or '-'])
    L.append(table(head, body))
    L.append('')
    return '\n'.join(L)


def write_csv(path, batch, rows):
    with open(path, 'w', newline='') as f:
        w = csv.writer(f)
        head = ['batch', 'module', 'station']
        for k in range(4):
            head += [f'it{k + 1}_grade', f'it{k + 1}_i500_uA', f'it{k + 1}_1mA_at_V']
        head += ['iv_fail_iterations', 'final_grade', 'iv_grade', 'readout_grade', 'bad_cells', 'graded_at', 'notes']
        w.writerow(head)
        for r in rows:
            g = r['grade'] or {}
            line = [batch, r['serial'], r['station']]
            for it in ITERATIONS:
                res = r['res'][it]
                line += ['', '', ''] if res is None else \
                    [res[0], '' if res[1] is None else f'{res[1]:.4g}', '' if res[2] is None else f'{res[2]:.0f}']
            line += [' '.join(r['fails']), g.get('final') or '', g.get('iv') or '', g.get('readout') or '',
                     '' if g.get('bad') is None else g['bad'],
                     '' if g.get('when') is None else f'{g["when"]:%Y-%m-%d %H:%M}', '; '.join(r['notes'])]
            w.writerow(line)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--batch', required=True, help="batch name (e.g. 20261202-171952) or 'latest'")
    ap.add_argument('--conf', default=os.path.join(ROOT, 'data', 'mmts_configurations.yaml'))
    ap.add_argument('--stdout', action='store_true', help='print the text report, write no file')
    ap.add_argument('--out', help=f'output folder (default {BATCHES_DIR}/<batch>)')
    a = ap.parse_args()

    con = connect(a.conf)
    try:
        cur = con.cursor()
        batch = latest_batch(cur) if a.batch == 'latest' else a.batch
        if not batch:
            print('batch report: no closed-loop batch found')
            return 1
        mods = fetch_ivs(cur, batch)
        if not mods:
            print(f'batch report: batch {batch} has no IV in module_iv_test, nothing to report')
            return 1
        grades = fetch_grades(cur, mods)
        blog = batch_log(cur, batch)
    finally:
        con.close()

    rows = build(mods, grades, grade_iv_function())
    text = text_report(batch, rows, mods, blog)
    if a.stdout:
        print(text)
        return 0
    out = a.out or os.path.join(BATCHES_DIR, batch)
    os.makedirs(out, exist_ok=True)
    md = os.path.join(out, f'batch_{batch}.md')
    cv = os.path.join(out, f'batch_{batch}.csv')
    with open(md, 'w') as f:
        f.write(text)
    write_csv(cv, batch, rows)
    print(f'batch report: {md}')
    print(f'batch report: {cv}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
