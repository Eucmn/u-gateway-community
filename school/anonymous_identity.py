"""Tree-hole identity refresh with night-cycle ledger. Never publishes posts."""
import filler_pause as fp
import datetime,json,threading,time
from zoneinfo import ZoneInfo
import anonymous_rotation
import errlog
TZ=ZoneInfo('Asia/Shanghai')

# 管理员刷匿名昵称走 App 通道。少了 /330000 这一段网关不注入 s-pid，会回 200003。
ADMIN_REFRESH='/330000/v8/userapi/anonymous/name/replace'
USERS_TTL=900
_USERS_CACHE={}
_USERS_LOCK=threading.Lock()

def window(now=None):
 """换昵称窗口：北京时间每周日 19:00 至午夜 24:00。返回 (窗口标识=当周周日日期, 是否在窗口内)。"""
 dt=datetime.datetime.fromtimestamp(time.time() if now is None else now,TZ)
 back=(dt.weekday()-6)%7
 day=dt.date()-datetime.timedelta(days=back)
 start=datetime.datetime.combine(day,datetime.time(19,0),TZ)
 if dt<start:
  day-=datetime.timedelta(days=7)
  start=datetime.datetime.combine(day,datetime.time(19,0),TZ)
 inside=dt.weekday()==6 and start<=dt and dt.date()==day
 return day.isoformat(),inside

def invalidate_users(circle):
 """账号列表写操作后主动失效，下一次读取重新回源。"""
 with _USERS_LOCK:
  _USERS_CACHE.pop(str(circle),None)

def _cached_users(circle):
 with _USERS_LOCK:
  item=_USERS_CACHE.get(str(circle))
 return item

def _store_users(circle,rows,now):
 with _USERS_LOCK:
  _USERS_CACHE[str(circle)]=(int(now),[dict(x) for x in rows])

def _validated(rows,minimum,fallback_actor):
 rows=[dict(x) for x in rows]
 _ids={str(x.get('userId')) for x in rows}
 if not _ids:
  if fallback_actor:return [{'userId':str(fallback_actor),'userName':'管理员账号'}]
  if minimum>0:raise ValueError('这个圈没有填充账号，发不出帖子')
  return []
 if len(_ids)!=len(rows):raise ValueError('填充账号有重复 ID（%d 个身份读到 %d 条），已停止发布'%(len(_ids),len(rows)))
 if len(_ids)<minimum:raise ValueError('填充账号不足：只有 %d 个，至少要 %d 个'%(len(_ids),minimum))
 return rows

_USERS_FETCH = threading.Lock()

def users(session,circle,*,minimum=3,fallback_actor='',require_fresh=False):
 if fp.PAUSED:
  if minimum:raise ValueError(fp.MESSAGE)
  if fallback_actor and fp.admin(session,fallback_actor):return _validated([],0,fallback_actor)
  return []
 if not _USERS_FETCH.acquire(timeout=0.2 if require_fresh else 22):
  raise TimeoutError('账号列表正在同步')
 try:
  return _fetch_users(session,circle,minimum=minimum,fallback_actor=fallback_actor,require_fresh=require_fresh)
 finally:
  _USERS_FETCH.release()

def _fetch_users(session,circle,*,minimum=3,fallback_actor='',require_fresh=False):
 """读取当前圈子的填充账号。

 minimum 只在调用方确实需要填充号时才要求数量；管理员匿名发帖可以传 0。
 0 个填充号且给了 fallback_actor 时返回一个管理员占位身份，实际发布仍由管理员完成。
 成功结果缓存 15 分钟；短暂异常时优先返回最近一次有效缓存。
 """
 key=str(circle);now=time.time();hit=_cached_users(key)
 if hit and now-hit[0]<=USERS_TTL:
  return _validated(hit[1],minimum,fallback_actor)
 _fb=globals().setdefault('_BUMP_403_UNTIL',{})
 if not require_fresh and now<_fb.get(key,0):
  if hit:return _validated(hit[1],minimum,fallback_actor)
  if minimum==0 and fallback_actor:return _validated([],0,fallback_actor)
  raise ValueError('填充账号列表接口暂不可用（403），已暂停依赖填充号的写操作')
 try:
  r=session.core('/circle/bump/user/list/v20',{'circle_id':circle,'query_type':2})
 except Exception as _e:
  if '403' in str(_e) or getattr(_e,'code',None)==403:
   _fb[key]=now+300
  if hit and not require_fresh:return _validated(hit[1],minimum,fallback_actor)
  if minimum==0 and fallback_actor:return _validated([],0,fallback_actor)
  raise
 if r.get('status')!=100000:
  _code=r.get('status')
  if _code==40110:raise ValueError('登录已失效，读不到填充账号（需重新扫码）')
  raise ValueError('读填充账号失败：接口返回 %s %s'%(_code,str(r.get('desc') or '')[:30]))
 rows=(r.get('data') or {}).get('list',[])
 result=_validated(rows,minimum,fallback_actor)
 if rows:
  _store_users(key,rows,now)
 return result

