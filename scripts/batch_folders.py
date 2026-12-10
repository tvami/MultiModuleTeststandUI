#!/usr/bin/env python3
"""Batch view of the pedestal data: Batches/<batch>/<shelf>/<module>/<label>/ with LINKS into Results/.

  batch_folders.py            (re)build every batch folder, refresh the reports of changed batches
  batch_folders.py --dry-run  print what would change, touch nothing
  batch_folders.py --no-report

Results/ is not touched: data keep being written to Results/<module>/... as before, the GUI
Gallery and the database upload keep reading it there. This script only makes symbolic links
(and the batch reports) under BATCHES_DIR (default /data/hep/mmts/Batches):

  Batches/20261202-171952/
      batch_20261202-171952.md / .csv            batch_report.py (IV per iteration, final grade)
      S5/320MLF3TDSB0080/
          ped/  iteration_3/  iteration_4/          the GUI's label flag (lower case)
          iteration_3/
              20261203_150835_delay_scan -> Results/320MLF3TDSB0080/MuxA/delay_scan/20261203_150835
              20261203_150929_BV300 -> .../MuxA_iteration_3_BV300/pedestal_run/run_20261203_150929
              20261203_151027_trim_vrefinv_scan -> .../MuxA_iteration_3_trim/vrefinv_scan/run_...
              20261203_151305_trimmed_BV1 -> .../MuxA_iteration_3_trimmed_BV1/pedestal_run/run_...
              hexmaps/adc_mean_BV0001_iteration_3_trimmed_run_20261203_151305.png -> Results/.../hexmaps/...

Which batch a run belongs to: the pedestal runs do not carry the batch, so a run of module M goes
to the closed-loop batch of M (module_iv_test.batch_name) nearest in time: inside the batch's span
(batch start .. its last IV), or the closest one before/after it (warm pedestals just before the
batch, iteration_4 pedestals and retakes after it). Runs more than MAX_GAP_H hours from every
batch of the module stay out. The shelf is the module's IV station in that batch (MMTS_5L -> S5).

Read-only on the database. Only symbolic links are ever removed here (a link that no longer
belongs, e.g. after a new batch moved a run); real files are never deleted.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta

import psycopg2
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MMTS_ROOT = os.environ.get('MMTS_ROOT', '/data/hep/mmts')
RESULTS_DIR = os.environ.get('RESULTS_DIR', os.path.join(MMTS_ROOT, 'Results'))
BATCHES_DIR = os.environ.get('MMTS_BATCHES_DIR', os.path.join(MMTS_ROOT, 'Batches'))
MAX_GAP_H = float(os.environ.get('MMTS_BATCH_MAX_GAP_H', '72'))
DELAY_SCAN_H = 3            ### a delay scan goes with the module's next labelled run within this many hours
SERIAL_RE = re.compile(r'^320[A-Z0-9]{8,14}$')
BATCH_RE = re.compile(r'^\d{8}-\d{6}$')
TS_RE = re.compile(r'^(?:run_)?(\d{8}_\d{6})(?:_(.+))?$')   ### run_<ts>[_suffix], e.g. the leakage estimate's run_<ts>_beforeIDACs_BV500_..


def connect(conf):
    c = yaml.safe_load(open(conf))
    con = psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=str(c['DBPassword']),
                           host=c['DBHostname'], port=5432, connect_timeout=15)
    con.set_session(readonly=True)
    con.cursor().execute("set time zone 'America/Los_Angeles'")
    return con


def batch_spans(cur):
    """{serial: [(batch, start, end, shelf)]}: each closed-loop batch a module was in."""
    cur.execute("""SELECT batch_name, min(log_timestamp) FROM mmts_batch_logging GROUP BY batch_name""")
    log_start = {b: t for b, t in cur.fetchall()}
    cur.execute("""SELECT module_name, batch_name, min(date_test + time_test), max(date_test + time_test),
                          (array_agg(station_name ORDER BY date_test, time_test))[1],
                          bool_or(iteration IN ('iteration_2', 'iteration_3', 'iteration_4'))
                     FROM module_iv_test WHERE batch_name IS NOT NULL
                    GROUP BY module_name, batch_name""")
    spans = {}
    for serial, batch, first, last, station, past_it1 in cur.fetchall():
        if not BATCH_RE.match(batch or ''):
            continue
        start = min(t for t in (first, log_start.get(batch)) if t is not None)
        m = re.search(r'(\d+)[LCR]$', station or '')
        shelf = f'S{m.group(1)}' if m else 'S_unknown'
        spans.setdefault(serial, []).append((batch, start, last, shelf, past_it1))
    ### a batch stopped after iteration_1 (aborted, then restarted under a new name) gets no runs,
    ### unless it is the module's latest batch (a batch still in its first iteration)
    for serial, lst in spans.items():
        lst.sort(key=lambda s: s[1])
        spans[serial] = [s[:4] for k, s in enumerate(lst) if s[4] or k == len(lst) - 1]
    return spans


def nearest_batch(t, spans):
    best, best_gap = None, None
    for batch, start, end, shelf in spans:
        gap = 0 if start <= t <= end else min(abs((t - start).total_seconds()), abs((t - end).total_seconds()))
        if best_gap is None or gap < best_gap or (gap == best_gap and start > best[1]):
            best, best_gap = (batch, start, end, shelf), gap
    if best is None or best_gap > MAX_GAP_H * 3600:
        return None
    return best


def split_label(sub):
    """'MuxA_iteration_3_trimmed_BV300_2' -> ('iteration_3', 'trimmed_BV300_2'); 'MuxA' -> (None, '').

    The label is the GUI's label flag, lower case (so 'Iteration_4' and 'iteration_4' share a folder);
    its trimmed runs (<label>_trimmed_BV..), trim scans (<label>_trim) and leakage current
    estimates (<label>_ileak) go with it."""
    rest = re.sub(r'^Mux[A-Z]_?', '', sub)
    for pat in (r'^(.+?)_(trimmed_BV\d+(?:_\d+)?)$', r'^(.+?)_(BV\d+(?:_\d+)?)$', r'^(.+?)_(trim)$',
                r'^(.+?)_(ileak)$'):
        m = re.match(pat, rest)
        if m:
            return m.group(1).lower(), m.group(2)
    return (rest.lower() or None), ''


def module_runs(serial):
    """[(time, label, link name, target dir)] of every run folder of a module in Results.

    A delay scan has no label of its own (Mux<slot>/delay_scan/): it goes with the next labelled
    run of the module within DELAY_SCAN_H hours (the run it was the bring-up for), else 'other'.
    A leakage current estimate (Mux<slot>_<label>_ileak/) gives <ts>_ileak_before, <ts>_ileak_inputdac_scan,
    <ts>_ileak_after (a scan rejected for lost points: .._REJECTED), and 'leakage_estimate', a link to
    the estimate's folder (its plots and leakage_estimate.csv)."""
    out = []
    est = {}
    for d in glob.glob(os.path.join(RESULTS_DIR, serial, '*', '*', '*')):
        sub, kind, leaf = d.split(os.sep)[-3:]
        m = TS_RE.match(leaf)
        if not m or not os.path.isdir(d):
            continue
        t = datetime.strptime(m.group(1), '%Y%m%d_%H%M%S')
        label, tail = split_label(sub)
        suffix = m.group(2) or ''
        if tail == 'ileak':
            step = ('before' if 'beforeIDACs' in suffix else 'after' if 'afterIDACs' in suffix else
                    'inputdac_scan' if kind == 'inputdac_scan' else kind)
            tail = f'ileak_{step}' + ('_REJECTED' if suffix.endswith('REJECTED') else '')
            folder = os.path.dirname(os.path.dirname(d))
            if folder not in est or t > est[folder][0]:
                est[folder] = (t, label)
        else:
            if kind != 'pedestal_run':
                tail = f'{tail}_{kind}' if tail else kind
            if suffix:
                tail = f'{tail}_{suffix}' if tail else suffix
        out.append([t, label, f'{m.group(1)}_{tail}' if tail else m.group(1), d])
    for folder, (t, label) in est.items():
        out.append([t, label, 'leakage_estimate', folder])
    out.sort(key=lambda r: r[0])
    labelled = [r for r in out if r[1]]
    for r in out:
        if r[1] is None:
            nxt = next((x for x in labelled if x[0] >= r[0]), None)
            r[1] = nxt[1] if nxt and (nxt[0] - r[0]).total_seconds() <= DELAY_SCAN_H * 3600 else 'other'
    return [tuple(r) for r in out]


