#!/usr/bin/env python3
"""Grade MMTS modules and write the grades to module_qc_summary in the local DB.

The grading is hgcal-module-testing-gui's own: InteractionGUI.grade_module(serial,
show_window=False), the call its "Grade All Modules" button makes. It is called, not copied, so
a `git pull` of that package brings any change of the grading rules (grade D, ...) here too. It
grades from what is in the DB: pedestals (1/10/100/300/500 V, trimmed at 300 V), the IV curves
(MMTS cold, MMTS warm+dry, single-module dry), the front wirebond entry and the inspections.

MMTS pedestal rule (the one change to the grading, made here so the package stays as pulled):
  the pedestals are the latest COLD Bolted runs (temp_c <= -30 C) at each bias. A module without
  a complete cold Bolted set falls back to the package's own rule (Completely Encapsulated first,
  then Bolted, any temperature). The IV, assembly and grade rules are the package's, unchanged.

As there:
  - a module whose last grade was entered by hand (grade F/X) is not graded again (--force does);
  - a module that cannot be graded (a test is missing) gets no row; this script says what is missing;
  - a module set aside (data/set_aside_modules.yaml, scripts/set_aside.py) is not graded;
  - a module whose grading pedestal runs have corrupted channels is not graded (no row), and there is
    no fallback to other runs: the latest complete cold Bolted set decides, like the GUI's runs do
    (without a complete cold set, a corrupted latest Bolted set at any temperature also stops it).
    Such a module is set aside, and its corrupted pedestal rows get a CORRUPTED comment in the DB.

  grade_modules.py 320MLF3TDSB0050 320MHF2TDSB0252          grade these
  grade_modules.py --need-iteration iteration_4 <serials>     only those with an iteration_4 IV
  grade_modules.py --dry-run <serials>                        show the grade, write nothing

Runs with the bench venv (asyncpg, numpy, PySimpleGUI importable headless); see grade_modules.sh.
"""
import argparse
import contextlib
import io
import os
import re
import sys
import warnings

import set_aside

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GUI_DIR = os.environ.get('AndrewModuleTestingGUI_BASE') or \
    os.path.join(ROOT, 'external_packages', 'hgcal-module-testing-gui')

DBTools = InteractionGUI = PostgresTools = None
COLD_C = -30.0              ### a pedestal at or below this temp_c is cold
_orig = {}                  ### the package's readout_info / fetch_pedestal, kept for the fallback
_used = {}                  ### serial -> 'cold Bolted' | 'package rule', for the printout


def say(msg):
    print(f'grading: {msg}', flush=True)


def load():
    """The package reads configuration.yaml (DB login) relative to its own directory."""
    global DBTools, InteractionGUI, PostgresTools
    os.chdir(GUI_DIR)
    sys.path.insert(0, GUI_DIR)
    os.environ.setdefault('MPLBACKEND', 'Agg')
    ### the grading divides noise by noise; a dead channel (0) gives inf/nan, which it expects
    warnings.filterwarnings('ignore', category=RuntimeWarning)
    with contextlib.redirect_stdout(io.StringIO()):
        import DBTools as _dbt
        import InteractionGUI as _ig
        import PostgresTools as _pgt
    DBTools, InteractionGUI, PostgresTools = _dbt, _ig, _pgt
    ### grade_module reaches the pedestals only through these two names; if a pull renames
    ### them, stop rather than grade by the old rule without saying so
    for mod, name in ((InteractionGUI, 'readout_info'), (DBTools, 'readout_info'), (DBTools, 'fetch_pedestal')):
        if not callable(getattr(mod, name, None)):
            raise RuntimeError(f'{mod.__name__}.{name} is gone (hgcal-module-testing-gui changed): '
                               'the MMTS cold-pedestal rule cannot be applied')
    _orig['readout_info'] = DBTools.readout_info
    _orig['fetch_pedestal'] = DBTools.fetch_pedestal
    InteractionGUI.readout_info = mmts_readout_info


# --------------------------------------------------------------------------- MMTS pedestal rule
async def _cold_pedestals(serial, bv, trim_bv):
    pool = await PostgresTools._get_pool()
    q = f"""SELECT * FROM module_pedestal_test
             WHERE module_name = $1 AND bias_vol = $2 AND status_desc = 'Bolted'
               {'AND trim_bias_voltage = $4' if trim_bv else ''}
               AND (CASE WHEN temp_c ~ '^\\s*-?[0-9]+(\\.[0-9]+)?\\s*$' THEN temp_c::float END) <= $3
             ORDER BY date_test, time_test"""
    args = [serial, float(bv), COLD_C] + ([float(trim_bv)] if trim_bv else [])
    async with pool.acquire() as conn:
        return await conn.fetch(q, *args)


