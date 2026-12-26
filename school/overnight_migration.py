
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

#!/usr/bin/env python3
"""One-time GN00089 anonymous night-cycle config migration.

Rules:
- legacy 19:00-00:00 (or missing end) and default count (20/missing) -> 19:00-07:00, 36
- custom short window -> keep window
- count 20 or 30-35 -> 36; count >36 keep; small custom counts keep
- every migrated row gets anonymous_start_hour=19:00
"""
import argparse
import json
import sqlite3
from pathlib import Path

START = 19 * 60
END = 7 * 60
DEFAULT_COUNT = 36
MAX_COUNT = 80
BASE = Path((_data_home() + '/school'))
REGISTRY = Path((_data_home() + '/registry/registry.sqlite3'))


def to_minute(value, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if number < 0:
        return default
    if number <= 23:
        return number * 60
    return min(number, 1439)


def migrate_value(value):
    original = dict(value or {})
    new = dict(original)
    has_start = 'anonymous_start_hour' in original
    has_end = 'anonymous_end_hour' in original
    start = to_minute(original.get('anonymous_start_hour', START), START)
    end = to_minute(original.get('anonymous_end_hour', 0), 0) if has_end else None
    legacy_time = (not has_start or start == START) and (not has_end or end == 0)
    new['anonymous_start_hour'] = start
    new['anonymous_end_hour'] = END if legacy_time or end is None else end
    try:
        count = int(original.get('anonymous_daily_limit', 20))
    except (TypeError, ValueError):
        count = 20
    if count == 20 or 30 <= count <= 35:
        count = DEFAULT_COUNT
    new_count = max(0, min(MAX_COUNT, count))
    new['anonymous_daily_limit'] = new_count
    old_count = int(original.get('anonymous_daily_limit', 20) or 20)
    effective_changed = bool(
        (legacy_time and end != END) or (end is None and END != 0)
        or new_count != old_count
    )
    return new, {
        'legacy_time': legacy_time,
        'old_start': start,
        'old_end': end,
        'old_count': old_count,
        'effective_changed': effective_changed,
    }


def _registry_names():
    names = {}
    if not REGISTRY.exists():
        return names
    con = sqlite3.connect('file:%s?mode=ro' % REGISTRY, uri=True)
    try:
        for sid, name in con.execute('SELECT id,name FROM schools'):
            names[str(sid)] = str(name or '')
    finally:
        con.close()
    return names


def _dbs():
    result = []
    main = BASE / 'personas.sqlite3'
    if main.exists():
        result.append(main)
    for path in sorted((BASE / 'tenants').glob('*/personas.sqlite3')):
        result.append(path)
    return result


def _clean_derived(con, circle):
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='anonymous_plans'").fetchone():
        con.execute('DELETE FROM anonymous_plans WHERE circle=?', (circle,))
    con.execute("DELETE FROM settings WHERE circle=? AND scope='material_timeline_anonymous'", (circle,))
    row = con.execute("SELECT value FROM settings WHERE circle=? AND scope='posting_next'", (circle,)).fetchone()
    if not row:
        return
    try:
        meta = json.loads(row[0])
    except (TypeError, ValueError):
        return
    fields = meta.get('fields') or {}
    kept = {key: value for key, value in fields.items()
            if key not in {'anonymous_start_hour', 'anonymous_end_hour', 'anonymous_daily_limit'}}
    if kept == fields:
        return
    meta['fields'] = kept
    if not kept:
        meta.pop('at', None)
    con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                (circle, 'posting_next', json.dumps(meta, ensure_ascii=False)))


def migrate_db(path, names, apply=False):
    con = sqlite3.connect(str(path), timeout=30)
    rows = []
    try:
        posting_rows = con.execute("SELECT circle,value FROM settings WHERE scope='posting'").fetchall()
        for circle, raw in posting_rows:
            try:
                value = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(value, dict):
                continue
            new, meta = migrate_value(value)
            changed = new != value
            rows.append({
                'db': str(path),
                'school': path.parent.name if path.parent.name != 'huyou-school' else str(circle),
                'name': names.get(path.parent.name, ''),
                'circle': str(circle),
                'changed': changed,
                **meta,
                'before': {'start': meta['old_start'], 'end': meta['old_end'],
                           'count': meta['old_count']},
                'after': {'start': new['anonymous_start_hour'], 'end': new['anonymous_end_hour'],
                          'count': new['anonymous_daily_limit']},
            })
            if apply and changed:
                con.execute("UPDATE settings SET value=? WHERE circle=? AND scope='posting'",
                            (json.dumps(new, ensure_ascii=False), circle))
                if meta.get('effective_changed'):
                    _clean_derived(con, circle)
        if apply:
            con.commit()
    finally:
        con.close()
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    names = _registry_names()
    all_rows = []
    for db in _dbs():
        try:
            all_rows.extend(migrate_db(db, names, apply=args.apply))
        except Exception as error:
            all_rows.append({'db': str(db), 'error': type(error).__name__ + ': ' + str(error)[:160]})
    for row in all_rows:
        print(json.dumps(row, ensure_ascii=False, sort_keys=True))
    print(json.dumps({'apply': bool(args.apply), 'rows': len(all_rows),
                      'changed': sum(1 for row in all_rows if row.get('changed')),
                      'errors': sum(1 for row in all_rows if row.get('error'))}, ensure_ascii=False))


if __name__ == '__main__':
    main()