def schema(con):
 con.execute('CREATE TABLE IF NOT EXISTS anonymous_refresh(circle TEXT,cycle TEXT,actor TEXT,state TEXT,name TEXT,detail TEXT,updated INTEGER,PRIMARY KEY(circle,cycle,actor))')

def refresh_one(session,con,circle,actor,now=None):
 actor=str(actor)
 night,inside=window(now)
 if not inside:return {'state':'closed','window':night}
 if actor==str(session.uid):return {'actor':actor,'state':'protected'}
 schema(con)
 old=con.execute('SELECT state,name FROM anonymous_refresh WHERE circle=? AND cycle=? AND actor=?',(circle,night,actor)).fetchone()
 if old:return {'actor':actor,'state':old[0],'name':old[1],'repeated':True}
 rows=users(session,circle,minimum=1);before=next((x for x in rows if str(x['userId'])==actor),None)
 if not before:raise ValueError('身份不属于本圈当前20个填充账号')
 params={'circle_id':circle,'bump_user_id':str(actor),'name_type':2}
 r=session.core('/userapi/bump/user/anonymous/name/replaceable/v20',params)
 status=r.get('status') if isinstance(r,dict) else None
 data=r.get('data') if isinstance(r,dict) else None
 if status!=100000 or not isinstance(data,dict) or data.get('canReplace') is not True:
  state='not_replaceable' if status==100000 else 'preflight_deferred'
  detail=json.dumps({'status':status if isinstance(status,int) else None},ensure_ascii=False)
  con.execute('INSERT OR IGNORE INTO anonymous_refresh VALUES(?,?,?,?,?,?,?)',
              (circle,night,actor,state,'',detail,int(time.time())))
  con.commit()
  return {'actor':actor,'state':state,'status':status}
 # Commit intent before a write. Unknown outcomes are never retried automatically.
 claim=con.execute('INSERT OR IGNORE INTO anonymous_refresh VALUES(?,?,?,?,?,?,?)',
                   (circle,night,actor,'unknown','','请求已预留',int(time.time())))
 con.commit()
 if not claim.rowcount:return {'actor':actor,'state':'reserved','repeated':True}
 if window()!=(night,True):
  con.execute("UPDATE anonymous_refresh SET state='window_closed',detail=? WHERE circle=? AND cycle=? AND actor=?",
              ('刷新窗口已结束，未提交改名',circle,night,actor))
  con.commit()
  return {'actor':actor,'state':'window_closed'}
 try:
  r=session.core('/userapi/bump/user/anonymous/name/replace/v20',params,post=True)
  name=str((r.get('data') or {}).get('anonymousUserName') or '')
  after=users(session,circle,minimum=1);updated=next(x for x in after if str(x['userId'])==str(actor))
  matched=name and updated.get('anonymousUserNameV2')==name
  changed=updated.get('anonymousUserNameV2')!=before.get('anonymousUserNameV2')
  state='verified' if r.get('status')==100000 and matched and changed else 'unverified'
  detail={'status':r.get('status'),'response_fields':list((r.get('data') or {}).keys()),'readback_match':bool(matched),'changed':changed}
 except Exception as err:
  state='unknown';name='';detail={'error':type(err).__name__}
 con.execute('UPDATE anonymous_refresh SET state=?,name=?,detail=?,updated=? WHERE circle=? AND cycle=? AND actor=?',(state,name,json.dumps(detail,ensure_ascii=False),int(time.time()),circle,night,str(actor)));con.commit()
 # 改名成功即进入 7 天冷却，与当天有没有发出去无关
 if state=='verified':anonymous_rotation.mark(con,circle,actor,int(time.time()),name)
 return {'actor':str(actor),'state':state,'name':name,**detail}

def refresh_admin_detail(session,con,circle,now=None):
 """管理员刷一次匿名昵称，返回是否成功及上游原因。只发一次，不自动重试。"""
 try:
  r=session.core(ADMIN_REFRESH,{'circle_id':str(circle),'name_type':2},post=True)
 except Exception as err:
  errlog.note('管理员刷匿名昵称异常')
  return {'ok':False,'status':None,'reason':'请求失败：'+type(err).__name__}
 if not isinstance(r,dict):
  return {'ok':False,'status':None,'reason':'平台回包格式无效'}
 status=r.get('status')
 if status!=100000:
  desc=str(r.get('desc') or '').strip()
  return {'ok':False,'status':status,'reason':'平台返回 %s%s'%(status,('：'+desc[:80]) if desc else '')}
 name=str((r.get('data') or {}).get('anonymousUserName') or '')
 if not name:
  return {'ok':False,'status':status,'reason':'平台未返回匿名昵称'}
 try:anonymous_rotation.mark(con,circle,str(session.uid),int(now or time.time()),name)
 except Exception:pass
 return {'ok':True,'status':status,'name':name,'reason':''}

