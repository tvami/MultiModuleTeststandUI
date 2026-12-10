#!/usr/bin/env python3
"""ileak_upload.py: an MMTS leakage current estimate -> plots + module_ileak_estimate.

  ileak_upload.py --serial 320MLF3TDSB0080 --slot A --lane S5 --runtag S5_... --bv 500 \
      --label iteration_4 --trimmed --before DIR --idac DIR --after DIR [--leak-ua 80] [--dry-run]

From the three run directories ileak_run.sh made (pedestal before, inputdac scan, pedestal after):
  * plots, in the estimate's folder (Results/<serial>/Mux<slot>_<label>_ileak/): the package's
    make_hexmap_plots_from_file with the inputdac scan (the leakage current hexmap and the
    pedestal/noise maps of the run after the scan), as the single-module stand makes them
  * leakage_estimate.csv there: per cell, the Inputdac and the estimated current in uA
  * one module_ileak_estimate row, built as DBTools.ileak_estimate_upload builds it (the
    current per cell is hexmap.plot_summary.add_ileak_to_df's, called, not copied). The module
    grading reads the latest row at 500 V: cells above 30 uA and cells the scan saturated count
    as bad cells there.
The upload obeys MMTS_bench.db.upload (as the pedestal upload does); the plots and the CSV are
always made. Never twice: <after dir>/db_upload.json records it, and the database is asked first.
Run with the bench venv (uproot, asyncpg).
"""
import argparse
import csv
import datetime as dt
import json
import os
import sys
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import db_upload_pedestal as dup                 # noqa: E402  (bench metadata, package loading)

TABLE = 'module_ileak_estimate'
HIGH_UA = 30.0                                    # the grading's high-leakage cut, for the summary


def say(msg):
    print(f'leakage estimate: {msg}', flush=True)


def summary_df(run_dir):
    f = dup.uproot.open(os.path.join(run_dir, 'pedestal_run0.root'))
    df = f['runsummary']['summary'].arrays(library='pd')
    unp = f['unpacker_data']['hgcroc'].arrays(['chip', 'channel', 'half'], library='np')
    n_ev = int(((unp['chip'] == 0) & (unp['channel'] == 0) & (unp['half'] == 0)).sum())
    return df, n_ev


