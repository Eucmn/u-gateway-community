"""1.0 上线前的体验续期：没付费的圈子到期前自动续一天。

规则（圈主 2026-11-13 定）：
- V1.0 正式上线前：体验用户到期就自动续 1 天，后台看到的有效期一直只剩一天。
- V1.0 正式上线后：不再续期，到期即停，必须后台手动设为付费才恢复。

开关存在 registry 的 platform_flags 表：k='v1_released'，v='1' 表示已上线。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json
import os
import sqlite3
import threading
import time

DB = os.environ.get('HUYOU_REGISTRY', (_data_home() + '/registry/registry.sqlite3'))
DAY = 86400
INTERVAL = 600          # 每 10 分钟检查一次
STAMP = 'trial_extend'  # events 里的标记，用来限制每校每天只记一条


def _connect():
    con = sqlite3.connect(DB, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def _flags(con):
    con.execute("CREATE TABLE IF NOT EXISTS platform_flags(k TEXT PRIMARY KEY, v TEXT NOT NULL DEFAULT '')")


def released(con):
    _flags(con)
    row = con.execute("SELECT v FROM platform_flags WHERE k='v1_released'").fetchone()
    return bool(row and str(row['v']) == '1')


def set_released(con, on):
    _flags(con)
    con.execute("INSERT OR REPLACE INTO platform_flags(k,v) VALUES('v1_released',?)", ('1' if on else '0',))
    con.commit()
    return bool(on)


def _paid(con):
    """已标记付费的圈子集合；没有 billing 表时视为都没付费。"""
    try:
        return {str(r[0]) for r in con.execute("SELECT school FROM circle_billing WHERE COALESCE(paid,0)=1")}
    except sqlite3.Error:
        return set()


def _targets(con):
    cols = {r[1] for r in con.execute("PRAGMA table_info(schools)")}
    own = 'COALESCE(s.own,0)' if 'own' in cols else '0'
    arch = 'COALESCE(s.archived,0)' if 'archived' in cols else '0'
    sqs = 'COALESCE(s.suspended,0)' if 'suspended' in cols else '0'
    sql = ("SELECT s.id, s.name, t.circle, %s AS own, %s AS archived, %s AS suspended "
           "FROM schools s LEFT JOIN tenants t ON t.school=s.id" % (own, arch, sqs))
    out = []
    for row in con.execute(sql):
        if row['own'] or row['archived'] or row['suspended']:
            continue
        # service_access / circle_billing 的 circle 列里存的其实是学校 id。
        key = str(row['id'])
        out.append({'school': row['id'], 'name': row['name'], 'key': key,
                    'circle': str(row['circle'] or '')})
    return out


def _recent(con, circle, now):
    row = con.execute("SELECT 1 FROM events WHERE circle=? AND category='platform' AND at>? AND detail LIKE ?",
                      (circle, now - DAY, '%"action": "体验自动续期"%')).fetchone()
    return bool(row)


def tick(now=None, dry=False):
    """返回本次续了几个。dry=True 时只算不改。"""
    now = int(time.time() if now is None else now)
    con = _connect()
    try:
        if released(con):
            return {'released': True, 'renewed': 0}
        paid = _paid(con)
        renewed = []
        for item in _targets(con):
            circle = item['key']
            if circle in paid:
                continue
            row = con.execute("SELECT expires FROM service_access WHERE circle=?", (circle,)).fetchone()
            if not row:
                continue
            expires = int(row['expires'] or 0)
            if expires and expires - now > DAY:
                continue          # 还没到最后一天，不动
            new_expires = now + DAY
            renewed.append({'school': item['name'], 'circle': circle,
                            'old': expires, 'new': new_expires})
            if dry:
                continue
            if row is not None:
                con.execute("UPDATE service_access SET expires=? WHERE circle=?", (new_expires, circle))
            else:
                con.execute("INSERT INTO service_access(circle,starts,expires,opened) VALUES(?,?,?,?)",
                            (circle, now, new_expires, now))
            if not _recent(con, circle, now):
                con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
                            (circle, 'platform', now, json.dumps(
                                {'action': '体验自动续期', 'old': expires, 'new': new_expires,
                                 'note': 'V1.0 上线前体验用户自动续一天'}, ensure_ascii=False)))
        if not dry:
            con.commit()
        return {'released': False, 'renewed': len(renewed), 'items': renewed[:20]}
    finally:
        con.close()


def _loop():
    while True:
        try:
            result = tick()
            if result.get('renewed'):
                print('[trial] 自动续期 %d 个圈子' % result['renewed'], flush=True)
        except Exception as error:
            print('[trial] 续期失败:', type(error).__name__, str(error)[:200], flush=True)
        time.sleep(INTERVAL)


def start():
    threading.Thread(target=_loop, daemon=True, name='trial-roll').start()


if __name__ == '__main__':
    print(json.dumps(tick(dry='--apply' not in os.sys.argv), ensure_ascii=False, indent=1))
