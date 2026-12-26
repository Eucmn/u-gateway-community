
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import re
import urllib.parse
import circle_membership
import billing
"""总后台圈子登记与单校服务期管理。

所有圈子平级：没有「主校」这个身份，唯一默认圈子只是最早的登记项，
卡密、注册、登录、有效期走完全相同的流程。
"""
import os,secrets,time,json,sqlite3
import service_access,school_cards,school_auth,release_info,notices,registry,material_codes
import lifecycle
OWN = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
OWN_NAME='本地圈子'

SWITCH_DIR=(_data_home() + '/gateway/switch-allow')
def _switch_allowed(school):
 try:
  account=_account_of(school)
  if account and os.path.exists(os.path.join(SWITCH_DIR,account+'.json')):
   return True
  return os.path.exists(os.path.join(SWITCH_DIR,str(school)+'.json'))
 except Exception:
  return False
def _account_of(school):
 try:
  db=os.environ.get('HUYOU_REGISTRY',(_data_home() + '/registry/registry.sqlite3'))
  c=sqlite3.connect('file:'+db+'?mode=ro',uri=True,timeout=15)
  try:
   row=c.execute('SELECT username FROM school_accounts WHERE school=?',(school,)).fetchone()
  finally:
   c.close()
  return (row[0] or '') if row else ''
 except Exception:
  return ''
def _safe_av(base_dir,fname):
 fn=str(fname or '').strip()
 if not fn or '/' in fn or '\\' in fn or '..' in fn:raise ValueError('文件名无效')
 p=os.path.join(base_dir,fn)
 if os.path.islink(p):raise ValueError('不允许符号链接')
 rp=os.path.realpath(p);bd=os.path.realpath(base_dir)
 if not rp.startswith(bd+os.sep):raise ValueError('文件路径越界')
 return rp

def _write_switch(path,enabled):
 base_dir=os.path.realpath(SWITCH_DIR)
 target=os.path.realpath(path)
 if not target.startswith(base_dir+os.sep) or os.path.islink(path):
  raise ValueError('开关路径越界')
 if enabled:
  tmp=target+'.tmp.'+str(os.getpid())
  with open(tmp,'w',encoding='utf-8') as f:
   json.dump({'enabled':True,'at':int(time.time())},f,ensure_ascii=False)
  os.chmod(tmp,0o644)
  os.replace(tmp,target)
 else:
  try:
   os.remove(target)
  except FileNotFoundError:
   pass
def _set_switch(school,enabled):
 os.makedirs(SWITCH_DIR,exist_ok=True)
 # 权限归账号：先写账号文件（U 门户按这个判断），再双写学校文件做过渡。
 account=_account_of(school)
 if account:
  _write_switch(os.path.join(SWITCH_DIR,account+'.json'),enabled)
 _write_switch(os.path.join(SWITCH_DIR,str(school)+'.json'),enabled)

_SCHEMA_READY=False
def schema(con):
 global _SCHEMA_READY
 if _SCHEMA_READY:return
 con.execute('CREATE TABLE IF NOT EXISTS schools(id TEXT PRIMARY KEY,name TEXT NOT NULL,note TEXT NOT NULL DEFAULT \'\',own INTEGER NOT NULL DEFAULT 0,suspended INTEGER NOT NULL DEFAULT 0,created INTEGER NOT NULL,days INTEGER NOT NULL DEFAULT 31)')
 columns={r[1] for r in con.execute('PRAGMA table_info(schools)')}
 if 'days' not in columns:con.execute('ALTER TABLE schools ADD COLUMN days INTEGER NOT NULL DEFAULT 31')
 if 'beta' not in columns:con.execute('ALTER TABLE schools ADD COLUMN beta INTEGER NOT NULL DEFAULT 0')
 if 'archived' not in columns:con.execute('ALTER TABLE schools ADD COLUMN archived INTEGER NOT NULL DEFAULT 0')
 con.execute('CREATE TABLE IF NOT EXISTS channel_import_mappings('
             'id TEXT PRIMARY KEY,channel_tenant_id TEXT NOT NULL DEFAULT \'\','
             'channel_school_id TEXT NOT NULL DEFAULT \'\',source_alias TEXT NOT NULL DEFAULT \'\','
             'source_guild_id TEXT NOT NULL,cli_guild_id TEXT NOT NULL DEFAULT \'\','
             'target_school_id TEXT NOT NULL,target_circle_id TEXT NOT NULL,'
             'target_school_name TEXT NOT NULL DEFAULT \'\',material_prefix TEXT NOT NULL DEFAULT \'\','
             'allowed_boards TEXT NOT NULL DEFAULT \'[]\',authorized INTEGER NOT NULL DEFAULT 0,'
             'authorization_note TEXT NOT NULL DEFAULT \'\',created INTEGER NOT NULL,updated INTEGER NOT NULL)')
 con.execute('CREATE INDEX IF NOT EXISTS channel_import_mappings_circle '
             'ON channel_import_mappings(target_circle_id)')
 con.execute('CREATE TABLE IF NOT EXISTS channel_read_sources('
             'id TEXT PRIMARY KEY,guild_id TEXT NOT NULL,source_name TEXT NOT NULL DEFAULT \'\','
             'target_school_id TEXT NOT NULL DEFAULT \'\',target_circle_id TEXT NOT NULL DEFAULT \'\','
             'boards TEXT NOT NULL DEFAULT \'[]\',max_pages INTEGER NOT NULL DEFAULT 1,'
             'enabled INTEGER NOT NULL DEFAULT 0,authorization_note TEXT NOT NULL DEFAULT \'\','
             'created INTEGER NOT NULL,updated INTEGER NOT NULL)')
 service_access.schema(con)
 school_auth.schema(con)
 billing.schema(con)
 registry.trial_schema(con)
 for uid in [r[0] for r in con.execute('SELECT id FROM schools')]:school_cards.ensure(con,uid)
 _SCHEMA_READY=True

def access(con,circle,now=None):
 """卡密没使用过=待激活：有效期还没开始算。"""
 schema(con);card=con.execute('SELECT used FROM school_cards WHERE school=?',(circle,)).fetchone()
 if not card or not card[0]:
  # 还没激活，但期限基准已经是开通日，直接把预计起止算出来给前端
  row=con.execute('SELECT created,days FROM schools WHERE id=?',(circle,)).fetchone()
  starts=expires=None
  if row and row[0]:
   try:starts,expires=service_access.window(int(row[0]),int(row[1] or 31))
   except Exception:starts=expires=None
  return {'state':'pending','active':False,'starts':starts,'expires':expires,
          'opened':int(row[0]) if row and row[0] else None,'projected':True,'timezone':'Asia/Shanghai'}
 a=service_access.status(con,circle,now)
 life=lifecycle.state(con,circle,now,persist=True)
 a['lifecycle']=life
 a['lifecycle_label']=life.get('label') or ''
 a['lifecycle_state']=life.get('state') or ''
 a['operational']=bool(life.get('auto'))
 a['active']=bool(life.get('auto'))
 a['login']=bool(life.get('login'))
 a['write']=bool(life.get('write'))
 a['credit_balance']=int(life.get('credit') or 0)
 a['credit_enabled']=bool(life.get('credit_enabled'))
 a['self_model']=bool(life.get('self_model'))
 if life.get('state') in ('trial','paid','expired_credit'):
  a['state']='active'
 elif life.get('state') in ('stopped','locked'):
  a['state']='expired'
 elif life.get('state')=='suspended':
  a['state']='suspended'
 elif life.get('state')=='pending':
  a['state']='pending'
 row=con.execute('SELECT suspended FROM schools WHERE id=?',(circle,)).fetchone()
 if row and row[0]:a.update(active=False,state='suspended')
 return a

def _days(value,default=31):
 if value in (None,''):return default
 if isinstance(value,bool) or not isinstance(value,int) or not 1<=value<=3650:raise ValueError('有效天数须为1至3650的整数')
 return value

