"""Cross-worker admission control for the platform's shared free text model."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

from contextlib import contextmanager, closing
from contextvars import ContextVar
from pathlib import Path
import logging
import sqlite3
import time

DB = Path((_data_home() + '/school/free-model-queue.sqlite3'))
REGISTRY = Path((_data_home() + '/registry/registry.sqlite3'))
LEASE = 150
_unit = ContextVar("free_logical_unit", default=None)
TICKET_TTL = 150
SPACING = 3


class Waiting(Exception):
    pass


def _connect(path):
    con = sqlite3.connect(path, timeout=2)
    con.execute('CREATE TABLE IF NOT EXISTS free_tickets(upstream TEXT,school TEXT,'
                'priority INTEGER,queued INTEGER,touched INTEGER,PRIMARY KEY(upstream,school))')
    con.execute('CREATE TABLE IF NOT EXISTS free_lanes(upstream TEXT PRIMARY KEY,'
                'busy_until INTEGER,next_at INTEGER,urgent_streak INTEGER)')
    con.execute('CREATE TABLE IF NOT EXISTS free_admissions(at INTEGER,school TEXT,'
                'tool_paid INTEGER,urgent INTEGER,wait_seconds INTEGER)')
    con.execute('CREATE INDEX IF NOT EXISTS free_admissions_at ON free_admissions(at)')
    con.commit()
    return con


def tool_paid(school, now, path=REGISTRY):
    """Read effective tool entitlement. Model spending is irrelevant to this check."""
    with closing(sqlite3.connect(f'file:{path}?mode=ro',uri=True,timeout=2)) as con:
        return con.execute(
            """SELECT 1 FROM circle_billing b
               JOIN schools s ON s.id=b.school
               JOIN school_cards k ON k.school=s.id
               JOIN service_access a ON a.circle=s.id
               WHERE b.school=? AND b.paid=1 AND k.used=1 AND s.suspended=0
                 AND s.archived=0 AND a.opened<=? AND a.expires>?""",
            (school,now,now),
        ).fetchone() is not None


def acquire(upstream, school, urgent, now, path=DB, *, paid=False):
    with closing(_connect(path)) as con, con:
        con.execute('BEGIN IMMEDIATE')
        con.execute('DELETE FROM free_tickets WHERE upstream=? AND touched<?',
                    (upstream, now-TICKET_TTL))
        # Existing priority values 0 and 1 remain valid ordinary tickets.
        priority=2*int(paid)+int(urgent)
        con.execute('INSERT INTO free_tickets VALUES(?,?,?,?,?) '
                    'ON CONFLICT(upstream,school) DO UPDATE SET '
                    'priority=2*(excluded.priority/2)+max(priority%2,excluded.priority%2),'
                    'touched=excluded.touched',(upstream,school,priority,now,now))
        busy, next_at, streak = con.execute(
            'SELECT busy_until,next_at,urgent_streak FROM free_lanes WHERE upstream=?',
            (upstream,)).fetchone() or (0,0,0)
        if now < max(busy,next_at):
            return None
        # Tool entitlement comes first. The urgent burst limit applies within that tier.
        head=con.execute('SELECT school,priority,queued FROM free_tickets WHERE upstream=? '
                         'ORDER BY priority/2 DESC,'
                         'CASE WHEN ?<3 THEN -(priority%2) ELSE priority%2 END,queued,rowid LIMIT 1',
                         (upstream,streak)).fetchone()
        if head[0]!=school:
            return None
        lease=now+LEASE
        con.execute('INSERT OR REPLACE INTO free_lanes VALUES(?,?,?,?)',
                    (upstream,lease,now+SPACING,min(3,streak+1) if head[1]%2 else 0))
        con.execute('INSERT INTO free_admissions VALUES(?,?,?,?,?)',
                    (now,school,head[1]//2,head[1]%2,max(0,now-head[2])))
        con.execute('DELETE FROM free_admissions WHERE at<?',(now-14*86400,))
        con.execute('DELETE FROM free_tickets WHERE upstream=? AND school=?',(upstream,school))
        return lease


def release(upstream, lease, now, cooldown=0, path=DB):
    with closing(_connect(path)) as con, con:
        con.execute('UPDATE free_lanes SET busy_until=0,next_at=max(next_at,?) '
                    'WHERE upstream=? AND busy_until=?',(now+cooldown,upstream,lease))


def _release_unit(unit):
    for upstream,(lease,cooldown) in unit.items():
        try:
            release(upstream,lease,int(time.time()),cooldown)
        except sqlite3.Error:
            pass


@contextmanager
def task():
    if _unit.get() is not None:
        yield
        return
    unit={}
    token=_unit.set(unit)
    try:
        yield
    finally:
        _unit.reset(token)
        _release_unit(unit)


def _renew(upstream,lease,now,path=DB):
    with closing(_connect(path)) as con, con:
        new=max(lease+1,now+LEASE)
        result=con.execute('UPDATE free_lanes SET busy_until=? WHERE upstream=? AND busy_until=? AND busy_until>?',
                           (new,upstream,lease,now))
        return new if result.rowcount else None


@contextmanager
def admission(upstream, school, urgent):
    with task():
        unit=_unit.get()
        try:
            now=int(time.time())
            if upstream in unit:
                old,cooldown=unit[upstream]
                if cooldown:
                    raise Waiting('免费模型上游限流，等待恢复')
                lease=_renew(upstream,old,now)
            else:
                lease=acquire(upstream,school,urgent,now,paid=tool_paid(school,now))
        except sqlite3.Error as exc:
            logging.getLogger(__name__).exception('免费模型准入数据库操作失败')
            raise Waiting('免费模型排队暂不可用') from exc
        if lease is None:
            raise Waiting('免费模型排队中，等待轮到本圈')
        unit[upstream]=(lease,0)
        try:
            yield
        except Exception as exc:
            if getattr(exc,'code',None)==429:
                delay=(exc.headers or {}).get('Retry-After','')
                unit[upstream]=(lease,max(30,int(delay)) if str(delay).isdigit() else 60)
            raise
