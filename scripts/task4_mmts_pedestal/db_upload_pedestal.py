#!/usr/bin/env python3
"""db_upload_pedestal.py: MMTS pedestal runs into the local database.

Per run, the same two rows the single-module stand writes:
  module_pedestal_test   the per-channel summary of pedestal_run0.root, dead/noisy cells,
                         bias, trim voltage, leakage, conditions, inspector, trophy, station
  module_pedestal_plots  the adc_mean/adc_stdd hexmaps and the per-chip noise, pedestal and
                         total-noise plots (compressed like DBTools.compress_png)
The row building, geometry mapping and dead/noisy rules are the module-testing GUI's
(DBTools, PostgresTools, hexmap), so these rows read like the single-module stand's.

Which runs: those the task5 runner archived in Results/<serial>/hexmaps/conditions.jsonl
(every bias point and the untrimmed reference). A run whose .root or hexmaps do not exist
did not run and is skipped; so is a short run (fewer than --min-events per channel).

Where the rest comes from:
  conditions.jsonl                    bias, leakage, temperature, humidity, lane, run tag
  logs/lanes/<lane>/<runtag>.json     trophy boards (Configure form); inspector and module
                                      status too, unless MMTS_bench.db sets them (it does)
  logs/lanes/<lane>/<runtag>.log      the compliance and the trim voltage of that run
  logs/hv_parallel/rounds/P.*         how many modules shared the Keithley (parallel bias)

Never twice: <run>/db_upload.json records what went in, and the database is asked for a
row with the same module, date and time before anything is inserted.

  db_upload_pedestal.py --runtag S3_20261202_170126 --dry-run     # show, touch nothing
  db_upload_pedestal.py --serial 320MLF3TDSB0050                  # backfill one module
  db_upload_pedestal.py --auto --lane S3 --runtag ...             # from the runner; obeys
                                                                  # MMTS_bench.db.upload
Run it with the bench venv (uproot, asyncpg); db_upload.sh does that.
"""
import argparse
import datetime as dt
from decimal import Decimal
import fcntl
import glob
import io
import json
import os
import re
import sys
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CONF = os.environ.get('MMTS_CONF', os.path.join(ROOT, 'data', 'mmts_configurations.yaml'))
GUI_DIR = os.environ.get('AndrewModuleTestingGUI_BASE') or \
    os.path.join(ROOT, 'external_packages', 'hgcal-module-testing-gui')
LANES_DIR = os.path.join(ROOT, 'logs', 'lanes')
ROUNDS_DIR = os.path.join(ROOT, 'logs', 'hv_parallel', 'rounds')
POS = {'A': 'L', 'B': 'C', 'C': 'R'}
MARKER = 'db_upload.json'
PED_TABLE, PLOT_TABLE = 'module_pedestal_test', 'module_pedestal_plots'

DBTools = PostgresTools = add_mapping = create_masks = uproot = None   # loaded on demand


def say(msg):
    print(f'db upload: {msg}', flush=True)


def load_gui_tools():
    """DBTools and friends read configuration.yaml and hexmap/ relative to the GUI directory."""
    global DBTools, PostgresTools, add_mapping, create_masks, uproot
    if DBTools is not None:
        return
    os.chdir(GUI_DIR)
    sys.path.insert(0, GUI_DIR)
    import uproot as _uproot
    import DBTools as _dbt
    import PostgresTools as _pgt
    from hexmap.hexaboard_geometries import add_mapping as _am
    from hexmap.plot_summary import create_masks as _cm
    DBTools, PostgresTools, add_mapping, create_masks, uproot = _dbt, _pgt, _am, _cm, _uproot


# --------------------------------------------------------------------------- metadata
def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def records(results, serial=None):
    """Archived runs, newest record per run directory."""
    out = {}
    pattern = os.path.join(results, serial or '*', 'hexmaps', 'conditions.jsonl')
    for jl in sorted(glob.glob(pattern)):
        try:
            with open(jl) as f:
                for line in f:
                    if line.strip():
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if r.get('run_dir'):
                            out[r['run_dir']] = r
        except OSError:
            continue
    return sorted(out.values(), key=lambda r: r.get('time', ''))


def lane_log(lane, runtag):
    try:
        with open(os.path.join(LANES_DIR, lane, f'{runtag}.log'), errors='replace') as f:
            return f.read()
    except OSError:
        return ''


