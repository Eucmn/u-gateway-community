import posting_record_delete
"""Persisted daily posting allocation; creates plans, never generates or publishes."""
import json,datetime,time
from zoneinfo import ZoneInfo
import post_schedule
import anonymous_rotation
TZ=ZoneInfo('Asia/Shanghai')

POSTING_NEXT_FIELDS=('start_hour','end_hour','normal_daily_limit')
_POSTING_DEFAULTS=dict(zip(POSTING_NEXT_FIELDS,(360,0,0)))
ANON_ADMIN_TRIAL_FIELDS=('anonymous_use_admin_trial','anonymous_use_admin_trial_since','anonymous_use_admin_trial_cap')

def _posting_meta(con,circle):
 row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='posting_next'",(circle,)).fetchone()
 return json.loads(row[0]) if row else {}

def _posting_fields(value):
 return {k:post_schedule.to_minute(value.get(k,default)) if k.endswith('_hour') else value.get(k,default)
         for k,default in _POSTING_DEFAULTS.items()}

def _posting_boundary(now):
 dt=datetime.datetime.fromtimestamp(now,TZ)
 boundary=dt.replace(hour=1,minute=0,second=0,microsecond=0)
 return int((boundary if dt<boundary else boundary+datetime.timedelta(days=1)).timestamp())

def posting_form(con,circle):
 value=cfg(con,circle,'posting')
 meta=_posting_meta(con,circle)
 if meta.get('at',0)>int(time.time()):
  value.update({k:v for k,v in meta.get('fields',{}).items() if k in ('start_hour','end_hour')})
 return value

def posting_save(con,circle,incoming,now=None):
 now=int(time.time() if now is None else now)
 effective=cfg(con,circle,'posting',now=now)
 desired=posting_config(incoming)
 immediate={**effective,**{k:v for k,v in desired.items() if k not in POSTING_NEXT_FIELDS}}
 for key in ANON_ADMIN_TRIAL_FIELDS:immediate.pop(key,None)
 meta=_posting_meta(con,circle)
 meta['manual_saved_at']=now
 fields=_posting_fields(desired)
 previous=_posting_fields(effective)
 if fields!=previous:
  meta.update(at=_posting_boundary(now),fields=fields)
 else:
  meta.pop('at',None);meta.pop('fields',None)
 opened=meta.setdefault('opened',{})
 if opened:
  meta.setdefault('first_opened',min(opened.values()))
 for kind,key in (('normal','enabled'),('anonymous','anonymous_enabled')):
  if immediate.get(key) and not effective.get(key):
   opened[kind]=now
   meta.setdefault('first_opened',now)
 con.execute("INSERT OR REPLACE INTO settings VALUES (?,?,?)",
             (circle,'posting_next',json.dumps(meta,ensure_ascii=False)))
 return immediate,fields!=previous

def posting_opened(con,circle,kind,now):
 stamp=int(_posting_meta(con,circle).get('opened',{}).get(kind,0))
 if stamp and post_schedule.window(kind,stamp)[2]==post_schedule.window(kind,now)[2]:
  return stamp
 return 0

def posting_waiting_for_cutoff(con,circle,now):
 at=int(_posting_meta(con,circle).get('at',0))
 return 0<at-now<=1800

