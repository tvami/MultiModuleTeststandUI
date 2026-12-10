#!/usr/bin/env python3
"""Modules set aside: not graded, not tested on the MMTS, until a person takes them off the list.

The list is a local file, data/set_aside_modules.yaml (MMTS_SET_ASIDE_FILE overrides it):

  modules:
    320ML53TDSB0101:
      reason: corrupted channels in the latest Bolted pedestal runs
      since: '2026-12-10 11:40'
      by: grade_modules.py
      db_rows: 13            # pedestal rows whose comment was marked CORRUPTED

Who reads it:
  grade_modules.py   a module on the list is not graded. When the grading finds the module's
                     latest pedestal runs corrupted, it puts the module on the list and marks those
                     runs in the DB (see mark_db), unless it is a dry run.
  iv_grade_gate.py   a module on the list is PULLed before a lane starts (treated as an empty slot).

DB mark (mark_db): every corrupted pedestal row of the module (module_pedestal_test.corruption has
a true channel, status_desc 'Bolted') not yet marked gets its comment prefixed with
'CORRUPTED (date): corrupted channels, module set aside; ', and so does the comment_plot_test of
its module_pedestal_plots row (same module, date, time). status_desc is left 'Bolted', so the
testing GUI still sees the runs and still refuses to grade the module. The old values are backed
up first to /data2/mmts/recovery/corrupted_<date>_<serial>/ (rows.json + restore.sql).

  set_aside.py list
  set_aside.py check SERIAL...                       SERIAL<TAB>ASIDE|OK<TAB>reason
  set_aside.py add SERIAL --reason "..." [--mark-db] [--dry-run]
  set_aside.py remove SERIAL                         back on the bench (DB comments stay)
  set_aside.py mark-db SERIAL [--dry-run]            only the DB comments
"""
import argparse
import datetime as dt
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CONF = os.path.join(ROOT, 'data', 'mmts_configurations.yaml')
RECOVERY = os.environ.get('MMTS_RECOVERY_DIR', '/data2/mmts/recovery')
MARK = 'CORRUPTED'


def list_file():
    return os.environ.get('MMTS_SET_ASIDE_FILE') or os.path.join(ROOT, 'data', 'set_aside_modules.yaml')


def norm(serial):
    return re.sub(r'[^A-Z0-9]', '', serial.upper())


def load():
    import yaml
    try:
        with open(list_file()) as f:
            d = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}
    return {norm(k): (v or {}) for k, v in (d.get('modules') or {}).items()}


def save(mods):
    import yaml
    path = list_file()
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        f.write('# Modules set aside: not graded, not tested on the MMTS (scripts/set_aside.py).\n'
                '# Take a module off with: scripts/set_aside.py remove SERIAL\n')
        yaml.safe_dump({'modules': mods}, f, sort_keys=True, default_flow_style=False)
    os.replace(tmp, path)


def get(serial):
    """The entry (dict) if the module is set aside, else None. A broken file never blocks."""
    try:
        return load().get(norm(serial))
    except Exception as e:
        print(f'set_aside: cannot read {list_file()} ({type(e).__name__}: {e})', file=sys.stderr)
        return None


def add(serial, reason, by, db_rows=None):
    mods = load()
    s = norm(serial)
    entry = mods.get(s) or {}
    entry.update({'reason': reason, 'by': by})
    entry.setdefault('since', dt.datetime.now().strftime('%Y-%m-%d %H:%M'))
    if db_rows is not None:
        entry['db_rows'] = int(entry.get('db_rows') or 0) + int(db_rows)
    mods[s] = entry
    save(mods)
    return entry


def remove(serial):
    mods = load()
    gone = mods.pop(norm(serial), None)
    save(mods)
    return gone


def connect():
    import yaml, psycopg2
    c = yaml.safe_load(open(CONF))
    return psycopg2.connect(dbname=c['DBDatabase'], user=c['DBUsername'], password=str(c['DBPassword']),
                            host=c['DBHostname'], port=5432, connect_timeout=15)