def run_time(run_dir):
    """run_YYYYMMDD_HHMMSS[_suffix] -> naive local datetime."""
    import re
    m = re.search(r'run_(\d{8})_(\d{6})', os.path.basename(run_dir.rstrip('/')))
    return dt.datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S') if m else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    for k in ('serial', 'slot', 'before', 'idac', 'after'):
        ap.add_argument(f'--{k}', required=True)
    ap.add_argument('--lane', default='')
    ap.add_argument('--runtag', default='')
    ap.add_argument('--label', default='')
    ap.add_argument('--bv', type=float, required=True)
    ap.add_argument('--trimmed', action='store_true')
    ap.add_argument('--leak-ua', type=float, help='the module alone on the Keithley (not in parallel bias)')
    ap.add_argument('--temp', default='')
    ap.add_argument('--rh', default='')
    ap.add_argument('--dry-run', action='store_true', help='plots and CSV, but no database')
    a = ap.parse_args()

    for d in (a.before, a.idac, a.after):
        if not os.path.isdir(d):
            say(f'{a.serial}: {d} not found, nothing done')
            return 1
    with open(dup.CONF) as f:
        conf_yaml = yaml.safe_load(f) or {}
    upload_on = str(((conf_yaml.get('MMTS_bench') or {}).get('db') or {}).get('upload', False)).lower() \
        in ('1', 'true', 'yes')

    dup.load_gui_tools()                          # chdir to the package: it reads its files from there
    from hexmap.plot_summary import add_ileak_to_df, make_hexmap_plots_from_file
    import numpy as np

    serial = a.serial
    hb_type = serial[4] + serial[5]
    est_dir = os.path.dirname(os.path.dirname(a.after.rstrip('/')))     # .../Mux<slot>_<label>_ileak

    # plots: the single-module stand's call, with the inputdac scan
    try:
        make_hexmap_plots_from_file(os.path.join(a.after, 'pedestal_run0.root'), figdir=est_dir + '/',
                                    label=f'{serial}_{os.path.basename(a.after.rstrip("/"))}',
                                    idac_path=a.idac.rstrip('/') + '/')
    except Exception as e:
        say(f'{serial}: the plots failed ({type(e).__name__}: {e}); going on')

    df_b, n_ev = summary_df(a.before)
    df_a, _ = summary_df(a.after)
    df_b = dup.add_mapping(df_b, hb_type=hb_type)
    df_a = dup.add_mapping(df_a, hb_type=hb_type)
    phantom = (dup.DBTools.find_phantom_chips(df_b) or dup.DBTools.find_phantom_chips(df_a)) \
        if hasattr(dup.DBTools, 'find_phantom_chips') else []
    if phantom:
        say(f'{serial}: chip id(s) {phantom} are not on a {hb_type} board (corrupted readout); not uploaded')
        return 1
    df_a = add_ileak_to_df(hb_type, df_a, a.idac.rstrip('/') + '/')
    norm, calib, *_ = dup.create_masks(df_b)
    cells = np.asarray(df_b['pad'])
    ileak = np.asarray(df_a['ileak'], dtype=float)
    real = (np.asarray(norm) | np.asarray(calib)) & (cells > 0)
    high = sorted(int(c) for c in cells[real & (ileak > HIGH_UA)])
    saturated = sorted(int(c) for c in cells[real & (np.asarray(df_a['adc_stdd']) == 0)])

    with open(os.path.join(est_dir, 'leakage_estimate.csv'), 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['chip', 'channel', 'channeltype', 'cell', 'inputdac', 'ileak_uA',
                    'pedestal_before', 'pedestal_after', 'noise_after'])
        for i in range(len(df_a)):
            w.writerow([int(df_a['chip'].iloc[i]), int(df_a['channel'].iloc[i]), int(df_a['channeltype'].iloc[i]),
                        int(df_a['pad'].iloc[i]), int(df_a['inputdacs'].iloc[i]), f'{ileak[i]:.2f}',
                        f'{df_b["adc_mean"].iloc[i]:.1f}', f'{df_a["adc_mean"].iloc[i]:.1f}',
                        f'{df_a["adc_stdd"].iloc[i]:.2f}'])
    tot = float(ileak[real].sum())
    say(f'{serial}: cells {int(real.sum())}, summed estimate {tot:.0f} uA, above {HIGH_UA:g} uA: '
        f'{len(high)}{" " + str(high[:12]) if high else ""}, saturated: {len(saturated)}'
        f'{" " + str(saturated[:12]) if saturated else ""}  ({est_dir}/leakage_estimate.csv)')

    # the row, as DBTools.ileak_estimate_upload builds it
    rec = {'lane': a.lane, 'runtag': a.runtag, 'slot': a.slot, 'label': a.label + ('_trimmed' if a.trimmed else ''),
           'bv': a.bv, 'temperature_C': a.temp, 'humidity_pct': a.rh, 'leak_uA': a.leak_ua}
    md = dup.meta(rec, conf_yaml)
    status = md['status_desc']
    if status not in dup.DBTools.statusdict:
        say(f'{serial}: module status "{status}" is not one the database knows; not uploaded')
        return 1
    when = run_time(a.after)
    with open(os.path.join(a.before, 'initial_full_config.yaml')) as f:
        in_cfg = json.dumps(yaml.safe_load(f))
    with open(os.path.join(a.idac, 'inputdacs.yaml')) as f:
        idac_out = json.dumps(yaml.safe_load(f))
    comment = '; '.join(x for x in (f"label: {a.label}" if a.label else '',
                                    'MMTS leakage estimate'
                                    + ('' if a.leak_ua is not None else ' (parallel bias: no per-module current)'))
                        if x)
    row = {'module_name': serial,
           'status': dup.DBTools.statusdict[status], 'status_desc': status,
           'rel_hum': dup.fmt(md['humidity']), 'temp_c': dup.fmt(md['temperature']),
           'date_test': when.date(), 'time_test': when.time(),
           'timestamp_utc': when.astimezone(dt.timezone.utc),
           'inspector': md['inspector'], 'comment': comment,
           'trim_bias_voltage': md['trim_v'] if a.trimmed else None,
           'chip': [int(v) for v in df_b['chip'].tolist()],
           'channel': [int(v) for v in df_b['channel'].tolist()],
           'channeltype': [int(v) for v in df_b['channeltype'].tolist()],
           'cell': [int(v) for v in df_b['pad'].tolist()],
           'input_config_json': in_cfg,
           'pedestal_pre_inputdac': df_b['adc_mean'].tolist(),
           'noise_pre_inputdac': df_b['adc_stdd'].tolist(),
           'pedestal_post_inputdac': df_a['adc_mean'].tolist(),
           'noise_post_inputdac': df_a['adc_stdd'].tolist(),
           'cell_leakage_current_mua': [float(x) for x in ileak],
           'output_inputdac': [int(x) for x in df_a['inputdacs'].tolist()],
           'output_inputdac_json': idac_out,
           'bias_vol': float(a.bv),
           'trophy_board_name': md['trophy'], 'station_name': md['station']}
    if a.leak_ua is not None:
        row['meas_leakage_current'] = abs(a.leak_ua) * 1e-6

    if a.dry_run or not upload_on:
        say(f'{serial}: {"dry run" if a.dry_run else "MMTS_bench.db.upload is off"}: not uploaded')
        if a.dry_run:
            print(dup.describe(row))
        return 0
    marker_path = os.path.join(a.after, dup.MARKER)
    marker = dup.read_json(marker_path, {}) or {}
    if TABLE in marker:
        say(f'{serial}: uploaded before ({marker[TABLE].get("at")})')
        return 0
    if not dup.in_db(TABLE, serial, when):
        dup.insert(TABLE, row)
        if not dup.in_db(TABLE, serial, when):
            raise RuntimeError(f'the insert into {TABLE} did not show up in the database')
        note = 'uploaded'
    else:
        note = 'already in the database'
    marker[TABLE] = {'at': time.strftime('%Y-%m-%dT%H:%M:%S'), 'station': md['station'], 'note': note}
    with open(marker_path, 'w') as f:
        json.dump(marker, f, indent=1)
    say(f'{serial}: {note} -> {TABLE} ({when:%Y-%m-%d %H:%M:%S}, {md["station"]}, {a.bv:g} V)')
    try:
        dup.PostgresTools.run_async(dup.PostgresTools.close_pool())
    except Exception:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