def run_time(run_dir):
    """run_YYYYMMDD_HHMMSS (local time, as the run directory is named) -> naive datetime."""
    m = re.search(r'run_(\d{8})_(\d{6})$', run_dir.rstrip('/'))
    return dt.datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S') if m else None


def parallel_modules(lane, slot, when):
    """How many modules the Keithley biased together for this run, or None (not parallel)."""
    t = time.mktime(when.timetuple())
    for rdir in glob.glob(os.path.join(ROUNDS_DIR, 'P.*')):
        roster = read_json(os.path.join(rdir, 'roster.json'), {})
        members = roster.get('members') or []
        if not any(m.get('lane') == lane and m.get('slot') == slot for m in members):
            continue
        t0 = (read_json(os.path.join(rdir, 'opened.json'), {}) or {}).get('t') or 0
        t1 = (read_json(os.path.join(rdir, 'finished.json'), {}) or {}).get('t') or time.time()
        if not (t0 - 5 <= t <= t1 + 5):
            continue
        left_out = sum(1 for m in members
                       if (read_json(os.path.join(rdir, 'leak', f"{m.get('lane')}.json"), {}) or {})
                       .get('status') == 'fail')
        return max(len(members) - left_out, 1)
    return None


def meta(rec, conf_yaml):
    """Everything a row needs that is not in the .root file."""
    bench = conf_yaml.get('MMTS_bench') or {}
    lane, runtag, slot = rec.get('lane', ''), rec.get('runtag', ''), rec.get('slot', '')
    record = read_json(os.path.join(LANES_DIR, lane, f'{runtag}.json'), {}) or {}
    form = record.get('conf') or {}
    log = lane_log(lane, runtag)

    m = re.search(r'compliance ([0-9.]+) uA', log)
    if m:
        limit_ua = float(m.group(1))
    else:
        limit = ((conf_yaml.get('MMTS_hardwares') or {}).get('keithley') or {}).get('CurrentLimit')
        limit_ua = float(limit) * 1e6 if limit else None
    m = re.search(r'trimming at (\d+) V first', log)
    trim_v = float(m.group(1)) if m else float((bench.get('hv') or {}).get('trim_volts') or 300)

    rows = {f'S{i + 1}': (c or {}).get('hv_row') or i + 1 for i, c in enumerate(bench.get('lanes') or [])}
    hv_row = rows.get(lane) or (int(re.sub(r'\D', '', lane)) if re.sub(r'\D', '', lane) else None)

    def num(*vals):
        for v in vals:
            try:
                if v not in (None, ''):
                    return float(v)
            except (TypeError, ValueError):
                pass
        return None

    # MMTS_bench.db.inspector/status win over the form: every MMTS row is the bench's
    db = bench.get('db') or {}
    return {
        'lane': lane, 'runtag': runtag, 'slot': slot,
        'inspector': str(db.get('inspector') or form.get('inspector') or '') or None,
        'status_desc': str(db.get('status') or form.get('moduleSTATUS') or 'Bolted'),
        'trophy': form.get(f'trophy{slot}') or None,
        'station': f'MMTS_{hv_row}{POS.get(slot, "")}' if hv_row and slot in POS else None,
        'temperature': num(rec.get('temperature_C'), form.get('temperature')),
        'humidity': num(rec.get('humidity_pct'), form.get('humidity')),
        'leak_ua': num(rec.get('leak_uA')),
        'limit_ua': limit_ua,
        'trim_v': trim_v,
        'trimmed': 'trimmed' in (rec.get('label') or ''),
        ### the Label box of the GUI (the run folder adds _trimmed, which trim_bias_voltage says)
        'label': str(form.get('label') or re.sub(r'_trimmed$', '', rec.get('label') or '')) or None,
        'bv': rec.get('bv'),
    }


# --------------------------------------------------------------------------- rows
def fmt(v):
    return None if v is None else f'{v:g}'


