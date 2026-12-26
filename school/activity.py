import filler_pause as fp
import posting_record_delete
"""Persisted daily posting allocation; creates plans, never generates or publishes."""
import json,secrets,datetime,time,sqlite3
from collections import Counter
from zoneinfo import ZoneInfo
import post_schedule
import anonymous_rotation
import boost_accounts
TZ=ZoneInfo('Asia/Shanghai')

POSTING_NEXT_FIELDS=('start_hour','end_hour','normal_daily_limit')
_POSTING_DEFAULTS=dict(zip(POSTING_NEXT_FIELDS,(360,0,30)))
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
  value.update(meta.get('fields',{}))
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
   value.update(meta.get('fields',{}))
  post_schedule.set_normal_window(value.get('start_hour',360),value.get('end_hour',0))
  value['anonymous_start_hour']=post_schedule.to_minute(
      value.get('anonymous_start_hour',post_schedule.ANONYMOUS_DEFAULT_START),post_schedule.ANONYMOUS_DEFAULT_START)
  value['anonymous_end_hour']=post_schedule.to_minute(
      value.get('anonymous_end_hour',post_schedule.ANONYMOUS_DEFAULT_END),post_schedule.ANONYMOUS_DEFAULT_END)
  value['anonymous_start_hour'],value['anonymous_end_hour']=post_schedule.set_anonymous_window(
      value['anonymous_start_hour'],value['anonymous_end_hour'])
  # 历史库里可能还存着 20，读出来先夹到当前上限
  try:value['normal_daily_limit']=max(0,min(30,int(value.get('normal_daily_limit',30))))
  except (TypeError,ValueError):value['normal_daily_limit']=30
  try:value['anonymous_daily_limit']=max(0,min(anonymous_rotation.MAX_PER_NIGHT,int(value.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT))))
  except (TypeError,ValueError):value['anonymous_daily_limit']=anonymous_rotation.DEFAULT_PER_NIGHT
 return value

def draw(ids,count,previous):
 rng=secrets.SystemRandom();fresh=[x for x in ids if x not in previous];old=[x for x in ids if x in previous]
 rng.shuffle(fresh);rng.shuffle(old)
 return (fresh+old)[:count]