def _secret_key():
    """总后台自己的加密密钥，只在本机，600。"""
    from pathlib import Path
    from cryptography.fernet import Fernet
    p=Path((_data_home() + '/admin/secret.key'))
    if not p.exists():
        p.write_bytes(Fernet.generate_key())
        os.chmod(p,0o600)
    return p.read_bytes()

def _enc(text):
    from cryptography.fernet import Fernet
    return Fernet(_secret_key()).encrypt(str(text).encode()).decode()

def _dec(token):
    from cryptography.fernet import Fernet
    return Fernet(_secret_key()).decrypt(str(token).encode()).decode()

def _school_db(school):
 return (_data_home() + '/school/tenants/%s/personas.sqlite3')%school

def _uploads_db(school):
 """读待审头像用哪张库。

 总后台跑在 huyou-admin 账号下，进不去 data/school（750 且属主是
 huyou-school），直接开原库会 EACCES，被上层 except 吞掉后就变成「一条待审都
 没有」。stats_snapshot 每 5 分钟把各校库整份复制到 data/stats，那里
 是 644，读得到。快照没有时再回落原库，交给调用方决定要不要跳过。
 """
 snap=(_data_home() + '/stats/%s.sqlite3')%school
 if os.path.exists(snap):return snap
 return _school_db(school)


def _own_model(school,purpose='text'):
 """Scoped settings only; unknown read state blocks allocation instead of overwriting."""
 from pathlib import Path
 with registry.connect() as reg:
  row=reg.execute('SELECT circle,legacy FROM tenants WHERE school=?',(school,)).fetchone()
 if not row or not row[0]:return 0
 path=Path((_data_home() + '/school/personas.sqlite3')) if row[1] else Path((_data_home() + '/school/tenants'))/str(school)/'personas.sqlite3'
 try:
  if not path.exists():return 0
  c=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=15)
  try:r=c.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(str(row[0]),'model' if purpose=='text' else 'vision')).fetchone()
  finally:c.close()
  d=json.loads(r[0]) if r else {}
  return int(bool(d.get('provider') or d.get('model')))
 except (OSError,sqlite3.Error,ValueError):

  # 退回 root 每 5 分钟生成的只读快照（DELETE 模式），最多滞后 5 分钟，不再显示「待确认」。
  try:
   snap=sqlite3.connect(('file:' + _data_home() + '/stats/%s.sqlite3?mode=ro')%school,uri=True,timeout=15)
   try:r=snap.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(str(row[0]),'model' if purpose=='text' else 'vision')).fetchone()
   finally:snap.close()
  except Exception:return -1
  d=json.loads(r[0]) if r else {}
  return int(bool(d.get('provider') or d.get('model')))

_MODELS_SCHEMA_READY=False
def _models_schema(con):
    global _MODELS_SCHEMA_READY
    if _MODELS_SCHEMA_READY:return
    _MODELS_SCHEMA_READY=True
    con.execute('CREATE TABLE IF NOT EXISTS platform_models('
                'id TEXT PRIMARY KEY,name TEXT NOT NULL,provider TEXT NOT NULL,'
                'base_url TEXT,key_enc TEXT NOT NULL,uses_text INTEGER NOT NULL DEFAULT 1,'
                'uses_image INTEGER NOT NULL DEFAULT 0,created INTEGER NOT NULL)')
    con.execute('CREATE TABLE IF NOT EXISTS model_assignments('
                'school TEXT NOT NULL,model_id TEXT NOT NULL,uses_text INTEGER NOT NULL DEFAULT 0,'
                'uses_image INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(school,model_id))')
    for col in ('uses_text','uses_image'):
        try:con.execute('ALTER TABLE model_assignments ADD COLUMN %s INTEGER NOT NULL DEFAULT 0' % col)
        except Exception:pass

def _circle(con,school):
 """该圈子已绑定的圈子编号；未绑定或表不存在时返回空串。"""
 try:row=con.execute('SELECT circle FROM tenants WHERE school=?',(school,)).fetchone()
 except Exception:return ''
 return (row[0] or '') if row else ''

def _archived(con,circle):
 """归档时间戳；0 表示没归档。"""
 try:row=con.execute('SELECT archived FROM schools WHERE id=?',(circle,)).fetchone()
 except Exception:return 0
 return int(row[0] or 0) if row else 0

def _legacy(con,school):
 """这个圈子是不是自己的主校。主校永远跟最新版，不看推送记录。"""
 try:row=con.execute('SELECT legacy FROM tenants WHERE school=?',(school,)).fetchone()
 except Exception:return False
 return bool(row[0]) if row else False

def _school_versions():
 """每个圈子被推送到哪一版。读不到就当空表，全部跟最新走。"""
 try:
  with open((_data_home() + '/registry/school_versions.json'),encoding='utf-8') as f:d=json.load(f)
  return d if isinstance(d,dict) else {}
 except Exception:return {}

ONLINE_PATH=(_data_home() + '/registry/online')
ONLINE_STALE=3*3600   # 超过这么久没更新，就当「不知道」，不硬说在线或掉线

def _version_of(school,latest,vers,legacy):
 """这个圈子实际读哪一版：优先使用圈子明确分配的版本；主校未指定时回落共用版本。"""
 if legacy:return vers.get(school) or latest
 return vers.get(school) or vers.get('*') or latest

def _online_of(school):
 """管理员账号还登着没。

 单校后台每小时写一次，掉线时也写，所以这个文件就是最新结论。
 超过 3 小时没更新，说明那个后台压根没在跑（或整台机器不通），
 不能拿上次的「在线」当现在的状态。
 """
 try:
  with open(os.path.join(ONLINE_PATH,'%s.json'%school),encoding='utf-8') as f:d=json.load(f)
  at=int(d.get('at') or 0)
  if time.time()-at>ONLINE_STALE:return {'state':'unknown','at':at,'reason':'状态已过期'}
  return {'state':'on' if d.get('online') else 'off','at':at,'reason':str(d.get('reason') or '')[:80]}
 except Exception:
  return {'state':'unknown','at':0,'reason':''}

def _last_push(con,version):
 """当前这一版全量推过没有；推过就回最后一次的时间、版本、范围。

 只读操作记录，不新建存储。在后台点「全量推送」和口头让我推，
 走的都是同一个 release-push，所以两边都会留在这里。
 版本对不上的一律不算 —— 线上已经 V0.46 了，还拿 V0.44 那次推送
 顶上去，会让人以为新版已经全推过。
 """
 try:
  rows=con.execute("SELECT at,detail FROM events WHERE circle='__platform__' AND detail LIKE '%release-push%' ORDER BY id DESC LIMIT 200").fetchall()
 except Exception:rows=[]
 for at,detail in rows:
  try:d=json.loads(detail or '{}')
  except Exception:continue
  if d.get('action')=='release-push' and d.get('scope')=='all' and str(d.get('version') or '')==version:
   return {'at':int(at or 0),'version':str(d.get('version') or ''),'schools':int(d.get('schools') or 0)}
 # 没有记录时按实际数据兜底。命令行推送不写事件，不能因此一直显示「未全量推送」。
 # 未归档学校（主校除外）全都在这一版，就算推过了。
 try:
  ids=[r[0] for r in con.execute('SELECT id FROM schools WHERE archived=0')]
  vers=_school_versions()
  miss=[x for x in ids if not _legacy(con,x) and (vers.get(x) or vers.get('*') or '')!=version]
  if ids and not miss:return {'at':0,'version':version,'schools':len(ids),'inferred':True}
 except Exception:pass
 return {}

DASH_ROOT=(_data_home() + '/school')
SNAP_ROOT=(_data_home() + '/stats')

