"""Beijing-calendar entitlements: immediate access, count from next midnight."""
import datetime,time,math
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')
from term_calendar import window

def schema(con):
 con.execute('CREATE TABLE IF NOT EXISTS service_access(circle TEXT PRIMARY KEY,starts INTEGER,expires INTEGER)')
 columns={r[1] for r in con.execute('PRAGMA table_info(service_access)')}
 if 'opened' not in columns:con.execute('ALTER TABLE service_access ADD COLUMN opened INTEGER')
 if 'day_rule' not in columns:con.execute('ALTER TABLE service_access ADD COLUMN day_rule INTEGER NOT NULL DEFAULT 0')
 con.execute('CREATE TABLE IF NOT EXISTS circle_lifecycle(''school TEXT PRIMARY KEY, stopped_at INTEGER NOT NULL DEFAULT 0, updated INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT \'\')')
 for circle,oldstart,oldend in con.execute('SELECT circle,starts,expires FROM service_access WHERE day_rule=0').fetchall():
  if oldstart is None or oldend is None:continue
  days=max(1,min(3650,int(round((oldend-oldstart)/86400))))
  starts,expires=window(oldstart,days)
  con.execute('UPDATE service_access SET opened=?,starts=?,expires=?,day_rule=1 WHERE circle=?',(oldstart,starts,expires,circle))
def grant(con,circle,days,now=None,renew=False,base=None):
 """base=起算基准（默认当前时刻）。开通日早于激活日时传建校时间，
 这样「走流程」的那几天不会被算成新的一天。"""
 schema(con);now=int(time.time() if now is None else now)
 start_from=int(now if base is None else min(int(base),now))
 starts,expires=window(start_from,days)
 old=con.execute('SELECT opened,starts,expires FROM service_access WHERE circle=?',(circle,)).fetchone()
 if renew and old and old[2] is not None and now<old[2]:
  opened,starts=(old[0] if old[0] is not None else start_from),(old[1] if old[1] is not None else starts);expires=old[2]+days*86400
 else:opened=start_from
 con.execute('INSERT INTO service_access(circle,starts,expires,opened,day_rule) VALUES(?,?,?,?,1) ON CONFLICT(circle) DO UPDATE SET starts=excluded.starts,expires=excluded.expires,opened=excluded.opened,day_rule=1',(circle,starts,expires,opened))
 try:
  con.execute('UPDATE circle_lifecycle SET stopped_at=0,updated=?,reason=? WHERE school=?',(now,'',circle))
 except Exception:pass
 return status(con,circle,now)
def status(con,circle,now=None):
 schema(con);now=int(time.time() if now is None else now)
 row=con.execute('SELECT opened,starts,expires FROM service_access WHERE circle=?',(circle,)).fetchone()
 if not row:return {'state':'unconfigured','active':False,'starts':None,'expires':None,'opened':None}
 suspended=False
 if con.execute("SELECT 1 FROM sqlite_master WHERE name='schools'").fetchone():
  school=con.execute('SELECT suspended FROM schools WHERE id=?',(circle,)).fetchone();suspended=bool(school and school[0])
 if row[0] is None or row[2] is None:return {'state':'unconfigured','active':False,'opened':row[0],'starts':row[1],'expires':row[2],'timezone':'Asia/Shanghai'}
 active=row[0]<=now<row[2] and not suspended
 return {'state':'suspended' if suspended else 'active' if active else 'expired','active':active,'opened':row[0],'starts':row[1],'expires':row[2],'timezone':'Asia/Shanghai'}
