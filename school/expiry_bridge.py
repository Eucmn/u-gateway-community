
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import datetime as dt
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Shanghai')
ROOT = Path((_data_home() + '/registry'))


def run(db, now):

    return 'disabled', 0
    today = now.date().isoformat()
    stamp = int(now.timestamp())
    midnight = int(dt.datetime.combine(now.date()+dt.timedelta(days=1), dt.time.min, TZ).timestamp())
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS expiry_bridge_log (
                     school TEXT, day TEXT, old_expiry INTEGER, new_expiry INTEGER,
                     PRIMARY KEY(school, day))''')
        rows = db.execute('''
            SELECT a.circle, a.expires FROM service_access a
            JOIN schools s ON s.id=a.circle JOIN tenants t ON t.school=s.id AND t.circle<>''
            LEFT JOIN circle_billing b ON b.school=s.id
            WHERE COALESCE(b.paid,0)=0 AND s.archived=0 AND s.suspended=0
              AND a.day_rule=1 AND a.opened<=? AND a.expires>? AND a.expires=?
              AND NOT EXISTS (SELECT 1 FROM expiry_bridge_log l WHERE l.school=s.id AND l.day=?)
        ''', (stamp, stamp, midnight, today)).fetchall()
        for school, expiry in rows:
            new_expiry = expiry + 86400
            db.execute('UPDATE service_access SET expires=? WHERE circle=?', (new_expiry, school))
            db.execute('INSERT INTO expiry_bridge_log VALUES (?,?,?,?)', (school,today,expiry,new_expiry))
    return 'active', len(rows)


if __name__ == '__main__':
    with sqlite3.connect(ROOT/'registry.sqlite3', timeout=20) as db:
        state, count = run(db,dt.datetime.now(TZ))
    print(f'{state}, extended {count}')