def module_hexmaps(serial):
    """{run name: [png paths]} from Results/<serial>/hexmaps/conditions.jsonl."""
    base = os.path.join(RESULTS_DIR, serial, 'hexmaps')
    out = {}
    try:
        with open(os.path.join(base, 'conditions.jsonl')) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                for fname in (r.get('files') or {}).values():
                    p = os.path.join(base, fname)
                    if os.path.isfile(p):
                        out.setdefault(r.get('run', ''), []).append(p)
    except OSError:
        pass
    return out


def wanted_links(spans):
    """{module folder: {link path: target}} for every module in Results with a batch."""
    want = {}
    for serial in sorted(os.listdir(RESULTS_DIR)):
        if not SERIAL_RE.match(serial) or serial not in spans:
            continue
        pngs = module_hexmaps(serial)
        for t, label, name, target in module_runs(serial):
            b = nearest_batch(t, spans[serial])
            if not b:
                continue
            folder = os.path.join(BATCHES_DIR, b[0], b[3], serial, label)
            links = want.setdefault(folder, {})
            links[os.path.join(folder, name)] = target
            run = os.path.basename(target)
            for p in pngs.get(run, []) if run.startswith('run_') else []:
                links[os.path.join(folder, 'hexmaps', os.path.basename(p))] = p
    return want