def refresh_admin(session,con,circle,now=None):
 """管理员刷一次匿名昵称，返回新昵称；刷不出来返回空串。

 白名单账号不受「7 天改一次」的限制，可以连着刷。
 刷不出来调用方必须停下来，绝不能用旧昵称发出去——那会暴露管理员实名。
 """
 result=refresh_admin_detail(session,con,circle,now=now)
 return str(result.get('name') or '') if result.get('ok') else ''


def current_name(con,circle,actor):
 """该身份现在的匿名昵称。发帖不再要求当晚改过名，没有昵称就返回空串。"""
 schema(con)
 # 这里查的是另一张表，建表语句在 anonymous_rotation 里，得单独调一次。

 anonymous_rotation.schema(con)
 row=con.execute('SELECT name FROM anonymous_rotation WHERE circle=? AND actor=?',(circle,str(actor))).fetchone()
 return (row[0] or '') if row else ''


def next_window(now=None):
 """下一次换昵称的时间戳，给界面显示用。"""
 dt=datetime.datetime.fromtimestamp(time.time() if now is None else now,TZ)
 back=(dt.weekday()-6)%7
 day=dt.date()-datetime.timedelta(days=back)
 start=datetime.datetime.combine(day,datetime.time(19,0),TZ)
 if dt>=start:
  start+=datetime.timedelta(days=7)
 return int(start.timestamp())

def status(session,con,circle,now=None):
 schema(con)
 # 匿名发帖时段可在后台改，读状态前先同步一次，免得重启后还按默认 19–07 算
 import activity
 try:activity.cfg(con,circle,'posting')
 except Exception:errlog.note('匿名发帖时段同步失败，可能还在按旧时段算')

 now=int(time.time() if now is None else now)
 key,inside=window(now)
 import post_schedule
 begin,end,day=post_schedule.window('anonymous',now)
 count=0
 try:
  row=con.execute('SELECT value FROM anonymous_plans WHERE circle=? AND day=?',(circle,day)).fetchone()
  if row:count=len([x for x in (json.loads(row[0]).get('pool') or []) if str(x)!=str(session.uid)])
 except Exception:errlog.note('匿名身份数量读取失败')
 return {'count':count,'postable':count,'due':1 if count else 0,'open':begin<=now<end,
         'cycle':key,'window_open':inside,'next_rename':next_window(now)}

def maintain(session,con,circle,now=None):
 if fp.PAUSED:return {'state':'paused'}
 # 昵称统一在每周日 19:00 那个窗口里换，其余时间一个请求都不发。
 key,inside=window(now)
 if not inside:return {'state':'closed','window':key}
 schema(con)
 con.commit()
 now=int(time.time() if now is None else now)

 # 每 5 分钟记一条错误。命中一次就落库跳过 1 小时，既不刷平台也不再报错。
 cached=con.execute("SELECT value FROM settings WHERE circle=? AND scope='anonymous_id_state'",(circle,)).fetchone()
 if cached:
  try:
   if int(json.loads(cached[0]).get('skip_until',0))>now:return {'state':'skipped_unconfigured'}
  except Exception:pass
 try:
  rows=users(session,circle,minimum=1)
 except ValueError as error:
  if any(message in str(error) for message in ('不足','重复','没有填充账号')):
   con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",(circle,'anonymous_id_state',json.dumps({'skip_until':now+3600,'reason':str(error)[:120]},ensure_ascii=False)))
   con.commit()
   return {'state':'unconfigured','reason':str(error)[:120]}
  raise
 ids=[str(x['userId']) for x in rows if str(x['userId'])!=str(session.uid)]
 due=anonymous_rotation.available(con,circle,ids,now)
 if not due:return {'state':'done','due':0}
 attempted={r[0] for r in con.execute('SELECT actor FROM anonymous_refresh WHERE circle=? AND cycle=?',(circle,key))}
 target=next((x for x in due if x not in attempted),None)
 if target is None:return {'state':'complete','due':len(due)}
 result=refresh_one(session,con,circle,target,now)
 con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
             (circle,'posting',int(time.time()),json.dumps({'action':'每周统一更换匿名昵称','actor_id':target,'cycle':key,'result':result['state'],'reason':'只换昵称，不发布帖子'},ensure_ascii=False)))
 return result