def notes(md, when, run_dir=None):
    """The comment: only what a reader of this row must know."""
    ### the database has no column for the GUI's Label: it goes first in the comment
    out = [f"label: {md['label']}"] if md.get('label') else []
    n = parallel_modules(md['lane'], md['slot'], when) if md['bv'] is not None else None
    if md['leak_ua'] is not None and n and n > 1:
        out.append(f'MMTS parallel bias: the leakage is the total of {n} modules')
    if md['leak_ua'] is not None and md['limit_ua'] and abs(md['leak_ua']) >= 0.99 * md['limit_ua']:
        out.append(f"at the {md['limit_ua']:g} uA compliance: the bias was below the set {md['bv']} V")
    ### a trigger link left out of the config for a dead ROC half (ped_run.sh, trg_diag.sh)
    try:
        with open(os.path.join(run_dir, 'trg_dropped.txt')) as fh:
            for line in fh:
                w = line.split()
                if len(w) >= 6 and w[0].startswith('link'):
                    out.append(f'trigger {w[0]} dropped: chip {w[2]} half {w[4]} dead')
    except (OSError, TypeError):
        pass
    return '; '.join(out) or None


def pedestal_row(run_dir, serial, md, when, min_events):
    """The module_pedestal_test row, built as DBTools.pedestal_upload builds it. (row, None) or (None, why)."""
    f = uproot.open(os.path.join(run_dir, 'pedestal_run0.root'))
    df = f['runsummary']['summary'].arrays(library='pd')
    unp = f['unpacker_data']['hgcroc'].arrays(['chip', 'channel', 'half'], library='np')
    n_ev = int(((unp['chip'] == 0) & (unp['channel'] == 0) & (unp['half'] == 0)).sum())
    if n_ev < min_events:
        return None, f'short run: {n_ev} events per channel, fewer than {min_events}'

    density, shape, thickness = serial[4], serial[5], serial[6]
    df = add_mapping(df, hb_type=density + shape)
    phantom = DBTools.find_phantom_chips(df) if hasattr(DBTools, 'find_phantom_chips') else []
    if phantom:
        return None, f'chip id(s) {phantom} are not on a {density + shape} board (corrupted readout)'
    _norm, calib_mask, _cm0, _cm1, _nc = create_masks(df)

    # dead and noisy cells: DBTools.pedestal_upload's rules, unchanged
    zeros = df['adc_stdd'] == 0
    if density == 'H' and thickness == '1': noisy_limit = 3
    elif density == 'H' and thickness == '2': noisy_limit = 2.5
    elif density == 'L' and thickness == '2': noisy_limit = 5
    elif density == 'L' and thickness == '3': noisy_limit = 4
    else: noisy_limit = 8
    highval = df['adc_stdd'] > noisy_limit
    count_bad = int((zeros & (df['pad'] > 0)).sum() + (highval & (df['pad'] > 0) & ~calib_mask).sum())
    dead = [int(p) for p in df['pad'][zeros & (df['pad'] > 0)].tolist()]
    noisy = [int(p) for p in df['pad'][highval & (df['pad'] > 0) & ~calib_mask].tolist()]

    with open(os.path.join(run_dir, 'initial_full_config.yaml')) as cf:
        config_json = json.dumps(yaml.safe_load(cf))

    status = md['status_desc']
    row = {'module_name': serial,
           'status': DBTools.statusdict[status], 'status_desc': status,
           'rel_hum': fmt(md['humidity']), 'temp_c': fmt(md['temperature']),
           'count_bad_cells': count_bad, 'list_dead_cells': dead, 'list_noisy_cells': noisy,
           'list_disconnected_cells': [],
           'date_test': when.date(), 'time_test': when.time(),
           'timestamp_utc': when.astimezone(dt.timezone.utc),
           'inspector': md['inspector'], 'comment': notes(md, when, run_dir),
           'trim_bias_voltage': md['trim_v'] if md['trimmed'] else None,
           'cell': [int(p) for p in df['pad'].tolist()],
           'pedestal_config_json': config_json,
           'bias_vol': float(md['bv']) if md['bv'] is not None else -1.0,
           'inverse_sqrt_n': Decimal(repr(1.0 / (n_ev ** 0.5))),   # a numeric column
           'trophy_board_name': md['trophy'], 'station_name': md['station']}
    # the sensor current as a positive number, in A, as the single-module stand stores it
    if md['leak_ua'] is not None and md['bv'] is not None:
        row['meas_leakage_current'] = abs(md['leak_ua']) * 1e-6
    for key in ['chip', 'channel', 'channeltype', 'adc_median', 'adc_iqr', 'tot_median', 'tot_iqr',
                'toa_median', 'toa_iqr', 'adc_mean', 'adc_stdd', 'tot_mean', 'tot_stdd', 'toa_mean',
                'toa_stdd', 'tot_efficiency', 'tot_efficiency_error', 'toa_efficiency',
                'toa_efficiency_error', 'x', 'y']:
        row[key] = df[key].tolist()
    for key in ('chip', 'channel', 'channeltype'):          # smallint[] columns
        row[key] = [int(v) for v in row[key]]
    row['corruption'] = [bool(v) for v in df['corruption'].tolist()]
    return row, None