def _dash_db(school):
 """这个圈子的库在哪。还没部署的返回空串，不要当成 0 条。

 优先读 root 每 5 分钟拍的只读快照：总后台账号对租户目录没有写权限，
 直接读活库会报 attempt to write a readonly database（WAL 建不了 -shm），
 结果是 50 个圈全部读不到、看板上的发帖数一直是 0。
 快照还没生成的新圈才退回活库；两者都没有就返回空串，不拿 0 冒充。
 """
 p=os.path.join(SNAP_ROOT,school+'.sqlite3')
 if os.path.exists(p):return p
 p=os.path.join(DASH_ROOT,'tenants',school,'personas.sqlite3')
 if os.path.exists(p):return p
 if school==OWN:
  p=os.path.join(DASH_ROOT,'personas.sqlite3')
  if os.path.exists(p):return p
 return ''

_POST_CACHE={}


def _dash_posts(path,midnight):
 """累计 / 今日已发帖数，正常和匿名分开数。

 只认「排期发布」且平台确认收下的记录，按 job 去重 ——
 草稿、被拒、结果不明的都不算，否则数字会比实际发出去的多。

 过滤全部交给 SQLite：以前把全部 posting 事件拉回 Python 逐条 json.loads，
 50 个圈合计 14 万条，看板要转好几秒。现在每个圈只回两行聚合结果。
 """
 if not path:return None
 # 快照由 root 每 5 分钟重拍一次，文件没换就没必要重算。
 # 50 个圈每次都开一遍 35MB 快照，光这一项就要 540ms。
 try:_mtime=os.stat(path).st_mtime_ns
 except OSError:return None
 _key=(path,midnight,_mtime)
 _hit=_POST_CACHE.get(_key)
 if _hit is not None:return _hit
 where=(" FROM events WHERE category='posting' AND json_valid(detail)"
        " AND json_extract(detail,'$.action')='排期发布'"
        " AND json_extract(detail,'$.result') IN ('submitted','verified')"
        " AND json_extract(detail,'$.job') IS NOT NULL")
 try:
  con=sqlite3.connect('file:%s?mode=ro'%path,uri=True,timeout=15)
  try:
   def group(extra='',args=()):
    rows=con.execute("SELECT json_extract(detail,'$.kind') k,"
                     " count(DISTINCT json_extract(detail,'$.job')) n"+where+extra+" GROUP BY k",args).fetchall()
    return {('anonymous' if str(k)=='anonymous' else 'normal'):int(n or 0) for k,n in rows}
   every=group()
   today=group(' AND at>=?',(midnight,))
  finally:con.close()
 except Exception:return None
 def pack(m):
  a=m.get('anonymous',0);n=m.get('normal',0)
  return {'posts':a+n,'normal':n,'anonymous':a}
 result={'total':pack(every),'today':pack(today)}
 if len(_POST_CACHE)>400:_POST_CACHE.clear()
 _POST_CACHE[_key]=result
 return result

DASH_SWITCHES=(('posting','enabled','自动发帖',True),
               ('posting','random_enabled','随机发帖',False),
               ('comment','enabled','自动评论',True),
               ('comment','normal_enabled','普通帖评论',False),
               ('comment','anonymous_enabled','匿名帖评论',False))

def _dash_off(path):
 """圈主自己关掉的开关。

 总开关跟 huyou-check 一个口径：存过设置行就按实际值算，缺就是关。
 子项只在明确写了 false 时才算关 —— 大多数人从来没碰过，一律报出来这列就没法看了。
 整个 scope 没存过的圈子不报，那说明还没进过那个页面。
 """
 if not path:return None
 try:
  con=sqlite3.connect('file:%s?mode=ro'%path,uri=True,timeout=15)
  try:rows=con.execute('SELECT scope,value FROM settings').fetchall()
  finally:con.close()
 except Exception:return None
 conf={}
 for scope,value in rows:
  try:conf[str(scope)]=json.loads(value or '{}')
  except Exception:conf[str(scope)]={}
 off=[]
 for scope,key,label,master in DASH_SWITCHES:
  d=conf.get(scope)
  if d is None:continue
  if master:
   if not d.get('enabled'):off.append(label)
  elif d.get(key) is False and d.get('enabled'):off.append(label)
 return off