def cold_fetch_pedestal(moduleserial, BV, trimBV, modulestatus):
    """DBTools.fetch_pedestal, cold Bolted runs only (oldest first: the caller takes the last).
    Like the package's: trimmed at trimBV if there are such runs, else any."""
    runs = list(DBTools.run_async(_cold_pedestals(moduleserial, BV, trimBV)))
    if not runs and trimBV:
        runs = list(DBTools.run_async(_cold_pedestals(moduleserial, BV, None)))
    return runs


def mmts_readout_info(moduleserial, modulestatus='Completely Encapsulated', forcecantgrade=False):
    """What grade_module calls: the cold Bolted set when it is complete and clean, else the
    package's own readout_info for the status it asked for."""
    if not forcecantgrade:
        DBTools.fetch_pedestal = cold_fetch_pedestal
        try:
            res = _orig['readout_info'](moduleserial, modulestatus='Bolted')
        finally:
            DBTools.fetch_pedestal = _orig['fetch_pedestal']
        ### a full standard result: 8 values, the last (alt grading tier) 0
        if len(res) >= 6 and res[-1] == 0:
            _used[moduleserial] = 'cold Bolted'
            return res
        ### a complete cold set with corrupted channels: no grade, as in the testing GUI
        ### ("Pedestal run(s) contain corruption; re-run standard test"). Falling back to the
        ### package rule here would grade from older, other runs (e.g. the single-module ones).
        if len(res) == 5 and res[4] is True:
            _used[moduleserial] = 'cold Bolted corrupted'
            return res
        ### no complete cold set (e.g. a module that lost its trigger links cold): the latest
        ### Bolted set at any temperature, the bench's own runs, still vetoes a grade when
        ### corrupted; else the package rule as before (Encapsulated first)
        res = _orig['readout_info'](moduleserial, modulestatus='Bolted')
        if len(res) == 5 and res[4] is True:
            _used[moduleserial] = 'Bolted corrupted'
            return res
    _used[moduleserial] = 'package rule'
    return _orig['readout_info'](moduleserial, modulestatus=modulestatus, forcecantgrade=forcecantgrade)