def png(path):
    """A plot compressed as DBTools.compress_png does it, without rewriting the file on disk."""
    from PIL import Image
    img = Image.open(path).convert('P', palette=Image.ADAPTIVE, colors=256)
    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    return buf.getvalue()


def by_chip(run_dir, stem):
    paths = glob.glob(os.path.join(run_dir, f'{stem}*.png'))
    paths.sort(key=lambda p: int(re.search(r'(\d+)\.png$', p).group(1)) if re.search(r'(\d+)\.png$', p) else 0)
    return [png(p) for p in paths]


def plots_row(run_dir, serial, md, when, comment):
    slot = md['slot']
    status = md['status_desc']
    return {'module_name': serial,
            'status': DBTools.statusdict[status], 'status_desc': status,
            'adc_mean_hexmap': png(os.path.join(run_dir, f'Mux{slot}_adc_mean.png')),
            'adc_std_hexmap': png(os.path.join(run_dir, f'Mux{slot}_adc_stdd.png')),
            'noise_channel_chip': by_chip(run_dir, 'noise_vs_channel_chip'),
            'pedestal_channel_chip': by_chip(run_dir, 'pedestal_vs_channel_chip'),
            'total_noise_chip': by_chip(run_dir, 'total_noise_chip'),
            'trim_bias_voltage': md['trim_v'] if md['trimmed'] else None,
            'inspector': md['inspector'], 'comment_plot_test': comment,
            'date_test': when.date(), 'time_test': when.time()}


# --------------------------------------------------------------------------- database
async def _count(table, serial, when):
    pool = await PostgresTools._get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            f'SELECT count(*) FROM {table} WHERE module_name = $1 AND date_test = $2 AND time_test = $3',
            serial, when.date(), when.time())


def in_db(table, serial, when):
    return PostgresTools.run_async(_count(table, serial, when)) > 0


def insert(table, row):
    PostgresTools.run_async(PostgresTools.upload_PostgreSQL(table_name=table, db_upload_data=dict(row)))


def describe(row):
    """One line per field for --dry-run: scalars as they are, arrays and images by size."""
    out = []
    for k, v in row.items():
        if isinstance(v, (bytes, bytearray)):
            v = f'<png {len(v) // 1024} kB>'
        elif isinstance(v, list):
            v = (f'<{len(v)} pngs, {sum(len(x) for x in v) // 1024} kB>' if v and isinstance(v[0], bytes)
                 else f'<{len(v)} values>' if len(v) > 8 else v)
        elif isinstance(v, str) and len(v) > 80:
            v = f'<text {len(v)} chars>'
        out.append(f'      {k:24s} {v}')
    return '\n'.join(out)


