"""匿名昵称台账：记录每个身份上一次改名的时间。

平台规则是匿名昵称 7 天才能改一次，所以以「改名核验通过」的时刻为起点记账。
帖子 3 天就被平台删掉、昵称也会被遗忘，所以发帖本身不受这个 7 天约束，
只有「换新昵称」才受约束。
"""
import datetime,time
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')

ROTATION_DAYS=7
# 天花板：圈主最多能设这么多条
MAX_PER_NIGHT=80
# 默认值：19:00–次日07:00 十二小时，约 3 条/小时
DEFAULT_PER_NIGHT=36

def schema(con):
 con.execute('CREATE TABLE IF NOT EXISTS anonymous_rotation(circle TEXT,actor TEXT,last_at INTEGER,last_day TEXT,name TEXT,feed_id TEXT,PRIMARY KEY(circle,actor))')
 # 建完立刻提交。建表语句也在事务里，后面只要有人 rollback，这张表就跟着没了，

 con.commit()

def _day(ts):
 return datetime.datetime.fromtimestamp(int(ts),TZ).date().isoformat()

def seed(con,circle):
 """用历史刷新记录补一次账，避免上线第一晚把刚改过名的身份又选一遍。"""
 schema(con)
 if not con.execute("SELECT 1 FROM sqlite_master WHERE name='anonymous_refresh'").fetchone():return
 for actor,at in con.execute("SELECT actor,MAX(updated) FROM anonymous_refresh WHERE circle=? AND state='verified' GROUP BY actor",(circle,)).fetchall():
  if not at:continue
  con.execute('INSERT OR IGNORE INTO anonymous_rotation VALUES(?,?,?,?,?,?)',(circle,str(actor),int(at),_day(at),'',''))

def mark(con,circle,actor,now=None,name='',feed_id=''):
 schema(con);at=int(now or time.time())
 con.execute('INSERT OR REPLACE INTO anonymous_rotation VALUES(?,?,?,?,?,?)',(circle,str(actor),at,_day(at),name or '',feed_id or ''))

def last_used(con,circle):
 schema(con)
 return {r[0]:int(r[1] or 0) for r in con.execute('SELECT actor,last_at FROM anonymous_rotation WHERE circle=?',(circle,))}

def available(con,circle,ids,now=None,days=ROTATION_DAYS):
 """距上次改名已满 7 天、可以换新昵称的身份。"""
 seed(con,circle)
 now=int(now or time.time());cool=days*86400
 used=last_used(con,circle)
 return [str(x) for x in ids if now-used.get(str(x),0)>=cool]

def cooling(con,circle,ids,now=None,days=ROTATION_DAYS):
 seed(con,circle)
 now=int(now or time.time());cool=days*86400
 used=last_used(con,circle)
 return {str(x):used.get(str(x),0)+cool for x in ids if 0<=now-used.get(str(x),0)<cool}