def quiet(fn, *a, **kw):
    """Call fn, keeping its chatter; returns (result, printed text)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = fn(*a, **kw)
    return res, buf.getvalue()


def manual_grade(serial):
    """The last grade, if a person entered it by hand (TestingGUIBase 'Grade All Modules' rule)."""
    prev = DBTools.fetch_module_qc_summary(serial)
    if prev is not None and prev['comments_all'] and 'User manually entered grade' in prev['comments_all']:
        return prev['final_grade']
    return None


def iterations(serial):
    return {str(r['iteration']) for r in DBTools.fetch_iv_all(serial) if r['iteration']}


def why_not(serial):
    """What grade_module was missing, in one line."""
    if _used.get(serial) in ('cold Bolted corrupted', 'Bolted corrupted'):
        return (f"the latest {'cold ' if _used[serial].startswith('cold') else ''}Bolted pedestal runs "
                'have corrupted channels (as the testing GUI: no grade, re-run the standard test)')
    out = []
    try:
        r, _ = quiet(DBTools.readout_info, serial, modulestatus='Completely Encapsulated', forcecantgrade=True)
        lo, mid, hi, fwb = r[:4]
        out.append(f'pedestals low/mid/high BV {lo}/{mid}/{hi} (needs 1 each, trimmed at 300 V)')
        if not fwb:
            out.append('no front wirebond entry')
    except Exception as e:
        out.append(f'pedestal check failed ({type(e).__name__})')
    try:
        (i500, _r, _h), _ = quiet(DBTools.iv_info, serial)
        out.append('no IV reaching 500 V that counts (Bolted cold, or dry RH<12 at 10-30 C)'
                   if i500 is None else f'I(500V) {i500 * 1e6:.3g} uA')
    except Exception as e:
        out.append(f'IV check failed ({type(e).__name__})')
    try:
        (np_, nm), _ = quiet(DBTools.assembly_info, serial, forcecantgrade=True)
        if not np_ or not nm:
            out.append(f'inspections: {np_} protomodule, {nm} module (needs 1 each)')
    except Exception as e:
        out.append(f'inspection check failed ({type(e).__name__})')
    return '; '.join(out)


def set_corrupted_aside(serial, a):
    """Latest pedestal runs corrupted: set the module aside and mark those runs in the DB."""
    reason = (f"corrupted channels in the latest {'cold ' if _used[serial].startswith('cold') else ''}"
              'Bolted pedestal runs (no grade, as the testing GUI)')
    if a.dry_run:
        say(f'{serial}: [dry run] would be set aside and its corrupted pedestal rows marked {set_aside.MARK} in the DB')
        return 'set aside'
    n = None
    try:
        n = set_aside.mark_db(serial, say=say)
    except Exception as e:
        say(f'{serial}: marking the corrupted DB rows FAILED ({type(e).__name__}: {e}); set aside anyway')
    set_aside.add(serial, reason, by='grade_modules.py', db_rows=n)
    say(f'{serial}: set aside ({set_aside.list_file()})')
    return 'set aside'


def grade(serial, a):
    if not re.fullmatch(r'320M[LH][F5TBLR]\w{8,}', serial):
        say(f'{serial}: skipped, not a module serial')
        return 'skipped'
    if a.need_iteration and a.need_iteration not in iterations(serial):
        say(f'{serial}: skipped, no {a.need_iteration} IV in the DB yet')
        return 'skipped'
    aside = set_aside.get(serial)
    if aside:
        say(f"{serial}: skipped, set aside since {aside.get('since', '?')}: {aside.get('reason', '')} "
            f"(scripts/set_aside.py remove {serial} puts it back)")
        return 'set aside'
    if not a.force:
        m = manual_grade(serial)
        if m:
            say(f'{serial}: skipped, its grade {m} was entered by hand (--force grades it again)')
            return 'skipped'

    _used.pop(serial, None)
    qc, log = quiet(InteractionGUI.grade_module, serial, show_window=False)
    peds = _used.get(serial, 'package rule')
    if qc is not None and qc.get('readout_grade_def'):
        qc['readout_grade_def'] = (
            f'MMTS: pedestals from the latest cold (temp_c <= {COLD_C:g} C) Bolted runs. ' if peds == 'cold Bolted'
            else 'MMTS: no complete cold Bolted pedestal set; pedestals by the standard rule. ') + qc['readout_grade_def']
    if a.verbose:
        print(log, end='')
    if qc is None:
        say(f'{serial}: cannot grade: {why_not(serial)}')
        if _used.get(serial) in ('cold Bolted corrupted', 'Bolted corrupted'):
            return set_corrupted_aside(serial, a)
        return 'cannot grade'

    dead = len(qc['list_dead_cells'])
    line = (f"{serial}: grade {qc['final_grade']}  (readout {qc['readout_grade']}, IV {qc['iv_grade']}, "
            f"protomodule {qc['proto_grade']}, module {qc['module_grade']}; "
            f"{qc['count_bad_cells']} bad cells, {dead} dead; I(500V) {qc['i_at_ref_a'] * 1e6:.3g} uA; "
            f"pedestals: {'cold Bolted' if peds == 'cold Bolted' else 'standard rule (no cold Bolted set)'})")
    if a.dry_run:
        say(line + '  [dry run, not written]')
        return f"grade {qc['final_grade']}"
    _, log = quiet(DBTools.summary_upload, serial, qc)
    if a.verbose:
        print(log, end='')
    say(line + '  -> module_qc_summary')
    return f"grade {qc['final_grade']}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('serials', nargs='*', help='module serials (dashes are removed)')
    ap.add_argument('--need-iteration', help='grade only modules with an IV of this iteration, e.g. iteration_4')
    ap.add_argument('--dry-run', action='store_true', help='show the grades, write nothing')
    ap.add_argument('--force', action='store_true', help='grade even a module whose last grade was entered by hand')
    ap.add_argument('-v', '--verbose', action='store_true', help="show the grading's own printout")
    a = ap.parse_args()

    serials = []
    for s in a.serials:
        s = re.sub(r'[^A-Z0-9]', '', s.upper())
        if s and s not in serials:
            serials.append(s)
    if not serials:
        say('no modules given')
        return 0

    load()
    tally = {}
    for s in serials:
        try:
            res = grade(s, a)
        except Exception as e:                    # one module must not stop the others
            say(f'{s}: FAILED, {type(e).__name__}: {e}')
            res = 'failed'
        tally[res] = tally.get(res, 0) + 1
    say('summary: ' + ', '.join(f'{v} {k}' for k, v in sorted(tally.items())))
    return 1 if 'failed' in tally else 0


if __name__ == '__main__':
    sys.exit(main())