# --------------------------------------------------------------------------- one run
def upload_run(rec, conf_yaml, a):
    run_dir = rec['run_dir'].rstrip('/')
    serial = rec.get('serial') or ''
    slot = rec.get('slot') or ''
    name = f"{serial} {slot} {('BV' + str(rec['bv'])) if rec.get('bv') is not None else 'no HV'} " \
           f"{rec.get('label') or ''} {os.path.basename(run_dir)}"
    if (rec.get('label') or '').endswith('_gate'):
        say(f'{name}: skipped, a bring-up gate check, not a bias point')
        return 'skipped'
    root = os.path.join(run_dir, 'pedestal_run0.root')
    if not os.path.isfile(root) or not os.path.isfile(os.path.join(run_dir, f'Mux{slot}_adc_mean.png')):
        say(f'{name}: skipped, no data or no hexmaps (the point did not run)')
        return 'skipped'
    when = run_time(run_dir)
    if when is None or not re.fullmatch(r'320[A-Z0-9]{12}', serial):
        say(f'{name}: skipped, cannot tell the module or the time from {run_dir}')
        return 'skipped'

    marker_path = os.path.join(run_dir, MARKER)
    marker = read_json(marker_path, {}) or {}
    todo = [t for t in (PED_TABLE, PLOT_TABLE) if a.force or t not in marker]
    if a.no_plots and PLOT_TABLE in todo:
        todo.remove(PLOT_TABLE)
    if not todo:
        return 'done-before'

    md = meta(rec, conf_yaml)
    if md['status_desc'] not in DBTools.statusdict:
        say(f'{name}: skipped, module status "{md["status_desc"]}" is not one the database knows')
        return 'skipped'
    ped, why = pedestal_row(run_dir, serial, md, when, a.min_events)
    if ped is None:
        say(f'{name}: skipped, {why}')
        return 'skipped'
    rows = {PED_TABLE: ped}
    if PLOT_TABLE in todo:
        rows[PLOT_TABLE] = plots_row(run_dir, serial, md, when, ped['comment'])

    if a.dry_run:
        say(f'{name}: would insert into {", ".join(todo)}')
        for t in todo:
            print(f'    {t}:\n' + describe(rows[t]))
        return 'dry-run'

    lock = open(os.path.join(run_dir, '.db_upload.lock'), 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        say(f'{name}: another upload holds this run, left to it')
        return 'skipped'
    try:
        done = []
        for t in todo:
            if not a.force and in_db(t, serial, when):
                marker[t] = {'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'note': 'already in the database'}
                done.append(f'{t} (already there)')
                continue
            insert(t, rows[t])
            if not in_db(t, serial, when):
                raise RuntimeError(f'the insert into {t} did not show up in the database')
            marker[t] = {'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'station': md['station'],
                         'comment': ped['comment']}
            done.append(t)
        with open(marker_path, 'w') as f:
            json.dump(marker, f, indent=1)
        say(f'{name}: uploaded -> {", ".join(done)}' + (f'   [{ped["comment"]}]' if ped['comment'] else ''))
        return 'uploaded'
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--results', default=os.environ.get('RESULTS_DIR') or
                    os.path.join(os.environ.get('MMTS_ROOT', '/data/hep/mmts'), 'Results'),
                    help='the Results directory (default $RESULTS_DIR)')
    ap.add_argument('--runtag', help='only this run tag, e.g. S3_20261202_170126')
    ap.add_argument('--lane', help='only this lane, e.g. S3')
    ap.add_argument('--serial', help='only this module')
    ap.add_argument('--run-dir', action='append', default=[], help='only this run directory (repeatable)')
    ap.add_argument('--since', help='only runs from this date on, YYYY-MM-DD')
    ap.add_argument('--min-events', type=int, default=5000,
                    help='fewer events per channel is a short run, not uploaded (default 5000 of 10000)')
    ap.add_argument('--no-plots', action='store_true', help='module_pedestal_test only')
    ap.add_argument('--dry-run', action='store_true', help='build the rows and show them; no database')
    ap.add_argument('--force', action='store_true', help='upload again even if it went in before')
    ap.add_argument('--auto', action='store_true', help='from the runner: do nothing unless MMTS_bench.db.upload')
    a = ap.parse_args()

    with open(CONF) as f:
        conf_yaml = yaml.safe_load(f) or {}
    if a.auto and str(((conf_yaml.get('MMTS_bench') or {}).get('db') or {}).get('upload', False)).lower() \
            not in ('1', 'true', 'yes'):
        say('off (MMTS_bench.db.upload is not true)')
        return 0

    serial = re.sub(r'[^A-Z0-9]', '', a.serial.upper()) if a.serial else None
    want_dirs = {os.path.realpath(d.rstrip('/')) for d in a.run_dir}
    recs = [r for r in records(a.results, serial)
            if (not a.runtag or r.get('runtag') == a.runtag)
            and (not a.lane or r.get('lane') == a.lane)
            and (not want_dirs or os.path.realpath(r['run_dir'].rstrip('/')) in want_dirs)
            and (not a.since or (r.get('time') or '') >= a.since)]
    if not recs:
        say('no archived runs match')
        return 0

    load_gui_tools()
    tally = {}
    for r in recs:
        try:
            res = upload_run(r, conf_yaml, a)
        except Exception as e:                       # one bad run must not stop the others
            say(f"{r.get('serial')} {r.get('slot')} {os.path.basename(r['run_dir'])}: FAILED, {type(e).__name__}: {e}")
            res = 'failed'
        tally[res] = tally.get(res, 0) + 1
    say('summary: ' + ', '.join(f'{v} {k}' for k, v in sorted(tally.items())))
    if PostgresTools is not None and not a.dry_run:
        try:
            PostgresTools.run_async(PostgresTools.close_pool())
        except Exception:
            pass
    return 1 if tally.get('failed') else 0


if __name__ == '__main__':
    sys.exit(main())