def existing_links():
    """{link path: target} of every symbolic link under BATCHES_DIR."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(BATCHES_DIR):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            if os.path.islink(p):
                out[p] = os.readlink(p)
    return out


def remove_empty_dirs(top):
    for dirpath, dirnames, filenames in os.walk(top, topdown=False):
        if dirpath != top and not os.listdir(dirpath):
            os.rmdir(dirpath)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--conf', default=os.path.join(ROOT, 'data', 'mmts_configurations.yaml'))
    ap.add_argument('--dry-run', action='store_true', help='print what would change, touch nothing')
    ap.add_argument('--no-report', action='store_true', help='do not refresh the batch reports')
    a = ap.parse_args()

    if not os.path.isdir(RESULTS_DIR):
        print(f'batch folders: {RESULTS_DIR} not found')
        return 1
    con = connect(a.conf)
    try:
        spans = batch_spans(con.cursor())
    finally:
        con.close()

    want = {}
    for links in wanted_links(spans).values():
        want.update(links)
    have = existing_links()
    add = {p: t for p, t in want.items() if have.get(p) != t}
    drop = [p for p in have if p not in want]
    batch_of = lambda p: os.path.relpath(p, BATCHES_DIR).split(os.sep)[0]
    changed = {batch_of(p) for p in list(add) + drop}
    batches = sorted({batch_of(p) for p in want})
    no_report = [b for b in batches if not os.path.exists(os.path.join(BATCHES_DIR, b, f'batch_{b}.md'))]

    if a.dry_run:
        for p in drop:
            print(f'remove link {p}')
        for p, t in sorted(add.items()):
            print(f'link {p} -> {t}')
        print(f'batch folders: {len(want)} links in {len(batches)} batches; '
              f'would add {len(add)}, remove {len(drop)}')
        return 0

    for p in drop:
        os.unlink(p)
    for p, t in add.items():
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.islink(p):
            os.unlink(p)
        os.symlink(t, p)
    if drop:
        for b in {batch_of(p) for p in drop}:
            remove_empty_dirs(os.path.join(BATCHES_DIR, b))
    print(f'batch folders: {BATCHES_DIR}: {len(want)} links in {len(batches)} batches '
          f'(added {len(add)}, removed {len(drop)})')

    if not a.no_report:
        for b in sorted(changed | set(no_report)):
            if b not in batches:
                continue
            subprocess.run([sys.executable, os.path.join(HERE, 'batch_report.py'), '--conf', a.conf,
                            '--batch', b, '--out', os.path.join(BATCHES_DIR, b)], timeout=300)
    return 0


if __name__ == '__main__':
    sys.exit(main())