def cfg(con,circle,scope,*,now=None):
 r=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(circle,scope)).fetchone()
 value=json.loads(r[0]) if r else {}
 # 读到发帖配置就同步一次时段，保证任何入口拿到的都是学校最新设置
 if scope=='posting':
  meta=_posting_meta(con,circle)
  if 0<meta.get('at',0)<=int(time.time() if now is None else now):
   value.update({k:v for k,v in meta.get('fields',{}).items() if k in ('start_hour','end_hour')})
  post_schedule.set_normal_window(value.get('start_hour',360),value.get('end_hour',0))
  value['anonymous_start_hour']=post_schedule.to_minute(
      value.get('anonymous_start_hour',post_schedule.ANONYMOUS_DEFAULT_START),post_schedule.ANONYMOUS_DEFAULT_START)
  value['anonymous_end_hour']=post_schedule.to_minute(
      value.get('anonymous_end_hour',post_schedule.ANONYMOUS_DEFAULT_END),post_schedule.ANONYMOUS_DEFAULT_END)
  value['anonymous_start_hour'],value['anonymous_end_hour']=post_schedule.set_anonymous_window(
      value['anonymous_start_hour'],value['anonymous_end_hour'])
  # 历史填充号设置不可自动迁移成已开启的管理员匿名发布。
  if value.get('anonymous_use_admin') is not True or value.get('anonymous_enabled') is not True:
   value['anonymous_enabled']=False
  value.update(enabled=False,normal_daily_limit=0,anonymous_use_admin=True)
  try:value['anonymous_daily_limit']=max(0,min(anonymous_rotation.MAX_PER_NIGHT,int(value.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT))))
  except (TypeError,ValueError):value['anonymous_daily_limit']=anonymous_rotation.DEFAULT_PER_NIGHT
 return value

def posting_config(value):
 result=dict(value)
 result.pop('random_enabled',None)
 if result.get('enabled') or result.get('normal_daily_limit',0)!=0 or result.get('anonymous_use_admin',True) is not True:
  raise ValueError('单校版仅支持管理员匿名发帖')
 number=result.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT)
 if type(number) is not int or not 0<=number<=anonymous_rotation.MAX_PER_NIGHT:
  raise ValueError('匿名帖须为0–%d的整数' % anonymous_rotation.MAX_PER_NIGHT)
 result.update(enabled=False,normal_daily_limit=0,anonymous_use_admin=True,anonymous_daily_limit=number)
 result.pop('anonymous_province',None)
 for key in ['enabled','anonymous_enabled','anonymous_use_admin','normal_review','anonymous_review']:
  if key in result and not isinstance(result[key],bool):raise ValueError('开关设置无效')
 for key in ['start_hour','end_hour','anonymous_start_hour','anonymous_end_hour']:
  if key in result:
   number=result[key]
   if isinstance(number,bool) or not isinstance(number,int) or number<0 or number>1440:
    raise ValueError('发布时段无效')
   # 老数据存的是小时，先换算成分钟再判断是否落在整点或半点
   number=post_schedule.to_minute(number)
   if number%30:raise ValueError('发布时段须为整点或半点')
   result[key]=number
 if result.get('start_hour',360)==result.get('end_hour',0):
  raise ValueError('发布时段的开始和结束不能相同')
 _astart=post_schedule.to_minute(result.get('anonymous_start_hour',post_schedule.ANONYMOUS_DEFAULT_START),
                                  post_schedule.ANONYMOUS_DEFAULT_START)
 _aend=post_schedule.to_minute(result.get('anonymous_end_hour',post_schedule.ANONYMOUS_DEFAULT_END),
                               post_schedule.ANONYMOUS_DEFAULT_END)
 try:
  result['anonymous_start_hour'],result['anonymous_end_hour']=post_schedule.anonymous_bounds(_astart,_aend)
 except ValueError as error:
  raise ValueError(str(error)) from None
 result.pop('exclude_anonymous',None)
 # 手动保存 posting 配置即视为用户接管，系统代开体验标记不能继续保留。
 for key in ANON_ADMIN_TRIAL_FIELDS:result.pop(key,None)
 return result


def merge_anon_admin_trial(con,circle,school):
    return False

def close_anon_admin_trial(con,circle,school,*,now=None,db_path=None):
    return False