def posting_config(value):
 result=dict(value)
 result.pop('random_enabled',None)
 for key,default,maximum in [('normal_daily_limit',30,30),('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT,anonymous_rotation.MAX_PER_NIGHT)]:
  number=result.get(key,default)
  if isinstance(number,bool) or not isinstance(number,int) or not 0<=number<=maximum:
   raise ValueError('正常帖每日数量须为0–30的整数，匿名帖须为0–%d的整数' % anonymous_rotation.MAX_PER_NIGHT)
  result[key]=number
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

# 一天里的发帖密度。1.0 是平均，越大越密。
# 起床赶时间，少但不能没有；四节课的课内时间减一点点，10/20 分钟课间加一点点；
# 上午后半段和整个下午是密集段；午休很稀；晚自习略高于平均；熄灯前最热闹。
CURVE=((0,0.55),(360,0.55),(420,0.60),(480,0.90),(530,1.05),(540,0.90),
 (580,1.05),(600,1.15),(650,1.32),(660,1.15),(700,1.40),(720,1.42),
 (750,0.55),(810,0.40),(840,0.85),(890,1.30),(900,1.15),(940,1.35),
 (960,1.15),(1010,1.30),(1020,1.15),(1060,1.38),(1110,1.30),(1140,1.20),
 (1260,1.28),(1320,1.42),(1380,1.30),(1440,1.15))

# 改密度曲线就加一，当天已缓存的旧排期自动作废重排
RHYTHM_VERSION=5

def weight_at(minute,curve):
 """分段线性插值，minute 是一天里的第几分钟。"""
 for i in range(1,len(curve)):
  if minute<=curve[i][0]:
   t0,w0=curve[i-1];t1,w1=curve[i]
   return w0+(w1-w0)*(minute-t0)/max(1,t1-t0)
 return curve[-1][1]

def daily_curve(rng):
 """每天的曲线整体挪一挪、强弱变一变，今天和明天的时间点不会一样。"""
 points=[(CURVE[0][0],CURVE[0][1]*rng.uniform(.94,1.06))]
 for i in range(1,len(CURVE)-1):
  at,weight=CURVE[i]
  room=min(18,(at-CURVE[i-1][0])//2,(CURVE[i+1][0]-at)//2)
  points.append((at+(rng.randint(-room,room) if room>0 else 0),weight*rng.uniform(.88,1.12)))
 points.append((CURVE[-1][0],CURVE[-1][1]*rng.uniform(.94,1.06)))
 return points

def spread(begin,end,count,rng):
 """把 count 条帖子尽量均匀地摊到 [begin,end) 里，返回排好序的时间戳。

 每条占一格，落点在自己那格里随机偏一点，所以间隔是「平均间隔的 0.4~1.6 倍」，
 既不整齐也不扎堆。条数多到挤不下（平均间隔不足 8 分钟）就按容量砍条数，
 宁可少发几条，也不在一个小时里刷出十几条。
 """
 begin=int(begin);end=int(end);span=max(60,end-begin)
 count=max(1,min(int(count),max(1,span//480)))
 step=span/count
 picks=[begin+int(step*i)+int(step*rng.uniform(.2,.8)) for i in range(count)]
 picks.sort()
 return picks

CAP = 3
RELEASED = {'rejected', 'expired', 'cancelled', 'deleted'}


def evenly_trim(slots, need):
    if need <= 0:
        return []
    if len(slots) <= need:
        return slots
    if need == 1:
        return slots[:1]
    step = (len(slots) - 1) / float(need - 1)
    return [slots[int(round(i * step))] for i in range(need)]


def allocate_normal_slots(slots, rows, pool, selected, muted, limit, now, begin, end, handled_extra=(), *, reuse_released=False):
    """rows contains all normal queue rows for this circle and window day."""
    if now >= end:
        return []
    eligible = [actor for actor in dict.fromkeys(pool)
                if actor in selected and actor not in muted]
    eligible_set = set(eligible)
    used = Counter(actor for actor, state, _, _ in rows if state not in RELEASED)
    need = max(0, limit - sum(min(count, CAP) for count in used.values()))
    if not need:
        return []
    handled = {planned for _, state, _, planned in rows
               if planned is not None and not (reuse_released and state in {'cancelled', 'rejected'})}
    handled.update(handled_extra)
    kept, spare = [], []
    for at, actor in sorted(slots):
        if not max(begin, now - 60) <= at < end or at in handled:
            continue
        if actor in eligible_set and used[actor] < CAP:
            kept.append((at, actor))
            used[actor] += 1
        else:
            spare.append(at)
    for at in spare:
        if len(kept) >= need:
            break
        pick = next((actor for actor in eligible if used[actor] < CAP), None)
        if pick is None:
            break
        kept.append((at, pick))
        used[pick] += 1
    return evenly_trim(sorted(kept), need)


def plan(con,circle,users,now=None,*,reuse_released=False,default_limit=None):
 now=int(__import__('time').time() if now is None else now);dt=datetime.datetime.fromtimestamp(now,TZ)
 setting=cfg(con,circle,'posting')
 # 时段由学校自设；跨零点的窗口自动归属到开始那一天
 begin_ts,end_ts,day=post_schedule.window('normal',now)
 date=datetime.datetime.fromtimestamp(begin_ts,TZ).date()
 if default_limit is not None:
  setting.setdefault('normal_daily_limit',default_limit)
 setting=posting_config(setting)
 random_mode=False;enabled=not fp.PAUSED and bool(setting.get('enabled',False));limit=setting['normal_daily_limit']
 ids=list(dict.fromkeys(str(u['userId']) for u in users))
 # ★ 硬拦截：勾了「不参与自动发帖」的账号，在这里就剔掉。
 # 不能只靠调用方传进来的名单干净 —— 少传一次就会把人家勾掉的账号又发出去。
 try:
  _muted={str(r[0]) for r in con.execute('SELECT identity FROM posting_mutes WHERE circle=?',(circle,))}
 except Exception:
  _muted=set()
 if _muted:ids=[x for x in ids if x not in _muted]
 con.execute('CREATE TABLE IF NOT EXISTS posting_daily_plans(circle TEXT,day TEXT,value TEXT,PRIMARY KEY(circle,day))')
 def previous(offset):
  d=(date-datetime.timedelta(days=offset)).isoformat()
  r=con.execute('SELECT value FROM posting_daily_plans WHERE circle=? AND day=?',(circle,d)).fetchone()
  if r:return set(json.loads(r[0])['actors'])
  if con.execute("SELECT 1 FROM sqlite_master WHERE name='daily_selections'").fetchone():
   r=con.execute('SELECT value FROM daily_selections WHERE circle=? AND day=?',(circle,d)).fetchone()
   if r:return set(json.loads(r[0])['actors'])
  return set()
 signature=json.dumps({'random':random_mode,'limit':limit,'window':list(post_schedule.get_normal_window()),'rhythm':RHYTHM_VERSION},sort_keys=True)
 row=con.execute('SELECT value FROM posting_daily_plans WHERE circle=? AND day=?',(circle,day)).fetchone()
 saved=json.loads(row[0]) if row else None
 # 活跃账户：单账号可以突破 3 条，超出的部分不占当天名额，单独一组时间点。
 # 这组点必须有自己的签名 —— 勾选活跃账户时只补这组点，主数轴一个字节都不动。
 # 主数轴一重画，当天已经排好的单会全被撤掉、素材退回素材库。
 try:
  _boost={a:c for a,c in boost_accounts.all(con,circle).items() if a not in _muted}
 except Exception:
  _boost={}
 _boost_sig=json.dumps({'boost':_boost,'window':list(post_schedule.get_normal_window()),'rhythm':RHYTHM_VERSION,'budget':1},sort_keys=True)
 # 一天只画一次：只有上限、时段、随机模式、节奏版本变了才重画。
 # 账号池变了（新增账号、勾了「不参与自动发帖」）不动今天的数轴 ——
 # 重画会在队列里再生成一批待发内容，旧的那批还留着，实际发帖时间就叠在一起了。
 # A plan is a view of the day's rhythm. Reading or rebuilding it cannot revoke reviewed jobs.
 queued=con.execute("SELECT 1 FROM posting_queue WHERE circle=? AND day=? AND kind='normal' AND state='scheduled' LIMIT 1",
                    (circle,day)).fetchone() if con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone() else None
 if not saved or (saved.get('signature')!=signature and not queued):
  yesterday=previous(1);blocked=yesterday & previous(2)
  # 轮换账号数至少要够发满今日上限（每个账号最多 3 条）。
  # 原来随机到 5 个账号时一天只能发 15 条，用户设的 30 条永远到不了。
  _need_actors=max(1,(int(limit)+2)//3)
  if random_mode:
   # 「3 天内不重复」是尽量避开，不是禁令。池子小的时候死守会让可用账号归零，
   # 整天一个点都画不出来（长春工业 11-06 就是这样停摆的）。
   # 先避开「昨天和前天都用过的」；不够所需账号数就放宽到只避开昨天；再不够就全用。
   eligible=[x for x in ids if x not in blocked]
   if len(eligible)<_need_actors:eligible=[x for x in ids if x not in yesterday]
   # 放宽到只避开昨天以后，可能还是不够（比如昨天用了 17 个、池子只有 20 个，
   # 剩下 3 个）。原来这里只判断「一个都不剩」，3 个就照用 3 个，
   # 结果一天只排出 9 个点，圈主设的 50 条永远到不了。不够就必须全用。
   if len(eligible)<_need_actors:eligible=list(ids)
  else:
   eligible=ids
  count=min(len(eligible),max(_need_actors,secrets.randbelow(11)+5)) if random_mode else len(ids)
  selected=draw(eligible,count,yesterday) if random_mode else list(ids)
  rng=secrets.SystemRandom();rng.shuffle(selected)
  # Deal rounds fairly, never over 3 per actor or the school-wide limit.
  allocation=[]
  for round_id in range(3):
   round_actors=list(selected);rng.shuffle(round_actors)
   allocation.extend(round_actors)
  allocation=allocation[:limit];total=len(allocation)
  # 数轴永远是「整天一条」：从窗口开始铺到窗口结束。
  # 千万不能从「现在」起算 —— 那样会把剩下的条数压进剩下的时间，间隔当场变密，
  # 上午重画一次就变成一小时发十几条。已经发过的那些照旧留在记录里。
  slots=[{'actor':uid,'kind':'normal','at':at} for uid,at in zip(allocation,post_schedule.even_spread(begin_ts,end_ts,total,post_schedule.target_gap(begin_ts,end_ts,total),jitter=0.08))]
  saved={'actors':selected,'pool':ids,'signature':signature,'slots':slots}
  con.execute('INSERT OR REPLACE INTO posting_daily_plans VALUES(?,?,?)',(circle,day,json.dumps(saved)))
 selected={x for x in saved['actors'] if x not in _muted}
 # 池子变了只更新记录，不重画今天的数轴
 if set(saved.get('pool',[]))!=set(ids):
  saved['pool']=ids
  con.execute('INSERT OR REPLACE INTO posting_daily_plans VALUES(?,?,?)',(circle,day,json.dumps(saved)))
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
 try:
  normal_cycle=post_schedule.cycle('normal',now)
 except Exception:
  normal_cycle=(begin_ts,end_ts)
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
 # 每个账号当天最多 3 条（平台风控）。发满 3 条才排除，发过 1-2 条的还能接着用。
 # 原来写的是「发过一条就整天排除」—— 已有成功发帖凭据的记录继续占用当日额度。
 CAP=3
 try:
  actor_sent={}
  for actor,raw in con.execute("SELECT actor,value FROM posting_queue WHERE circle=? AND kind='normal' AND "+post_schedule.QUOTA_SENT_SQL,(circle,)):
   at=post_schedule.quota_stamp(json.loads(raw))
   if at and normal_cycle[0]<=at<normal_cycle[1]:
    actor_sent[str(actor)]=actor_sent.get(str(actor),0)+1
 except Exception:
  actor_sent={}
 # 活跃账户多出来的那些点，跟着自己的签名走。签名没变就不重算，时间点保持稳定。
 # 起点取「窗口开始」和「现在」里晚的那个：中午才勾的只铺今天剩下的时间，
 # 不能把一整天的额度压进最后两小时 —— 那样一晚上能刷出十几条。
 # 活跃账户多出来的那些点，跟着自己的签名走。签名没变就不重算，时间点保持稳定。
 # 起点取「窗口开始」和「现在」里晚的那个：中午才勾的只铺今天剩下的时间，
 # 不能把一整天的额度压进最后两小时 —— 那样一晚上能刷出十几条。
 if saved.get('boost_signature')!=_boost_sig:
  _rng=secrets.SystemRandom();_extra=[]
  _start=max(begin_ts,now-60);_span=max(60,end_ts-_start)
  # 额外点的密度不能超过主数轴：拿主数轴的平均间隔当尺子，剩余时间能放几个就放几个。
  # 只按「至少隔 30 分钟」限的话，20 个账号各 3 条能算出 60 个点，
  # 全塞进最后一百分钟，等于一分半一条，平台立刻当刷帖。
  _gap=max(1800,int((end_ts-begin_ts)/max(1,int(limit))))
  _budget=max(0,int(_span//_gap))
  _left={x:max(0,int(c)-CAP) for x,c in sorted(_boost.items())}
  _picked=[]
  # 轮流发牌：每个账号先各分一条，分完一轮再从头来，不会全给排在前面的几个账号。
  while len(_picked)<_budget and any(v>0 for v in _left.values()):
   for _a in sorted(_left):
    if len(_picked)>=_budget:break
    if _left[_a]>0:
     _left[_a]-=1;_picked.append(_a)
  if _picked and end_ts>_start:
   # 额外点不能自己单独铺：主数轴当天已经排了 limit 个点，再随便撒就是「两条前后脚」。
   # 把主数轴的点当障碍，额外点只往最空的缝里塞，跟左右都不近于 MIN_GAP。
   _avg=(end_ts-begin_ts)/float(max(1,int(limit)))
   MIN_GAP=max(600,min(1800,int(_avg*0.35)))
   _marks=sorted(int(s['at']) for s in saved['slots'] if _start-60<=int(s['at'])<end_ts)
   _bounds=[_start]+_marks+[end_ts]
   _gaps=[]
   for _i in range(len(_bounds)-1):
    _gaps.append((_bounds[_i+1]-_bounds[_i],_bounds[_i],_bounds[_i+1]))
   _gaps.sort(reverse=True)
   _marks_at=[]
   for _a in _picked:
    if not _gaps:break
    _g,_lo,_hi=_gaps[0]
    if _g<2*MIN_GAP:break          # 缝太窄，宁可不发也不挤在一起
    _gaps.pop(0)
    _at=_lo+_g//2+_rng.randint(-max(1,_g//8),max(1,_g//8))
    _at=max(_lo+MIN_GAP,min(_hi-MIN_GAP,_at))
    _marks_at.append(_at)
    _gaps.append((_at-_lo,_lo,_at))
    _gaps.append((_hi-_at,_at,_hi))
    _gaps.sort(reverse=True)
   for _a,_at in zip(_picked,_marks_at):
    _extra.append({'actor':_a,'kind':'normal','at':_at,'extra':True})
  _extra.sort(key=lambda x:x['at'])
  saved['boost_slots']=_extra
  saved['boost_signature']=_boost_sig
  con.execute('INSERT OR REPLACE INTO posting_daily_plans VALUES(?,?,?)',(circle,day,json.dumps(saved)))
 # 每个账号只留「还剩几条额度」那么多个未来的点：发满了就不再排。
 boost_slots=[]
 for _a,_c in sorted(_boost.items()):
  _left=max(0,(int(_c)-CAP)-max(0,int(actor_sent.get(_a,0))-CAP))
  boost_slots+=[s for s in saved.get('boost_slots',[]) if str(s['actor'])==_a and int(s['at'])>=now-60][:_left]
 boost_slots.sort(key=lambda x:x['at'])
 # 队列实际占额按窗口 day 计算，和生成、发布的配额门一致。
 generation_slots=[]
 slots=[]
 if enabled and now<end_ts:
  queue_rows=[]
  handled_extra=set()
  if con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone():
   rows=con.execute(
    "SELECT actor,CASE WHEN "+post_schedule.QUOTA_DELETED_SQL+" THEN 'verified' ELSE state END,"
    "json_extract(value,'$.scheduled_at'),json_extract(value,'$.planned_slot') "
    "FROM posting_queue WHERE circle=? AND day=? AND kind='normal' "
    "AND COALESCE(json_extract(value,'$.displaced'),0)=0",(circle,day))
   queue_rows=[(str(actor),state,int(at) if at is not None else None,
                int(planned) if planned is not None else None)
               for actor,state,at,planned in rows]
   handled_extra={int(at) for (at,) in con.execute(
    "SELECT json_extract(value,'$.planned_slot') FROM posting_queue "
    "WHERE circle=? AND day<>? AND kind='normal' "
    "AND json_extract(value,'$.planned_slot')>=? "
    "AND json_extract(value,'$.planned_slot')<?",(circle,day,begin_ts,end_ts))}
  original=[(int(s['at']),str(s['actor'])) for s in saved['slots']]
  candidates=allocate_normal_slots(original,queue_rows,ids,selected,_muted,
                                   int(limit),now,begin_ts,end_ts,handled_extra,reuse_released=reuse_released)
  generation_slots=[{'at':at,'actor':actor,'kind':'normal'} for at,actor in candidates]
  # 已入队未发的点继续显示，worker 只消费尚未入队的候选。
  original_times={at for at,_ in original}
  visible={s['at']:s for s in generation_slots}
  for actor,state,_,planned in queue_rows:
   if state=='scheduled' and planned in original_times and now-60<=planned<end_ts:
    visible[planned]={'at':planned,'actor':actor,'kind':'normal'}
  slots=[visible[at] for at in sorted(visible)]
 # 该发没发：存档里时间已经过去、又对不上任何一条发帖记录的点。
 # 中午才开通后台、素材不够、发帖失败、被撤单，都会在这里露出来，前端画成棕色。
 # 只认普通发帖；匿名另算，没动。
 try:
  _sent=sorted(int(x) for x in sent_at.get('normal',[]))
  missed=[]

  # 原来是「这个点前后两小时内有没有任何一条发帖记录」，一条实发帖会吞掉前后好几个数轴点，
  # 圈主看到的就是「3 点之前一片空白」，其实那些点都没生成。
  # 现在：数轴上有这个点、队列里没有对应 planned_slot 的，就画棕色（没发出去）。
  try:
   _planned={int(r[0]) for r in con.execute(
       "SELECT json_extract(value,'$.planned_slot') FROM posting_queue WHERE circle=? AND kind='normal' AND day=?",
       (circle,day)).fetchall() if r[0] is not None}
  except Exception:
   _planned=set()
  missed_before=now-60
  if con.execute("SELECT 1 FROM sqlite_master WHERE name='daytime_prep_runs'").fetchone():
   catchup=con.execute("SELECT at FROM daytime_prep_runs WHERE circle=? AND day=?",(circle,day)).fetchone()
   if catchup:missed_before=max(missed_before,int(catchup[0]))
  for _t in sorted(int(s['at']) for s in saved['slots'] if enabled and int(s['at'])<missed_before):
   if _t in _planned:continue
   missed.append({'at':_t})
 except Exception:
  missed=[]
 normal_missed={slot['at']:slot for slot in missed}
 normal_missed.update({slot['at']:slot for slot in display_missed.get('normal',[])})
 missed=list(normal_missed.values())
 # 这里不再有「收工」。曾经有一道保险丝：只要有一对相邻点挨得太近，就把整天清空。

 # 而 26 分钟本来就在正常范围里（平均 54 分钟，spread 允许 0.4~1.6 倍）。
 # 数轴是整天铺满的，spread 自己保证最密 8 分钟一条，不会出现「一小时十几条」。
 # 这道保险丝只会误杀，已删。少几个点可以接受，整天没有点不行。
 return {'items':[{'actor':str(u['userId']),'name':u.get('userName',''),'selected':str(u['userId']) in selected,'date':day} for u in users],
 'normal_review':setting.get('normal_review',False),'anonymous_review':setting.get('anonymous_review',True),'anonymous_use_admin':bool(setting.get('anonymous_use_admin',False)),'anonymous_province':str(setting.get('anonymous_province') or __import__('proxy_pool').province_of(__import__('os').environ.get('HUYOU_SCHOOL',''))),'slots':slots,'generation_slots':generation_slots,'boost_slots':boost_slots,'missed':missed,'random_enabled':random_mode,'enabled':enabled,'normal_daily_limit':limit,'anonymous_daily_limit':setting['anonymous_daily_limit'],'anonymous_cap':anonymous_rotation.MAX_PER_NIGHT,'anonymous_enabled':bool(setting.get('anonymous_enabled',False)),
 'date':day,'execution_enabled':False,'begin_at':begin_ts,'end_at':end_ts,'total':len(slots),'window':post_schedule.window_label('normal'),'start_hour':post_schedule.to_minute(setting.get('start_hour',360)),'end_hour':post_schedule.to_minute(setting.get('end_hour',0)),'anonymous_start_hour':post_schedule.to_minute(setting.get('anonymous_start_hour',post_schedule.ANONYMOUS_DEFAULT_START)),'anonymous_end_hour':post_schedule.to_minute(setting.get('anonymous_end_hour',post_schedule.ANONYMOUS_DEFAULT_END)),'anonymous_window':post_schedule.window_label('anonymous'),'normal_sent':sent.get('normal',0),'anonymous_sent':sent.get('anonymous',0),**posting_record_delete.deleted_points(con,circle),'normal_sent_at':sorted(sent_at.get('normal',[])),'anonymous_sent_at':sorted(sent_at.get('anonymous',[])),**extra}
