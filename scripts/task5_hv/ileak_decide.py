#!/usr/bin/env python3
"""Does a module need the leakage current estimate? (the single-module stand's rule, from its IV)

The single-module stand runs the estimate when the module's measured leakage is above 2 uA.
In MMTS parallel bias the Keithley reads the total of every shelf's module, so the module's
own current comes from its most recent IV in the database at the same temperature, in any
status (Completely Bonded, Completely Encapsulated, Bolted, ...), however old:
  cold run (temperature <= -20 C): the latest IV at <= -20 C (iteration_2 / iteration_3)
  warm run (temperature >= 0 C):   the latest IV at >= 0 C   (iteration_1 / iteration_4, or the
                                   single-module stand's IVs at bonding and encapsulation)
and its current at 500 V. The estimate runs when that current is >= THRESHOLD_UA (2 uA, the
single-module stand's rule), and also, to be safe, when there is no such IV, when its sweep
stopped before 500 V, or when the run's temperature was not entered. Read-only.
(2026-12-04: was Bolted IVs only and at most 72 h old.)

  ileak_decide.py --conf data/mmts_configurations.yaml --temp 20 320MLF3TDSB0080

One line:  RUN|SKIP <tab> reason
Tests: MMTS_ILEAK_FIXTURE="SERIAL=12.5,SERIAL=0.3,SERIAL=none" answers from that list (uA at
500 V; none = no IV), no database. A dry run (MMTS_DRYRUN=1) without a fixture says SKIP.
"""
import argparse
import os
import sys
from datetime import datetime

THRESHOLD_UA = float(os.environ.get('MMTS_ILEAK_THRESHOLD_UA', '2'))
COLD_C, WARM_C = -20.0, 0.0

ap = argparse.ArgumentParser()
ap.add_argument('--conf', required=True)
ap.add_argument('--temp', default='', help='the run temperature in C as entered on the page (may be empty)')
ap.add_argument('serial')
a = ap.parse_args()


def out(verdict, why):
    print(f'{verdict}\t{why}')
    sys.exit(0)


def decide(i500_ua, src):
    if i500_ua is None:
        out('RUN', f'{src}: its sweep did not reach 500 V')
    if abs(i500_ua) >= THRESHOLD_UA:
        out('RUN', f'I(500 V) {abs(i500_ua):.3g} uA from {src} (>= {THRESHOLD_UA:g} uA)')
    out('SKIP', f'I(500 V) {abs(i500_ua):.3g} uA from {src} (< {THRESHOLD_UA:g} uA)')


fixture = os.environ.get('MMTS_ILEAK_FIXTURE')
if fixture is not None:
    vals = dict(x.split('=', 1) for x in fixture.split(',') if '=' in x)
    v = vals.get(a.serial)
    if v is None or v == 'none':
        out('RUN', 'no IV at this temperature (fixture)')
    decide(float(v), 'the fixture')
if os.environ.get('MMTS_DRYRUN') == '1':
    out('SKIP', 'dry run: no database')

try:
    temp = float(a.temp)
except ValueError:
    out('RUN', 'the run temperature was not entered, so the IV to compare with is unknown')
if temp <= COLD_C:
    cond, label = f"<= {COLD_C:g}", 'cold'
elif temp >= WARM_C:
    cond, label = f">= {WARM_C:g}", 'warm'
else:
    out('RUN', f'run temperature {temp:g} C is neither cold nor warm')

try:
    import psycopg2
    import yaml
    c = yaml.safe_load(open(a.conf))
    con = psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=str(c['DBPassword']),
                           host=c['DBHostname'], port=5432, connect_timeout=15)
    con.set_session(readonly=True)
    cur = con.cursor()
    cur.execute("set time zone 'America/Los_Angeles'")
    cur.execute(f"""SELECT iteration, batch_name, date_test + time_test, program_v, meas_i, status_desc
                      FROM module_iv_test
                     WHERE module_name = %s
                       AND (CASE WHEN temp_c ~ '^\\s*-?[0-9]+(\\.[0-9]+)?\\s*$' THEN temp_c::float END) {cond}
                     ORDER BY date_test DESC, time_test DESC LIMIT 1""", (a.serial,))
    row = cur.fetchone()
    con.close()
except Exception as e:
    out('RUN', f'the database did not answer ({type(e).__name__})')

if row is None:
    out('RUN', f'no {label} IV in the database')
it, batch, when, pv, mi, status = row
age_d = (datetime.now() - when).total_seconds() / 86400
src = (f"its {label} {it or status or ''} IV".replace('  ', ' ')
       + f" ({when:%m-%d %H:%M}, {age_d:.1f} d ago{', batch ' + batch if batch else ''})")
i500 = next((float(i) * 1e6 for v, i in zip(pv or [], mi or []) if abs(float(v)) == 500), None)
decide(i500, src)