def plan(con,circle,users,now=None,*,reuse_released=False,default_limit=None):
 now=int(time.time() if now is None else now)
 setting=posting_config(cfg(con,circle,'posting',now=now))
 begin_ts,end_ts,day=post_schedule.window('normal',now)
 # 匿名板块也要画同一条时间轴，排期跟定时任务共用一份，按天缓存
 anon_begin,anon_end,anon_day=post_schedule.window('anonymous',now)
 next_begin,next_end,next_day=post_schedule.next_window('anonymous',now)
 extra={'anon_begin_at':anon_begin,'anon_end_at':anon_end,
        'anon_next_begin_at':next_begin,'anon_next_end_at':next_end,
        'anon_start_hour':post_schedule.to_minute(setting.get('anonymous_start_hour',post_schedule.ANONYMOUS_DEFAULT_START)),
        'anon_end_hour':post_schedule.to_minute(setting.get('anonymous_end_hour',post_schedule.ANONYMOUS_DEFAULT_END))}
 try:
  if setting.get('anonymous_enabled'):
   import queue_snapshot
   opened=posting_opened(con,circle,'anonymous',now)
   anon=post_schedule.anonymous_plan(con,circle,users,setting['anonymous_daily_limit'],now,full_window=bool(opened))
   next_plan=post_schedule.anonymous_plan(con,circle,users,setting['anonymous_daily_limit'],next_begin+60,full_window=True)
   queue_snapshot.remember_plan(con,circle,'anonymous',anon_day,setting,anon['full_slots'])
   queue_snapshot.remember_plan(con,circle,'anonymous',next_day,setting,next_plan['full_slots'])
   extra.update({
          'anonymous_slots':[slot for slot in anon['slots'] if not opened or slot['at']>=opened],
          'anonymous_missed':[slot for slot in anon['full_slots'] if opened and slot['at']<opened],
          'anonymous_next_slots':next_plan['full_slots'],
          'anonymous_next_missed':[]})
 except Exception:
  extra.setdefault('anonymous_slots',[]);extra.setdefault('anonymous_missed',[])
  extra.setdefault('anonymous_next_slots',[]);extra.setdefault('anonymous_next_missed',[])
 # 已发条数按「周期」算：从上一个截止时刻到下一个截止时刻，满 24 小时一轮。
 # 圈主改了截止时刻，周期跟着换，发帖记录本身不动。
 sent={};sent_at={};display_missed={}
 try:
  for kind in ('normal','anonymous'):
   sent_at[kind],display_missed[kind]=post_schedule.cycle_display(con,circle,kind,now)
   sent[kind]=len(sent_at[kind])
 except Exception:
  sent={};sent_at={};display_missed={}
 anon_missed={slot['at']:slot for slot in extra.get('anonymous_missed',[])}
 anon_missed.update({slot['at']:slot for slot in display_missed.get('anonymous',[])})
 extra['anonymous_missed']=list(anon_missed.values())
 # 保留旧界面所需的历史统计字段，不创建或重写普通帖排期。
 return {'items':[{'actor':str(u['userId']),'name':u.get('userName',''),'selected':False,'date':day} for u in users],
 'normal_review':False,'anonymous_review':setting.get('anonymous_review',True),'anonymous_use_admin':True,
 'slots':[],'generation_slots':[],'boost_slots':[],'missed':[],'random_enabled':False,'enabled':False,
 'normal_daily_limit':0,'anonymous_daily_limit':setting['anonymous_daily_limit'],'anonymous_cap':anonymous_rotation.MAX_PER_NIGHT,
 'anonymous_enabled':bool(setting.get('anonymous_enabled',False)),
 'date':day,'execution_enabled':False,'begin_at':begin_ts,'end_at':end_ts,'total':0,'window':post_schedule.window_label('normal'),'start_hour':post_schedule.to_minute(setting.get('start_hour',360)),'end_hour':post_schedule.to_minute(setting.get('end_hour',0)),'anonymous_start_hour':post_schedule.to_minute(setting.get('anonymous_start_hour',post_schedule.ANONYMOUS_DEFAULT_START)),'anonymous_end_hour':post_schedule.to_minute(setting.get('anonymous_end_hour',post_schedule.ANONYMOUS_DEFAULT_END)),'anonymous_window':post_schedule.window_label('anonymous'),'normal_sent':sent.get('normal',0),'anonymous_sent':sent.get('anonymous',0),**posting_record_delete.deleted_points(con,circle),'normal_sent_at':sorted(sent_at.get('normal',[])),'anonymous_sent_at':sorted(sent_at.get('anonymous',[])),**extra}