def dashboard(con,soon_days=3,now=None):
 """数据看板要的那些数，一次算完。

 圈子、有效期、登录都来自 registry 这一张库；发帖数在每个圈子的库里，只读不写。
 读不到就返回 None，前端显示「—」，不拿 0 冒充。
 """
 import datetime
 from zoneinfo import ZoneInfo
 now=int(now or time.time())
 midnight=int(datetime.datetime.now(ZoneInfo('Asia/Shanghai')).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
 accounts={}
 try:
  for school,last in con.execute('SELECT school,last_login FROM school_accounts'):accounts[school]=last
 except Exception:pass
 keys=('schools','active','suspended','expired','pending','soon','new_today',
       'online','offline','no_online','login_today','never_login','off_any',
       'today_posts','today_normal','today_anonymous','total_posts','total_normal','total_anonymous')
 tally={k:0 for k in keys}
 items=[]
 for sid,name,note,susp,created,days,beta in con.execute("SELECT s.id,s.name,s.note,s.suspended,s.created,s.days,s.beta FROM schools s WHERE s.archived=0 AND NOT (s.name='待绑定圈子' AND NOT EXISTS (SELECT 1 FROM tenants t WHERE t.school=s.id AND t.circle IS NOT NULL AND t.circle<>'')) ORDER BY s.created"):
  tally['schools']+=1
  a=access(con,sid)
  state='suspended' if a['state']=='suspended' else ('pending' if a['state']=='pending' else ('active' if a['active'] else 'expired'))
  tally[state]+=1
  left=None
  if a.get('expires'):left=max(0,(int(a['expires'])-now)//86400)
  soon=bool(state=='active' and left is not None and left<=soon_days)
  if soon:tally['soon']+=1
  fresh=int(created)>=midnight
  if fresh:tally['new_today']+=1
  on=_online_of(sid)
  if on['state']=='on':tally['online']+=1
  elif on['state']=='off':tally['offline']+=1
  else:tally['no_online']+=1
  last=accounts.get(sid) or 0
  login_today=bool(last and int(last)>=midnight)
  if login_today:tally['login_today']+=1
  if not last:tally['never_login']+=1
  db=_dash_db(sid)
  posts=_dash_posts(db,midnight)
  off=_dash_off(db)
  if off:tally['off_any']+=1
  today=total=None
  if posts:
   today=posts['today']['posts'];total=posts['total']['posts']
   tally['today_posts']+=today;tally['total_posts']+=total
   tally['today_normal']+=posts['today']['normal'];tally['today_anonymous']+=posts['today']['anonymous']
   tally['total_normal']+=posts['total']['normal'];tally['total_anonymous']+=posts['total']['anonymous']
  items.append({'id':sid,'name':name,'state':state,'days':days,'left':left,'soon':soon,
                'online':on['state'],'online_at':on.get('at') or 0,
                'last_login':int(last or 0),'login_today':login_today,'off':off,
                'today_posts':today,'total_posts':total})
 try:
  tally['apps_today']=con.execute('SELECT COUNT(*) FROM trial_apps WHERE at>=?',(midnight,)).fetchone()[0]
  tally['apps_week']=con.execute('SELECT COUNT(*) FROM trial_apps WHERE at>=?',(now-7*86400,)).fetchone()[0]
 except Exception:
  tally['apps_today']=0;tally['apps_week']=0
 return {'tally':tally,'items':items,'soon_days':soon_days,'checked':now,'midnight':midnight}

AV_JOB={'state':'idle'}


def _channel_sources(con):
 import os,json,re
 root=(_data_home() + '/school/channel-sources')
 items=[]
 try: names=os.listdir(root)
 except OSError: names=[]
 for name in names:
  if not name.endswith('.json'): continue
  school=name[:-5]
  if not re.fullmatch(r'[0-9a-f]{16,40}',school): continue
  try:
   value=json.load(open(os.path.join(root,name),encoding='utf-8'))
  except (OSError,ValueError):
   continue
  row=con.execute('SELECT name FROM schools WHERE id=?',(school,)).fetchone()
  items.append({'school':school,'school_name':row[0] if row else school,
   'guild_id':str(value.get('guild_id') or ''),'name':str(value.get('name') or ''),
   'auth_state':str(value.get('auth_state') or 'auth_required'),
   'last_sync':int(value.get('last_sync') or 0),
   'last_added':int(value.get('last_added') or 0),
   'last_error':str(value.get('last_error') or ''),
   'bound_at':int(value.get('bound_at') or 0),
   'disabled':os.path.exists(os.path.join(root,school+'.disabled'))})
 return {'items':sorted(items,key=lambda x:x['school_name'])}


def _channel_source_toggle(con,body):
 import os,re,time
 school=str(body.get('school') or '')
 if not re.fullmatch(r'[0-9a-f]{16,40}',school): raise ValueError('学校编号无效')
 if not con.execute('SELECT 1 FROM schools WHERE id=?',(school,)).fetchone(): raise ValueError('学校不存在')
 root=(_data_home() + '/school/channel-sources'); os.makedirs(root,exist_ok=True)
 flag=os.path.join(root,school+'.disabled')
 if body.get('disabled'):
  fd=os.open(flag,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o660)
  with os.fdopen(fd,'w',encoding='utf-8') as f:f.write(str(int(time.time())))
  os.chmod(flag,0o660)
 else:
  try:os.remove(flag)
  except FileNotFoundError:pass
 return _channel_sources(con)


def _channel_source_unbind(con,body):
 import os,re
 school=str(body.get('school') or '')
 if not re.fullmatch(r'[0-9a-f]{16,40}',school): raise ValueError('学校编号无效')
 if not con.execute('SELECT 1 FROM schools WHERE id=?',(school,)).fetchone(): raise ValueError('学校不存在')
 try:os.remove((_data_home() + '/school/channel-sources/')+school+'.json')
 except FileNotFoundError:pass
 return _channel_sources(con)


def _reset_counts(con):
 return dict(con.execute('SELECT COALESCE(m.owner_school,s.id),COUNT(*) FROM schools s LEFT JOIN school_memberships m ON m.school=s.id GROUP BY COALESCE(m.owner_school,s.id)'))

def handle(con,body):
 action=body.get('action','list')
 if action=='channel-sources':return _channel_sources(con)
 if action=='channel-source-toggle':return _channel_source_toggle(con,body)
 if action=='channel-source-unbind':return _channel_source_unbind(con,body)
 if action in ('writing-profiles','writing-profile-detail'):
  import sqlite3
  from pathlib import Path
  from contextlib import closing
  billing_by_school=billing.map_schools(con)
  detail=action=='writing-profile-detail'
  items=[]
  for sid,name,created,circle,legacy in con.execute(
      'SELECT s.id,s.name,s.created,t.circle,t.legacy FROM schools s JOIN tenants t ON t.school=s.id WHERE COALESCE(s.archived,0)=0 AND t.circle IS NOT NULL'):
   if detail and sid!=body.get('id'):continue
   if not re.fullmatch(r'[0-9a-f]{16,40}',sid):continue
   row={'id':sid,'name':name,'created':created or 0,'paid':bool(billing_by_school.get(sid,{}).get('paid'))}
   try:
    snap=json.loads((Path((_data_home() + '/writing-profiles'))/(sid+'.json')).read_text())
   except (OSError,ValueError):
    snap={}
   if snap.get('school')!=sid or snap.get('circle')!=str(circle):snap={}
   for key in ('post','comment'):
    profile=snap.get(key)
    row[key]=(profile if detail else True) if isinstance(profile,dict) else None
   items.append(row)
  if detail:return {'item':items[0]} if items else {'error':'圈子不存在'}
  items.sort(key=lambda x:(not x['paid'],-x['created'],x['id']))
  return {'items':items}

 if action in ('overview-v2','users') or (action=='dashboard' and body.get('view')=='compact'):
  import admin_insights
  if action=='users':
   _u=admin_insights.users(con)
   for _it in _u.get('items',[]):
    _it['switch_access']=_switch_allowed(_it.get('id'))
    _it['is_own']=(_it.get('id')==OWN)
    _cs=[s.get('created') or 0 for s in (_it.get('schools') or []) if s.get('created')]
    _it['created']=min(_cs) if _cs else 0
   # 排序：我第一 → 付费用户按注册时间从新到旧 → 其余保持原顺序
   _items=_u.get('items',[])
   _own=[x for x in _items if x.get('is_own')]
   _paid=[x for x in _items if not x.get('is_own') and (x.get('paid_count') or 0)>0]
   _rest=[x for x in _items if not x.get('is_own') and not ((x.get('paid_count') or 0)>0)]
   _paid.sort(key=lambda x:x.get('created') or 0, reverse=True)
   _u['items']=_own+_paid+_rest
   return _u
  return admin_insights.overview(con)
 schema(con)
 if action=='dashboard':return dashboard(con)
 if action=='logs':
  return {'items':[{'id':r[0],'at':r[1],'detail':r[2]} for r in con.execute("SELECT id,at,detail FROM events WHERE circle='__platform__' AND category='platform' ORDER BY id DESC LIMIT 100")]}
 if action=='release-push':

  scope=str(body.get('scope',''))
  if scope not in {'beta','all'}:raise ValueError('推送范围无效')
  rel=release_info.snapshot();ver=rel.get('version') or ''
  if not ver:raise ValueError('还没读到线上版本号，先在单校页面写上版本号')
  if ver not in (rel.get('available') or []):raise ValueError('这版快照还没生成，等一分钟再试')
  sql="SELECT id FROM schools WHERE archived=0"+(" AND beta=1" if scope=='beta' else '')
  ids=[r[0] for r in con.execute(sql)]
  path=(_data_home() + '/registry/school_versions.json')
  try:
   with open(path,encoding='utf-8') as f:data=json.load(f)
   if not isinstance(data,dict):data={}
  except Exception:data={}
  for uid in ids:data[uid]=ver
  # 全量推送时记下「当前全量版本」。以后新加的学校直接用这一版，
  # 不能没记录就读最新页面 —— 那会把主校的测试版发给新学校。
  if scope=='all':data['*']=ver
  tmp=path+'.tmp'
  with open(tmp,'w',encoding='utf-8') as f:json.dump(data,f,ensure_ascii=False)
  os.chmod(tmp,0o640)
  os.replace(tmp,path)
  con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'release-push','scope':scope,'version':ver,'schools':len(ids),'role':'super_admin'},ensure_ascii=False)))
  # 推完顺手给推送到的学校发一条站内信。同一版本只发一条，重复推不会刷屏。
  note=str(body.get('note') or '').strip()
  if len(note)>2000:raise ValueError('更新说明不超过2000字')
  posted=0
  if ids:
   title='后台已更新到 %s'%ver
   text=note or ('后台已升级到 %s，本次更新不需要你做任何操作，刷新页面即可。'%ver)
   for target in (['*'] if scope=='all' else ids):
    if notices.has(con,target,'release',title):continue
    notices.send(con,target,title,text,kind='release');posted+=1
  return {'saved':True,'pushed':len(ids),'version':ver,'scope':scope,'notices':posted}
 if action=='notice-send':
  scope=str(body.get('scope') or 'all')
  title=str(body.get('title') or '').strip()
  text=str(body.get('body') or '').strip()
  if not title:raise ValueError('请填写标题')
  if len(title)>100:raise ValueError('标题不超过100字')
  if len(text)>2000:raise ValueError('正文不超过2000字')
  if scope=='all':target='*'
  else:
   row=con.execute('SELECT name FROM schools WHERE id=? AND archived=0',(scope,)).fetchone()
   if not row:raise ValueError('圈子不存在')
   target=scope
  nid=notices.send(con,target,title,text,kind='manual')
  con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'notice-send','scope':scope,'title':title,'notice':nid,'role':'super_admin'},ensure_ascii=False)))
  return {'saved':True,'id':nid,'scope':scope}
 if action=='notice-list':
  return notices.sent(con,int(body.get('limit') or 50))
 if action in ('support-mark','support-revoke'):
  uid=str(body.get('id') or '')
  if not con.execute('SELECT 1 FROM schools WHERE id=?',(uid,)).fetchone():raise ValueError('圈子不存在')
  note=str(body.get('note') or '').strip()[:200]
  suspend=bool(body.get('suspend')) if action=='support-revoke' else False
  with con:
   if action=='support-mark':
    result=billing.support_mark(con,uid,note,commit=False)
   else:
    result=billing.support_revoke(con,uid,note,suspend=suspend,commit=False)
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':action,'school':uid,'active':result['active'],'suspend':suspend,'note':note,'role':'super_admin'},ensure_ascii=False)))
  return {'saved':True,'support':result}
 if action=='billing-set':
  uid=str(body.get('id') or '')
  if not con.execute('SELECT 1 FROM schools WHERE id=?',(uid,)).fetchone():raise ValueError('圈子不存在')
  op_id=str(body.get('op_id') or '').strip()[:64]
  if op_id and con.execute("SELECT 1 FROM events WHERE circle='__platform__' AND detail LIKE ?",(f'%"op_id": "{op_id}"%',)).fetchone():
   return {'saved':True,'duplicate':True}
  with con:
   result=billing.set_circle(con,uid,bool(body.get('paid')),body.get('plan',''),commit=False)
   ev={'action':'billing-set','school':uid,'paid':result['paid'],'plan':result['plan'],'renewed_until':result.get('renewed_until'),'role':'super_admin'}
   if op_id:ev['op_id']=op_id
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps(ev,ensure_ascii=False)))
  return {'saved':True,'billing':result}
 if action=='billing-user-set':
  account=str(body.get('account') or '').strip()
  plan=str(body.get('plan') or '').strip()[:80]
  selected=[str(x) for x in (body.get('schools') or [])]
  row=con.execute('SELECT school FROM school_accounts WHERE username=? LIMIT 1',(account,)).fetchone()
  if not row:raise ValueError('账号不存在')
  owner=circle_membership.linked_owner(con,row[0])
  all_schools=[r[0] for r in con.execute('SELECT id FROM schools WHERE archived=0') if circle_membership.linked_owner(con,r[0])==owner]
  with con:
   result=billing.user_set(con,account,plan,all_schools,selected,commit=False)
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'billing-user-set','account':account,'plan':plan,'paid':result['paid'],'role':'super_admin'},ensure_ascii=False)))
  return {'saved':True,'billing':result}
 if action=='list':
  items=[];filed=[];_counts=_reset_counts(con)
  _rel=release_info.snapshot();_latest=_rel.get('version') or '';_vers=_school_versions()
  _names={r[0]:r[1] for r in con.execute('SELECT id,name FROM schools')}
  _bill=billing.map_schools(con)
  _support=billing.support_map(con)
  # 自己的圈子永远第一，其余按注册时间从新到老。纯排序，不碰数据。
  # 左连自助申请记录：有记录且没转正 = 体验学校；转正后保留来源记录。
  for r in con.execute('SELECT s.id,s.name,s.note,s.suspended,s.days,s.beta,s.archived,'
                       't.school,t.wechat,t.at,t.promoted_at,s.created FROM schools s '
                       'LEFT JOIN trial_apps t ON t.school=s.id '
                       'ORDER BY (s.id=?) DESC,s.created DESC',(OWN,)):
   _trial=bool(r[7]) and not r[10]
   if r[6]:
    filed.append({'id':r[0],'name':r[1],'note':r[2],'circle':_circle(con,r[0]),'archived_at':int(r[6]),'account':school_auth.account_of(con,circle_membership.linked_owner(con,r[0])),'version':_version_of(r[0],_latest,_vers,_legacy(con,r[0])),
                'trial':_trial,'wechat':r[8] or '','applied_at':int(r[9] or 0),'promoted_at':int(r[10] or 0)})
    continue
   _lg=_legacy(con,r[0]);_own=circle_membership.linked_owner(con,r[0])
   _b=_bill.get(r[0],{})
   _acc=access(con,r[0])
   if _b.get('paid') or _acc.get('lifecycle_state') == 'expired_credit':
    _detail=lifecycle.details(con,r[0])
    _acc.update(credit_balance=_detail['credit'],credit_enabled=_detail['credit_enabled'],self_model=_detail['self_model'])
   items.append({'id':r[0],'name':r[1],'note':r[2],'suspended':bool(r[3]),'days':r[4],'circle':_circle(con,r[0]),'beta':bool(r[5]),'is_test':r[0]==OWN,'owner_id':_own,'reset_count':_counts.get(_own,0),
                 'version':_version_of(r[0],_latest,_vers,_lg),'legacy':_lg,
                 'access':_acc,'lifecycle':_acc.get('lifecycle'),'lifecycle_label':_acc.get('lifecycle_label') or '','lifecycle_state':_acc.get('lifecycle_state') or '','credit_balance':_acc.get('credit_balance',0),'credit_enabled':_acc.get('credit_enabled',False),'self_model':_acc.get('self_model',False),'account':school_auth.account_of(con,_own),
                 'merged_into':({'id':_own,'name':_names.get(_own,'')} if _own!=r[0] else None),
                 'trial':_trial,'paid':bool(_b.get('paid')),'plan':_b.get('plan',''),'support':_support.get(r[0],{'used':False,'active':False,'status':'none','source':'','note':'','updated':0,'updated_by':''}),'experience':bool(_trial and not _b.get('paid')),'wechat':r[8] or '','applied_at':int(r[9] or 0),'promoted_at':int(r[10] or 0),
                 'provisioning':{'state':'available','entry_url':'https://school.example.invalid/'},'activation':school_cards.describe(con,r[0]),'created':int(r[11] or 0),
                 'online':_online_of(r[0]),'switch_access':_switch_allowed(r[0])})
  groups={}
  for _x in items:groups.setdefault(_x['owner_id'],[]).append(_x)
  _created={r[0]:int(r[1] or 0) for r in con.execute('SELECT id,created FROM schools')}
  _no=0
  for _oid in sorted(groups,key=lambda oid:(_created.get(oid,0),oid)):
   _g=groups[_oid]
   if len(_g)<2:continue
   _no+=1
   for _x in _g:
    _x['user_no']=_no;_x['user_main']=(_x['id']==_oid)
    _x['siblings']=[{'id':y['id'],'name':y['name'],'paid':y.get('paid',False),'user_no':_no,'user_main':(y['id']==_oid)} for y in _g if y['id']!=_x['id']]
  # 排序：我第一 → 付费按注册时间从新到旧 → 其余保持原顺序
  _own=[x for x in items if x.get('id')==OWN]
  _paid=[x for x in items if x.get('id')!=OWN and x.get('paid')]
  _rest=[x for x in items if x.get('id')!=OWN and not x.get('paid')]
  _paid.sort(key=lambda x:x.get('created') or 0, reverse=True)
  items=_own+_paid+_rest
  return {'items':items,'archived':filed,'release':_rel,'last_push':_last_push(con,_latest)}
 if action=='avatar-list':
  import avatar_gen
  avatar_gen.schema(con)
  cat=str(body.get('category') or '').strip()
  if cat and cat!='全部':
   rows=con.execute('SELECT id,code,category,bytes,created,file FROM avatar_pool WHERE category=? ORDER BY code ASC',(cat,)).fetchall()
  else:
   rows=con.execute('SELECT id,code,category,bytes,created,file FROM avatar_pool ORDER BY code ASC').fetchall()
  items=[{'id':r[0],'code':r[1] or '','category':r[2],'bytes':r[3],'created':r[4],'file':r[5]} for r in rows]
  cats=[{'name':r[0],'n':r[1]} for r in con.execute('SELECT category,count(*) FROM avatar_pool GROUP BY category ORDER BY category')]
  return {'items':items,'categories':cats,'all':[{'name':k} for k in avatar_gen.CATS],'total':con.execute('SELECT count(*) FROM avatar_pool').fetchone()[0],'job':dict(AV_JOB)}
 if action=='avatar-gen':
  import threading,avatar_gen
  cat=str(body.get('category') or '').strip()
  try:n=int(body.get('count') or 5)
  except (TypeError,ValueError):raise ValueError('张数无效')
  if cat not in avatar_gen.CATS:raise ValueError('分类不存在')
  if not 1<=n<=20:raise ValueError('一次 1 到 20 张')
  if AV_JOB.get('state')=='running':raise ValueError('上一批还在生成，等它跑完再点')
  AV_JOB.update({'state':'running','category':cat,'total':n,'done':0,'fail':0,'error':'','started':int(time.time())})
  def _go():
   try:
    done,fail=avatar_gen.run(cat,n)
    AV_JOB.update({'state':'done','done':len(done),'fail':len(fail)})
   except Exception as e:
    AV_JOB.update({'state':'error','error':str(e)[:150]})
  threading.Thread(target=_go,daemon=True,name='avatar-gen').start()
  con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'头像生成','category':cat,'count':n,'role':'super_admin'},ensure_ascii=False)))
  return {'started':True,'total':n}
 if action=='avatar-del':
  pid=str(body.get('id') or '')
  if not pid or not all(c in '0123456789abcdef' for c in pid):raise ValueError('编号无效')
  row=con.execute('SELECT file FROM avatar_pool WHERE id=?',(pid,)).fetchone()
  if not row:raise ValueError('这张已经不在了')
  con.execute('DELETE FROM avatar_pool WHERE id=?',(pid,))
  try:os.remove(_safe_av((_data_home() + '/school/assets/avatars/pool'),row[0]))
  except OSError:pass
  try:os.remove(_safe_av((_data_home() + '/school/assets/avatars/thumb'),row[0]))
  except OSError:pass
  return {'deleted':True}
 if action=='avatar-uploads':
  import sqlite3 as _sq
  con.execute('CREATE TABLE IF NOT EXISTS avatar_reviews(id TEXT PRIMARY KEY,school TEXT,state TEXT,code TEXT DEFAULT "",reviewed INTEGER)')
  done={r[0] for r in con.execute('SELECT id FROM avatar_reviews')}
  items=[]
  for school,name in con.execute('SELECT id,name FROM schools WHERE archived=0').fetchall():
   p=_uploads_db(school)
   if not os.path.exists(p):continue
   try:
    c=_sq.connect('file:%s?mode=ro'%p,uri=True,timeout=15)
    rows=c.execute("SELECT id,file,bytes,created FROM avatar_uploads ORDER BY created DESC").fetchall()
    c.close()
   except Exception:
    continue
   for uid,f,b,at in rows:
    if str(uid) in done:continue
    items.append({'id':uid,'school':school,'school_name':name,'file':f,'bytes':b,'created':at,'url':'/avatar-incoming/'+str(f)})
  return {'items':items,'total':len(items)}
 if action=='avatar-approve':
  import shutil, time as _t
  from PIL import Image as _Img
  uid=str(body.get('id') or '');school=str(body.get('school') or '')
  if not uid or not school:raise ValueError('缺少参数')
  p=_uploads_db(school)
  if not os.path.exists(p):raise ValueError('圈子库不存在')
  import sqlite3 as _sq
  c=_sq.connect('file:%s?mode=ro'%p,uri=True,timeout=15)
  try:
   row=c.execute("SELECT file FROM avatar_uploads WHERE id=?",(uid,)).fetchone()
  finally:
   c.close()
  if not row:raise ValueError('这条上传记录不存在')
  fname=row[0]
  src=_safe_av((_data_home() + '/school/assets/avatars/incoming'),fname)
  if not os.path.exists(src):raise ValueError('原图不在了')
  # 同一张图可能被不同学校重复上传；内容一样就不再占一个编号。
  import hashlib as _hl
  def _md5(path):
   h=_hl.md5()
   with open(path,'rb') as fh:
    for chunk in iter(lambda:fh.read(65536),b''):h.update(chunk)
   return h.hexdigest()
  mine=_md5(src)
  pool_dir=(_data_home() + '/school/assets/avatars/pool/')
  for f in os.listdir(pool_dir):
   if not f.lower().endswith('.jpg'):continue
   fp=pool_dir+f
   try:
    if os.path.getsize(fp)==os.path.getsize(src) and _md5(fp)==mine:
     con.execute('INSERT OR REPLACE INTO avatar_reviews VALUES(?,?,?,?,?)',(uid,school,'duplicate',f.rsplit('.',1)[0],int(_t.time())))
     return {'saved':True,'dup':True,'code':f.rsplit('.',1)[0]}
   except OSError:
    continue
  last=con.execute('SELECT max(code) FROM avatar_pool').fetchone()[0] or '0000'
  nxt='%04d'%(int(last)+1)
  pool=(_data_home() + '/school/assets/avatars/pool/')
  shutil.copy2(src,pool+nxt+'.jpg')
  os.chmod(pool+nxt+'.jpg',0o644)
  thumb=(_data_home() + '/school/assets/avatars/thumb/')
  os.makedirs(thumb,exist_ok=True)
  im=_Img.open(pool+nxt+'.jpg').convert('RGB').resize((96,96),_Img.LANCZOS)
  im.save(thumb+nxt+'.jpg','JPEG',quality=72,optimize=True)
  os.chmod(thumb+nxt+'.jpg',0o644)
  size=os.path.getsize(pool+nxt+'.jpg')
  con.execute('CREATE TABLE IF NOT EXISTS avatar_reviews(id TEXT PRIMARY KEY,school TEXT,state TEXT,code TEXT DEFAULT "",reviewed INTEGER)')
  con.execute('INSERT OR REPLACE INTO avatar_pool(id,code,category,prompt,model,file,width,height,bytes,state,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(nxt,nxt,'','','',nxt+'.jpg',200,200,size,'ok',int(_t.time())))
  con.execute('INSERT OR REPLACE INTO avatar_reviews VALUES(?,?,?,?,?)',(uid,school,'approved',nxt,int(_t.time())))
  return {'saved':True,'code':nxt}
 if action=='avatar-approve-all':
  # 一次把待审全过掉。池子指纹只扫一遍，逐条比对，重复的记 duplicate 不占编号。
  import shutil, time as _t, hashlib as _hl
  from PIL import Image as _Img
  con.execute('CREATE TABLE IF NOT EXISTS avatar_reviews(id TEXT PRIMARY KEY,school TEXT,state TEXT,code TEXT DEFAULT "",reviewed INTEGER)')
  done={r[0] for r in con.execute('SELECT id FROM avatar_reviews')}
  pool=(_data_home() + '/school/assets/avatars/pool/')
  thumb=(_data_home() + '/school/assets/avatars/thumb/')
  os.makedirs(thumb,exist_ok=True)
  def _md5(path):
   h=_hl.md5()
   with open(path,'rb') as fh:
    for chunk in iter(lambda:fh.read(65536),b''):h.update(chunk)
   return h.hexdigest()
  idx={}
  for f in os.listdir(pool):
   if not f.lower().endswith('.jpg'):continue
   try:idx[_md5(pool+f)]=f.rsplit('.',1)[0]
   except OSError:pass
  last=con.execute('SELECT max(code) FROM avatar_pool').fetchone()[0] or '0000'
  try:seq=int(last)
  except ValueError:seq=0
  ok=dup=fail=0
  errors=[]
  import sqlite3 as _sq
  for school,name in con.execute('SELECT id,name FROM schools WHERE archived=0').fetchall():
   p=_uploads_db(school)
   if not os.path.exists(p):continue
   try:
    c=_sq.connect('file:%s?mode=ro'%p,uri=True,timeout=15)
    try:rows=c.execute('SELECT id,file FROM avatar_uploads ORDER BY created').fetchall()
    finally:c.close()
   except Exception:
    continue
   for uid,fname in rows:
    uid=str(uid)
    if uid in done:continue
    src=(_data_home() + '/school/assets/avatars/incoming/')+str(fname)
    if not os.path.exists(src):
     fail+=1;errors.append('原图缺失 %s'%fname);continue
    try:
     mine=_md5(src)
    except OSError:
     fail+=1;errors.append('读不了 %s'%fname);continue
    if mine in idx:
     con.execute('INSERT OR REPLACE INTO avatar_reviews VALUES(?,?,?,?,?)',(uid,school,'duplicate',idx[mine],int(_t.time())))
     dup+=1;continue
    try:
     seq+=1
     nn='%04d'%seq
     shutil.copy2(src,pool+nn+'.jpg')
     os.chmod(pool+nn+'.jpg',0o644)
     im=_Img.open(pool+nn+'.jpg').convert('RGB').resize((96,96),_Img.LANCZOS)
     im.save(thumb+nn+'.jpg','JPEG',quality=72,optimize=True)
     os.chmod(thumb+nn+'.jpg',0o644)
     size=os.path.getsize(pool+nn+'.jpg')
     con.execute('INSERT OR REPLACE INTO avatar_pool(id,code,category,prompt,model,file,width,height,bytes,state,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(nn,nn,'','','',nn+'.jpg',200,200,size,'ok',int(_t.time())))
     con.execute('INSERT OR REPLACE INTO avatar_reviews VALUES(?,?,?,?,?)',(uid,school,'approved',nn,int(_t.time())))
     idx[mine]=nn
     ok+=1
    except Exception as e:
     seq-=1
     fail+=1;errors.append('%s: %s'%(fname,str(e)[:60]))
  return {'approved':ok,'dup':dup,'failed':fail,'errors':errors[:10]}
 if action=='avatar-reject':
  import time as _t
  uid=str(body.get('id') or '');school=str(body.get('school') or '')
  if not uid or not school:raise ValueError('缺少参数')
  con.execute('CREATE TABLE IF NOT EXISTS avatar_reviews(id TEXT PRIMARY KEY,school TEXT,state TEXT,code TEXT DEFAULT "",reviewed INTEGER)')
  con.execute('INSERT OR REPLACE INTO avatar_reviews VALUES(?,?,?,?,?)',(uid,school,'rejected','',int(_t.time())))
  return {'saved':True}
 if action=='models':
  _models_schema(con)
  items=[]
  for r in con.execute('SELECT id,name,provider,base_url,uses_text,uses_image,created FROM platform_models ORDER BY created DESC'):
   row=dict(zip(['id','name','provider','base_url','uses_text','uses_image','created'],r))
   row['schools']=[{'id':x[0],'text':int(x[1] or 0),'image':int(x[2] or 0)} for x in con.execute('SELECT school,uses_text,uses_image FROM model_assignments WHERE model_id=?',(row['id'],))]
   items.append(row)
  schools=[]
  for sid,name in con.execute("SELECT s.id,s.name FROM schools s WHERE s.archived=0 AND NOT (s.name='待绑定圈子' AND NOT EXISTS (SELECT 1 FROM tenants t WHERE t.school=s.id AND t.circle IS NOT NULL AND t.circle<>'')) ORDER BY s.created DESC"):
   text=_own_model(sid,'text');image=_own_model(sid,'image')
   schools.append({'id':sid,'name':name,'own':bool(text or image),'own_text':text,'own_image':image})
  schools.sort(key=lambda x:(x['own'],x['name']))
  return {'items':items,'schools':schools}
 if action=='model-add':
  _models_schema(con)
  name=str(body.get('name') or '').strip();provider=str(body.get('provider') or 'zhipu').strip()
  base=str(body.get('base_url') or '').strip();key=str(body.get('key') or '').strip()
  if not 1<=len(name)<=40:raise ValueError('模型名称请填 1 至 40 个字')
  if provider not in ('deepseek','zhipu','custom'):raise ValueError('模型服务商无效')
  if provider=='custom':
   _up=urllib.parse.urlsplit(base)
   if _up.scheme.lower() not in ('http','https') or not _up.hostname or _up.username or _up.password:raise ValueError('自定义地址格式无效')
  if not key:raise ValueError('请填写 API Key')
  mid=secrets.token_hex(12)
  with con:
   con.execute('INSERT INTO platform_models(id,name,provider,base_url,key_enc,uses_text,uses_image,created) VALUES(?,?,?,?,?,?,?,?)',
               (mid,name,provider,base,_enc(key),1,0,int(time.time())))
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
               ('__platform__','platform',int(time.time()),json.dumps({'action':'model-add','id':mid,'name':name,'provider':provider,'role':'super_admin'},ensure_ascii=False)))
  return {'saved':True,'id':mid}
 if action=='model-del':
  _models_schema(con)
  mid=str(body.get('id') or '')
  with con:
   affected=con.execute('SELECT COUNT(*) FROM model_assignments WHERE model_id=?',(mid,)).fetchone()[0]
   con.execute('DELETE FROM platform_models WHERE id=?',(mid,))
   con.execute('DELETE FROM model_assignments WHERE model_id=?',(mid,))
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
               ('__platform__','platform',int(time.time()),json.dumps({'action':'model-del','id':mid,'affected_schools':affected,'role':'super_admin'},ensure_ascii=False)))
  return {'saved':True}
 if action=='model-assign':
  _models_schema(con)
  mid=str(body.get('id') or '')
  if not con.execute('SELECT 1 FROM platform_models WHERE id=?',(mid,)).fetchone():raise ValueError('模型不存在')
  assignments=body.get('assignments') or []
  if not isinstance(assignments,list) or len(assignments)>500:raise ValueError('分配列表无效')
  valid={r[0] for r in con.execute('SELECT id FROM schools WHERE archived=0')}
  checked=[];seen=set()
  for item in assignments:
   if not isinstance(item,dict):raise ValueError('分配格式无效')
   school=str(item.get('school') or '')
   if school not in valid or school in seen:raise ValueError('圈子不存在、已归档或重复')
   seen.add(school)
   text=bool(item.get('text'));image=bool(item.get('image'))
   if not text and not image:raise ValueError('至少选择一种模型用途')
   for purpose,selected in [('text',text),('image',image)]:
    if selected:
     own=_own_model(school,purpose)
     if own<0:raise ValueError('暂时无法确认圈子配置，请稍后重试')
     if own:raise ValueError('该校已有自配'+('文字' if purpose=='text' else '图像')+'模型，请先在单校后台清除后再分配')
   conflict=con.execute('SELECT 1 FROM model_assignments WHERE school=? AND model_id<>? AND ((uses_text=1 AND ?=1) OR (uses_image=1 AND ?=1))',(school,mid,int(text),int(image))).fetchone()
   if conflict:raise ValueError('圈子已分配其他同用途模型，请先取消原分配')
   checked.append((school,mid,int(text),int(image)))
  con.execute('DELETE FROM model_assignments WHERE model_id=?',(mid,))
  con.executemany('INSERT INTO model_assignments(school,model_id,uses_text,uses_image) VALUES(?,?,?,?)',checked)
  con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'模型分配','model_id':mid,'schools':len(checked)},ensure_ascii=False)))
  return {'saved':True}
 if action=='opening-info':
  raise ValueError('圈子空间尚未部署，暂不能发送开通信息')
 if action=='user_switch':
  username=str(body.get('username') or '').strip()
  if not username:raise ValueError('缺少用户名')
  enabled=bool(body.get('enabled'))
  os.makedirs(SWITCH_DIR,exist_ok=True)
  _write_switch(os.path.join(SWITCH_DIR,username+'.json'),enabled)
  con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'用户切换权限','username':username,'enabled':enabled,'role':'super_admin'},ensure_ascii=False)))
  con.commit()
  return {'saved':True,'username':username,'enabled':enabled}
 if action=='switch_access':
  uid=str(body.get('id') or '')
  row=con.execute('SELECT name FROM schools WHERE id=? AND archived=0',(uid,)).fetchone()
  if not row:raise ValueError('圈子不存在或已归档')
  enabled=bool(body.get('enabled'))
  _set_switch(uid,enabled)
  con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'切换权限','school':uid,'enabled':enabled,'role':'super_admin'},ensure_ascii=False)))
  return {'saved':True,'enabled':enabled}
 if action=='create':
  name=str(body.get('name','')).strip();note=str(body.get('note','')).strip();days=_days(body.get('days',14))
  if not name or len(name)>100 or len(note)>500:raise ValueError('请填写圈子显示名称，名称不超过100字，备注不超过500字')
  uid=secrets.token_hex(16)
  con.execute('INSERT INTO schools(id,name,note,own,suspended,created,days) VALUES(?,?,?,0,0,?,?)',(uid,name,note,int(time.time()),days))
  material_code=material_codes.ensure(con,uid,None,name)
  result={'created':True,'days':days,'material_code':material_code}
 else:
  uid=str(body.get('id',''));row=con.execute('SELECT name FROM schools WHERE id=?',(uid,)).fetchone()
  if not row:raise ValueError('圈子不存在')
  if action=='update':
   name=str(body.get('name','')).strip();note=str(body.get('note','')).strip()
   if not name or len(name)>100 or len(note)>500:raise ValueError('名称或备注长度无效')
   con.execute('UPDATE schools SET name=?,note=? WHERE id=?',(name,note,uid));result={'saved':True}
   # 体验校改名必须两处一起改：schools.name 是显示用，trial_apps.circle_name 是对外口径。
   # 只改一处的话，下次比对用的还是旧名，红条不会消失。
   _app=con.execute('SELECT circle_name FROM trial_apps WHERE school=? ORDER BY id DESC LIMIT 1',(uid,)).fetchone()
   if _app is not None:
    con.execute('UPDATE trial_apps SET circle_name=? WHERE school=?',(name,uid))
    if (_app[0] or '')!=name:
     con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'rename_trial','school':uid,'from':_app[0] or '','to':name,'role':'super_admin'},ensure_ascii=False)))
     result={'saved':True,'trial_renamed':True,'from':_app[0] or '','to':name}
  elif action=='promote':
   # 只改转正状态，绝不增加体验时长、不改有效期/天数。
   _app=con.execute('SELECT promoted_at FROM trial_apps WHERE school=? ORDER BY id DESC LIMIT 1',(uid,)).fetchone()
   if not _app:raise ValueError('这不是体验圈子，不能转正')
   if _app[0]:raise ValueError('这个圈子已经转正过了，不用再转')
   con.execute('UPDATE trial_apps SET promoted_at=? WHERE school=?',(int(time.time()),uid))
   result={'saved':True,'promoted':True}
  elif action in {'pause','resume'}:con.execute('UPDATE schools SET suspended=? WHERE id=?',(1 if action=='pause' else 0,uid));result={'saved':True}
  elif action=='extend':
   op_id=str(body.get('op_id') or '').strip()[:64]
   if op_id and con.execute("SELECT 1 FROM events WHERE circle='__platform__' AND detail LIKE ?",(f'%"op_id": "{op_id}"%',)).fetchone():
    return {'saved':True,'duplicate':True}
   days=_days(body.get('days',14))
   used=con.execute('SELECT used FROM school_cards WHERE school=?',(uid,)).fetchone()
   if used and used[0]:result=service_access.grant(con,uid,days,renew=True)
   else:
    con.execute('UPDATE schools SET days=? WHERE id=?',(days,uid));result={'saved':True,'pending':True,'days':days}
  elif action=='reset-password':
   if not con.in_transaction:con.execute('BEGIN IMMEDIATE')
   owner=circle_membership.linked_owner(con,uid)
   acct=school_auth.account_of(con,owner)
   count=_reset_counts(con).get(owner,0)
   if not acct or not count or not con.execute('SELECT 1 FROM schools WHERE id=?',(owner,)).fetchone():
    return {'error':'未找到对应的登录账号，请刷新圈子列表'}
   if (body.get('expected_owner'),body.get('expected_username'),body.get('expected_count'))!=(owner,acct['username'],count):
    return {'error':'账号或关联圈子信息已变化，请刷新页面后重新确认'}
   temporary=school_auth.reset_password(con,owner)
   dropped=school_auth.drop_sessions(con,owner)
   detail={'action':action,'school':uid,'name':row[0],'owner_id':owner,'circle_count':count,'dropped':dropped,'role':'super_admin'}
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps(detail,ensure_ascii=False)))
   return {'id':uid,'saved':True,'dropped':dropped,'account':school_auth.account_of(con,owner),'temporary_password':temporary}
  elif action=='regenerate-card':
   school_cards.regenerate(con,uid);result={'saved':True}
  elif action=='beta':
   beta=1 if body.get('beta') else 0
   con.execute('UPDATE schools SET beta=? WHERE id=?',(beta,uid));result={'saved':True,'beta':beta}
  elif action=='archive':
   if _archived(con,uid):raise ValueError('这个圈子已经在归档里了')
   con.execute('UPDATE schools SET archived=?,suspended=1 WHERE id=?',(int(time.time()),uid))
   result={'saved':True,'dropped':school_auth.drop_sessions(con,uid)}
  elif action=='unarchive':
   con.execute('UPDATE schools SET archived=0,suspended=0 WHERE id=?',(uid,));result={'saved':True}
  elif action=='unbind':
   # 解绑：把这所学校从当前圈子摘下来。学校和账号都保留，
   # 圈主下次扫码可以绑到别的圈子去。有效期、素材、帖子都不动。
   _old=_circle(con,uid)
   if not _old:raise ValueError('这所学校还没有绑定圈子')
   con.execute('DELETE FROM tenants WHERE school=?',(uid,))
   con.execute('DELETE FROM school_memberships WHERE school=?',(uid,))
   con.execute('UPDATE schools SET name=? WHERE id=?',('待绑定圈子',uid))
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
               ('__platform__','platform',int(time.time()),
                json.dumps({'action':'unbind','school':uid,'circle':_old,'role':'super_admin'},ensure_ascii=False)))
   result={'saved':True,'unbound':_old}
  elif action=='delete':
   if not _archived(con,uid):raise ValueError('只有归档里的圈子才能删除')
   circle_membership.unlink_for_delete(con,uid)
   keep=row[0];circle=_circle(con,uid)
   for sql in ('DELETE FROM schools WHERE id=?','DELETE FROM tenants WHERE school=?','DELETE FROM school_cards WHERE school=?',
               'DELETE FROM school_accounts WHERE school=?','DELETE FROM school_sessions WHERE school=?',
               'DELETE FROM service_access WHERE circle=?','DELETE FROM trial_apps WHERE school=?',
               'DELETE FROM events WHERE circle=?'):
    con.execute(sql,(uid,))
   for sql in ('DELETE FROM community_ids WHERE circle=?','DELETE FROM events WHERE circle=?'):con.execute(sql,(uid,))
   if circle and circle!=uid:
    for sql in ('DELETE FROM community_ids WHERE circle=?','DELETE FROM events WHERE circle=?'):con.execute(sql,(circle,))
   con.execute("DELETE FROM events WHERE circle='__platform__' AND detail LIKE ?",('%'+uid+'%',))
   con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':'delete','school':uid,'name':keep,'role':'super_admin'},ensure_ascii=False)))
   return {'id':uid,'deleted':True,'name':keep}
  else:raise ValueError('管理操作无效')
 con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':action,'school':uid,'name':body.get('name',row[0] if action!='create' else name),'days':body.get('days'),'role':'super_admin',**({'op_id':str(body.get('op_id'))[:64]} if body.get('op_id') else {})},ensure_ascii=False)))
 return {'id':uid,**result,'activation':school_cards.ensure(con,uid)}
