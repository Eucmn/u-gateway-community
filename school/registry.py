"""Central account/entitlement authority; business data stays school-local."""
import os,sqlite3,contextlib,re,secrets,time
from pathlib import Path
DB=Path(os.environ['HUYOU_REGISTRY'])
BASE=Path(os.environ['HUYOU_TENANTS'])
@contextlib.contextmanager
def connect():
 c=sqlite3.connect(DB,timeout=20)
 try:
  with c:yield c
 finally:c.close()
def schema(c):
 c.execute('CREATE TABLE IF NOT EXISTS tenants(school TEXT PRIMARY KEY,circle TEXT UNIQUE,legacy INTEGER NOT NULL DEFAULT 0,bound_at INTEGER)')
def trial_schema(c):
 """自助申请记录。有记录且 promoted_at 为空 = 体验学校；转正后保留来源记录。"""
 c.execute('CREATE TABLE IF NOT EXISTS trial_apps(id INTEGER PRIMARY KEY AUTOINCREMENT,'
           'school TEXT NOT NULL UNIQUE,circle_name TEXT NOT NULL,wechat TEXT NOT NULL,'
           "ip TEXT NOT NULL DEFAULT '',ua TEXT NOT NULL DEFAULT '',at INTEGER NOT NULL,"
           "code TEXT NOT NULL DEFAULT '',regen_at INTEGER,promoted_at INTEGER)")
 c.execute('CREATE INDEX IF NOT EXISTS trial_apps_wechat ON trial_apps(wechat)')
 # 后加的两列：老库用 ALTER 补，老数据留空不影响。
 _cols={r[1] for r in c.execute('PRAGMA table_info(trial_apps)')}
 if 'admin_uid' not in _cols:c.execute('ALTER TABLE trial_apps ADD COLUMN admin_uid TEXT')
 if 'name_real' not in _cols:c.execute('ALTER TABLE trial_apps ADD COLUMN name_real TEXT')
 c.execute('CREATE INDEX IF NOT EXISTS trial_apps_name ON trial_apps(circle_name)')
def info(school):
 with connect() as c:
  cols={r[1] for r in c.execute('PRAGMA table_info(schools)')}
  beta='COALESCE(s.beta,0)' if 'beta' in cols else '0'
  r=c.execute('SELECT s.id,s.name,s.suspended,t.circle,COALESCE(t.legacy,0),'+beta+' FROM schools s LEFT JOIN tenants t ON t.school=s.id WHERE s.id=?',(school,)).fetchone()
 if not r:raise ValueError('学校不存在')
 return {'school':r[0],'name':r[1],'suspended':bool(r[2]),'circle':r[3] or '', 'legacy':bool(r[4]),'beta':bool(r[5])}
def work(school):
 if not re.fullmatch('[0-9a-f]{16,40}',school):raise ValueError('学校编号无效')
 value=info(school)
 return BASE if value['legacy'] else BASE/'tenants'/school
def code(school):
 info(school)
 return Path(__file__).parent / 'server.py'

def local_access(con,school):
 # The local instance has one administrator and one school. No subscription service.
 row=con.execute("""SELECT s.suspended,s.archived FROM schools s
    JOIN local_instance i ON i.school=s.id AND i.id=1
    JOIN school_accounts a ON a.school=s.id WHERE s.id=?""",(school,)).fetchone()
 active=bool(row and not row[0] and not row[1])
 state='local' if active else 'suspended'
 life={'state':state,'label':'本地运行' if active else '已停用',
       'auto':active and os.environ.get('HUYOU_BACKGROUND')=='1',
       'write':active,'login':active,'trial':False,'expires':None}
 return {'active':active,'state':'active' if active else state,'expires':None,
         'local':True,'operational':life['auto'],'lifecycle':life,
         'lifecycle_label':life['label'],'lifecycle_state':state,
         'login':active,'write':active,'self_model':True}

def access(school):
 with connect() as con:return local_access(con,school)
def session(cookie):
 import school_auth
 with connect() as c:return school_auth.school_of(c,cookie)
def bind(school,circle):
 if not str(circle).isdigit():raise ValueError('圈子编号无效')
 with connect() as c:
  schema(c);old=c.execute('SELECT circle FROM tenants WHERE school=?',(school,)).fetchone()
  if old and old[0] and old[0]!=circle:raise ValueError('已绑定圈子，不能自行更换')
  try:c.execute('INSERT INTO tenants(school,circle,bound_at) VALUES(?,?,?) ON CONFLICT(school) DO UPDATE SET circle=excluded.circle,bound_at=excluded.bound_at',(school,circle,int(time.time())))
  except sqlite3.IntegrityError:raise ValueError('该圈子已绑定其他学校后台') from None
  import material_codes
  row=c.execute('SELECT name FROM schools WHERE id=?',(school,)).fetchone()
  material_codes.ensure(c,school,circle,row[0] if row else "")