def mark_db(serial, dry_run=False, say=print):
    """Prefix the comment of the module's corrupted, not yet marked pedestal rows. Returns the count."""
    s = norm(serial)
    today = dt.date.today().isoformat()
    prefix = f'{MARK} ({today}): corrupted channels, module set aside; '
    con = connect()
    try:
        cur = con.cursor()
        cur.execute("""
            SELECT p.mod_pedtest_no, p.date_test, p.time_test, p.bias_vol, p.comment,
                   q.mod_plottest_no, q.comment_plot_test,
                   (SELECT count(*) FROM unnest(p.corruption) x WHERE x), cardinality(p.corruption)
            FROM module_pedestal_test p
            LEFT JOIN module_pedestal_plots q
                   ON q.module_name = p.module_name AND q.date_test = p.date_test AND q.time_test = p.time_test
            WHERE replace(upper(p.module_name), '-', '') = %s AND p.status_desc = 'Bolted'
              AND EXISTS (SELECT 1 FROM unnest(p.corruption) x WHERE x)
              AND coalesce(p.comment, '') NOT LIKE %s
            ORDER BY p.date_test, p.time_test""", (s, MARK + '%'))
        rows = cur.fetchall()
        if not rows:
            say(f'{s}: no corrupted pedestal row left to mark')
            return 0
        for r in rows:
            say(f'{s}: {"would mark" if dry_run else "mark"} {r[1]} {str(r[2])[:8]} BV {r[3]:g} '
                f'({r[7]}/{r[8]} channels corrupted)')
        if dry_run:
            return len(rows)
        bdir = os.path.join(RECOVERY, f'corrupted_{dt.datetime.now():%Y%m%d_%H%M%S}_{s}')
        os.makedirs(bdir, exist_ok=True)

        def lit(v):
            return 'NULL' if v is None else "'" + str(v).replace("'", "''") + "'"
        backup, restore = [], []
        for pid, d, t, bv, com, qid, qcom, _n, _c in rows:
            backup.append({'mod_pedtest_no': pid, 'date_test': str(d), 'time_test': str(t), 'bias_vol': bv,
                           'comment': com, 'mod_plottest_no': qid, 'comment_plot_test': qcom})
            restore.append(f'UPDATE module_pedestal_test SET comment={lit(com)} WHERE mod_pedtest_no={pid};')
            if qid is not None:
                restore.append(f'UPDATE module_pedestal_plots SET comment_plot_test={lit(qcom)} '
                               f'WHERE mod_plottest_no={qid};')
        with open(os.path.join(bdir, 'rows.json'), 'w') as f:
            json.dump(backup, f, indent=1)
        with open(os.path.join(bdir, 'restore.sql'), 'w') as f:
            f.write('\n'.join(restore) + '\n')
        for pid, d, t, bv, com, qid, qcom, _n, _c in rows:
            cur.execute('UPDATE module_pedestal_test SET comment = %s || coalesce(comment, \'\') '
                        'WHERE mod_pedtest_no = %s', (prefix, pid))
            if qid is not None:
                cur.execute('UPDATE module_pedestal_plots SET comment_plot_test = %s || coalesce(comment_plot_test, \'\') '
                            'WHERE mod_plottest_no = %s', (prefix, qid))
        con.commit()
        say(f'{s}: marked {len(rows)} pedestal rows {MARK}; backup {bdir}')
        return len(rows)
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list')
    p = sub.add_parser('check'); p.add_argument('serials', nargs='+')
    p = sub.add_parser('add'); p.add_argument('serial'); p.add_argument('--reason', required=True)
    p.add_argument('--mark-db', action='store_true'); p.add_argument('--dry-run', action='store_true')
    p = sub.add_parser('remove'); p.add_argument('serial')
    p = sub.add_parser('mark-db'); p.add_argument('serial'); p.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()

    if a.cmd == 'list':
        mods = load()
        if not mods:
            print('no module set aside')
        for s, e in sorted(mods.items()):
            print(f"{s}\tsince {e.get('since', '?')}\t{e.get('reason', '')}"
                  + (f"\t({e['db_rows']} DB rows marked)" if e.get('db_rows') else ''))
    elif a.cmd == 'check':
        for s in a.serials:
            e = get(s)
            print(f"{s}\t{'ASIDE' if e else 'OK'}\t{e.get('reason', '') if e else ''}")
    elif a.cmd == 'add':
        n = mark_db(a.serial, dry_run=a.dry_run) if a.mark_db else None
        if a.dry_run:
            print(f'{norm(a.serial)}: dry run, not added to {list_file()}')
        else:
            add(a.serial, a.reason, by='set_aside.py', db_rows=n)
            print(f'{norm(a.serial)}: set aside ({a.reason})')
    elif a.cmd == 'remove':
        print(f'{norm(a.serial)}: ' + ('back on the bench (DB comments stay)' if remove(a.serial)
                                       else 'was not set aside'))
    elif a.cmd == 'mark-db':
        mark_db(a.serial, dry_run=a.dry_run)
    return 0


if __name__ == '__main__':
    sys.exit(main())
