#!/usr/bin/env python3
"""Does the database already know of a dead ROC half on this module? Read-only.

Every pedestal of the module in module_pedestal_test is read -- any status (Completely Bonded,
Bonds Reworked, Bolted, ...) and any station (single stand or MMTS), INVALID rows left out --
channel by channel: a half (channeltype 0, channel // 36) is dead in a test when its median
adc_mean < 1 and its median adc_stdd < 0.1, the rule trg_deadhalf.py applies on the bench.
(The table's list_half_dead_chip column is never filled.) Halves the board type does not use
(board_params.UNUSED_HALVES, e.g. LD Five chip 2 half 1) are left out: they read flat by design.

A half is KNOWN DEAD when it reads dead in at least half of the module's tests. A test where
half or more of all halves read dead is a failed run, not a dead half, and does not count.
(2026-12-08 over 1106 modules: real dead halves read dead in >= 90% of their tests, e.g. 0092
chip 2 half 1 in 38 of 38; a few % of tests of healthy modules read random halves dead,
e.g. 320MHF1TDSB0006, so one dead reading is not enough.)

run_slots_hv.sh drops the trigger links of a known dead half's chip before the first bring-up
(trg_predrop.sh), so the run never waits on them. Anything else stays with the bench's own
check (ped_run.sh -> trg_diag.sh) when a trigger link will not align.

  deadhalf_db.py --conf data/mmts_configurations.yaml 320MLF3TDSB0092

One line:  DEAD <tab> chip 2 half 1[, ...] <tab> source   |   OK <tab> <tab> source
           NONE <tab> <tab> why (no pedestal, no database, dry run)
Tests: MMTS_DEADHALF_FIXTURE="SERIAL=2.1;SERIAL=" (chip.half list, '+'-joined; empty = no dead half;
a serial not listed = no pedestal), no database.
"""
import argparse
import os
import sys
from collections import Counter
from statistics import median

DEAD_ADC, DEAD_NOISE = 1.0, 0.1
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                'task4_mmts_pedestal'))
try:
    from board_params import unused_halves   # halves a partial board does not use: never "dead"
except Exception:
    def unused_halves(serial):
        return set()
KNOWN_FRACTION = 0.5            # dead in at least this share of the counted tests

ap = argparse.ArgumentParser()
ap.add_argument('--conf', required=True)
ap.add_argument('serial')
a = ap.parse_args()


def out(verdict, halves='', src=''):
    print(f'{verdict}\t{halves}\t{src}')
    sys.exit(0)


def fmt(halves):
    return ', '.join(f'chip {c} half {h}' for c, h in halves)


fixture = os.environ.get('MMTS_DEADHALF_FIXTURE')
if fixture is not None:
    vals = dict(x.split('=', 1) for x in fixture.split(';') if '=' in x)
    if a.serial not in vals:
        out('NONE', '', 'no pedestal in the database (fixture)')
    hs = [tuple(int(p) for p in x.split('.')) for x in vals[a.serial].split('+') if x]
    out('DEAD' if hs else 'OK', fmt(hs), 'the fixture')
if os.environ.get('MMTS_DRYRUN') == '1':
    out('NONE', '', 'dry run: no database')

try:
    import psycopg2
    import yaml
    c = yaml.safe_load(open(a.conf))
    con = psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=c['DBPassword'],
                           host=c['DBHostname'], port=5432, connect_timeout=15)
    con.set_session(readonly=True)
    cur = con.cursor()
    cur.execute("""SELECT date_test, status_desc, chip, channel, channeltype, adc_mean, adc_stdd
                     FROM module_pedestal_test
                    WHERE module_name = %s AND COALESCE(status_desc, '') NOT ILIKE '%%INVALID%%'
                      AND chip IS NOT NULL
                    ORDER BY date_test, time_test""", (a.serial,))
    rows = cur.fetchall()
    con.close()
except Exception as e:
    out('NONE', '', f'database not read ({type(e).__name__})')
if not rows:
    out('NONE', '', 'no pedestal in the database')

UNUSED = unused_halves(a.serial)
counted, failed, deadcount, statuses, last = 0, 0, Counter(), set(), None
for when, status, chip, chan, ctype, mean, stdd in rows:
    cells = {}
    for i in range(len(chip)):
        if ctype[i] == 0 and mean[i] is not None and stdd[i] is not None:
            cells.setdefault((int(chip[i]), int(chan[i]) // 36), []).append((float(mean[i]), float(stdd[i])))
    for k in UNUSED:
        cells.pop(k, None)
    if not cells:
        continue
    dead = [k for k, v in cells.items()
            if median(m for m, _ in v) < DEAD_ADC and median(s for _, s in v) < DEAD_NOISE]
    if 2 * len(dead) >= len(cells):
        failed += 1             # a failed run, not a dead half
        continue
    counted += 1
    deadcount.update(dead)
    statuses.add(status or '?')
    last = when
if not counted:
    out('NONE', '', f'no usable pedestal in the database ({failed} failed runs)')

known = sorted(h for h, n in deadcount.items() if n >= KNOWN_FRACTION * counted)
src = (f"{counted} pedestal{'s' if counted != 1 else ''} in the database: {', '.join(sorted(statuses))}; "
       f"latest {last:%Y-%m-%d}")
if known:
    src = 'in ' + ', '.join(str(deadcount[h]) for h in known) + f' of {src}'
out('DEAD' if known else 'OK', fmt(known), src)
