"""Per-identity reviewed posting queue. Anonymous submission remains disabled until verified."""
import filler_pause as fp
import json,time,secrets,datetime,hashlib,re,math
from pathlib import Path
from zoneinfo import ZoneInfo
from difflib import SequenceMatcher
import activity,model_client,tasks,service_access,source_editor
import registry,os,anonymous_rotation
import source_selector,material_store,post_schedule,vision,boost_accounts,actor_preferences
TZ=ZoneInfo('Asia/Shanghai')

NEIGHBOR={'morning':('forenoon',),'forenoon':('morning','noon'),'noon':('forenoon','afternoon'),'afternoon':('noon','evening'),'evening':('afternoon','late'),'late':('evening',)}

def time_bucket(ts):
    # 一条帖子在哪个时段发出去，只影响选素材，不影响排期本身
    hour=datetime.datetime.fromtimestamp(int(ts),TZ).hour
    if 5<=hour<9:return 'morning'
    if 9<=hour<12:return 'forenoon'
    if 12<=hour<14:return 'noon'
    if 14<=hour<18:return 'afternoon'
    if 18<=hour<22:return 'evening'
    return 'late'

def time_bias(bucket,tag):
    # 时段只是背景，不是选题：同时段的素材多给点机会，其余照样能选中，不排他
    if tag=='any':return 1.2
    if tag==bucket:return 3.0
    if tag in NEIGHBOR.get(bucket,()):return 1.6
    return .6

def _recent_topic_tags(con,circle,kind,day,at):
    if kind!='anonymous':return []
    import content_guard_b2
    try:
        rows=con.execute(
            "SELECT value FROM posting_queue WHERE circle=? AND kind='anonymous' AND day=? "
            "AND state IN ('scheduled','submitting','submitted','verified','unknown') "
            "AND COALESCE(json_extract(value,'$.planned_slot'),0)<? "
            "ORDER BY json_extract(value,'$.planned_slot') DESC LIMIT 2",(circle,day,int(at))).fetchall()
    except Exception:
        return []
    tags=[]
    for (raw,) in rows:
        try:
            data=json.loads(raw)
            tag=str(data.get('topic_tag') or content_guard_b2.topic_tag(data.get('content') or ''))
        except Exception:
            tag=''
        if tag:tags.append(tag)
    return tags


def moment_of(ts):
    # 发帖那一刻的背景。只交给模型判断「这话现在说成立吗」，不拿来定选题。
    at=datetime.datetime.fromtimestamp(int(ts),TZ)
    season='冬' if at.month in (12,1,2) else '春' if at.month in (3,4,5) else '夏' if at.month in (6,7,8) else '秋'
    return {'date':'%d月%d日'%(at.month,at.day),'weekday':'周'+'一二三四五六日'[at.weekday()],
            'clock':at.strftime('%H:%M'),'season':'%s季'%season,'bucket':time_bucket(int(ts))}

def schema(con):
 con.execute('CREATE TABLE IF NOT EXISTS posting_trash(id TEXT PRIMARY KEY,circle TEXT,value TEXT,deleted INTEGER)')
 old=con.execute("SELECT sql FROM sqlite_master WHERE name='posting_queue'").fetchone()
 if old and 'slot' not in old[0]:
  con.execute('ALTER TABLE posting_queue RENAME TO posting_queue_before_slots')
  con.execute('CREATE TABLE posting_queue(id TEXT PRIMARY KEY,circle TEXT,task TEXT,actor TEXT,day TEXT,kind TEXT,value TEXT,state TEXT,created INTEGER,slot INTEGER NOT NULL DEFAULT 0,UNIQUE(circle,actor,day,kind,slot))')
  con.execute('INSERT INTO posting_queue SELECT *,0 FROM posting_queue_before_slots')
  con.execute('DROP TABLE posting_queue_before_slots')
 else:con.execute('CREATE TABLE IF NOT EXISTS posting_queue(id TEXT PRIMARY KEY,circle TEXT,task TEXT,actor TEXT,day TEXT,kind TEXT,value TEXT,state TEXT,created INTEGER,slot INTEGER NOT NULL DEFAULT 0,UNIQUE(circle,actor,day,kind,slot))')
 con.execute('CREATE TABLE IF NOT EXISTS publication_clock(circle TEXT PRIMARY KEY,next_at INTEGER)')
 material_store.schema(con)


def fingerprint(con,text,uid,save=False):
 con.execute('CREATE TABLE IF NOT EXISTS content_fingerprints(id TEXT PRIMARY KEY,value TEXT)')
 text=re.sub(r'\W','',text).lower();grams={hashlib.sha256(text[i:i+3].encode()).hexdigest()[:16] for i in range(max(0,len(text)-2))}
 duplicate=not grams or any(len(grams & set(json.loads(r[0])))/max(len(grams),len(json.loads(r[0])),1)>.65 for r in con.execute("SELECT f.value FROM content_fingerprints f JOIN posting_queue q ON q.id=f.id WHERE q.state NOT IN ('cancelled','rejected')"))
 if save and not duplicate:con.execute('INSERT INTO content_fingerprints VALUES(?,?)',(uid,json.dumps(sorted(grams))))
 return duplicate

class ManualTimeWarning(ValueError):
 def __init__(self, reason, slot):
  super().__init__(reason)
  self.slot=slot


class CandidateBlocked(ValueError):
    """A different material can still use the same automatic posting slot."""


def generate(session,con,circle,task_id,key_path,planned_at=None,source_id=None,hold=False,force=False,manual_request=None,replace_job=None,explicit_actor=None,explicit_kind=None,*,known_users=None,confirmed_time_reason=""):
 if fp.PAUSED:
  if explicit_kind!='anonymous' or not fp.admin(session,explicit_actor):raise ValueError(fp.MESSAGE)
  import publication_queue,os as _pause_os
  if not publication_queue._should_use_admin_anon(activity.cfg(con,circle,'posting'),_pause_os.environ.get('HUYOU_SCHOOL',circle)):raise ValueError(fp.MESSAGE)
  if known_users is None:known_users=[]
 schema(con)

 con.commit()
 if explicit_actor is not None:
  kind=explicit_kind or 'normal'
  actor=actor_preferences.require_fixed_publisher(con,circle,session.uid,explicit_actor,kind)
  value=tasks.default_task(session,con,circle,actor,kind)
 else:
  board_options=tasks.boards(session,circle) if known_users is not None else None
  actor,value=tasks.resolve(session,con,circle,task_id,known_users=known_users,board_options=board_options);kind=value.get('kind','normal')
 if kind=='normal' and str(actor) in tasks.muted_actors(con,circle):return {'skipped':True,'reason':'账号不参与发帖'}
 # muted_actors 也会建表；建表是写语句，先提交再调平台。
 con.commit()

 if known_users is None:
  users=session.core('/circle/bump/user/list/v20',{'circle_id':circle,'query_type':2})
  if users.get('status')!=100000:raise ValueError('账号授权失效')
  known_users=users['data']['list']

 is_admin=str(actor)==str(session.uid)
 if is_admin and explicit_actor is None:raise ValueError('管理员账号不参与自动发帖')
 if not is_admin and actor not in {str(u['userId']) for u in known_users}:raise ValueError('任务账号不属于当前圈子')
 now=int(time.time())
 # 活跃账户突破单账号 3 条的限制，上限由圈主设（默认 10）。匿名发帖不受影响。
 boost=boost_accounts.cap(con,circle,actor) if kind=='normal' else 0
 setting=activity.cfg(con,circle,'posting')
 begin,end,today=post_schedule.window(kind,int(planned_at or now))
 if planned_at and source_id is None and not hold:
  import publication_queue
  if not max(begin,now)<=int(planned_at)<end:
   return {'skipped':True,'reason':'原排点已过或不在发布窗口，未调用模型'}
  if publication_queue.occupied_slot(con,circle,kind,today,int(planned_at)):
   return {'skipped':True,'reason':'原排点已有待发或提交记录，未调用模型'}
 if replace_job is not None:
  import manual_schedule
  if manual_request is None or not manual_schedule.replaceable(con,circle,replace_job,actor,kind,planned_at,now):
   raise ValueError('原自动排期已变化，请刷新')
 excluded_job=replace_job or ''
 # 匿名帖全部由管理员代发，没有单账号限制，只受每日上限约束
 maximum=int(setting.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT)) if kind=='anonymous' else (boost or min(3,int(value.get('daily_limit',3))))
 school_limit=int(setting.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT) if kind=='anonymous' else setting.get('normal_daily_limit',30))
 if kind=='anonymous':
  _anon_total=con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND day=? AND kind='anonymous' AND "+post_schedule.QUOTA_RESERVED_SQL+" AND id!=?",(circle,today,excluded_job)).fetchone()[0]
  if _anon_total>=maximum:return {'skipped':True,'reason':'匿名发帖今日已达到上限'}
 if con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind=? AND "+post_schedule.QUOTA_RESERVED_SQL+" AND id!=?",(circle,actor,today,kind,excluded_job)).fetchone()[0]>=maximum:return {'skipped':True,'reason':'此账号今日已达到配额'}
 # 学校总名额按「每个账号最多算 3 条」统计：活跃账户第 4 条起不占名额，
 # 它多发的不能把普通账号的名额挤掉。没勾活跃账户时算出来跟直接 count 一样。
 # 匿名只有管理员一个身份，上面 maximum 就是每日上限，这里不用再算一遍
 if kind=='normal' and boost_accounts.quota_used(con,circle,today,kind,exclude_job=replace_job)>=school_limit:return {'skipped':True,'reason':'今日已达到总配额'}
 plan=activity.plan(con,circle,known_users)
 con.commit()
 # 活跃账户不受轮换计划限制：它本来就要多发几条，没被随机抽中也得能生成。
 persona=con.execute('SELECT description,tags FROM personas WHERE circle=? AND identity=?',(circle,actor)).fetchone()
 # 模板画像（几十个号套同一句话）不算画像：改用本圈的圈级画像，没有就当作没有画像。
 if not persona or len(str(persona[0] or '').strip())<80:
  circle_persona=con.execute("SELECT description,tags FROM personas WHERE circle=? AND identity=''",(circle,)).fetchone()
  if circle_persona and len(str(circle_persona[0] or '').strip())>=80:
   persona=circle_persona
  elif persona and len(str(persona[0] or '').strip())<80:
   persona=('','')
 persona=persona or ('','')
 if explicit_actor is not None or board_options is None:board_options=tasks.boards(session,circle)
 boards=[b for b in board_options if str(b['boardId']) in value['boards'] and bool(b.get('anonymous'))==(kind=='anonymous') and b.get('boardName')!='通知']
 if not boards:raise ValueError('任务没有可用的目标动态分区')
 facts=[dict(id=r[0],question=r[1],answer=r[2],source=r[3]) for r in con.execute('SELECT id,question,answer,source FROM knowledge WHERE circle=? ORDER BY updated DESC LIMIT 30',(circle,))]
 import material_priority
 pool=[] if force else material_store.pending_pool(con,circle,kind,mixed=not source_id,source_id=source_id,allow_history=manual_request is not None)
 if not source_id:
  import manual_schedule
  reserved=manual_schedule.reserved_sources(con,circle,kind)
  pool=[source for source in pool if str(source['id']) not in reserved]
 # 选材池会顺手做清库维护；先提交，别让写锁跟着后面的选材模型调用一起挂几十秒。
 con.commit()
 # 圈主在「立即发送」里二次确认后，指定的那一条不受跨校占位/冷却影响；
 # 普通/匿名分类、性别、近重复和敏感素材冷却仍然照常检查。
 if source_id and force and not any(str(x.get('id'))==str(source_id) for x in pool):
  _row=con.execute("SELECT m.source,m.digest,s.value FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
                   "WHERE m.circle=? AND m.source=? AND m.kind=? AND m.state='pending' AND m.job IS NULL AND COALESCE(m.published,0)=0",
                   (circle,str(source_id),kind)).fetchone()
  if _row:
   _value=json.loads(_row[2])
   pool.append({**_value,'id':_row[0],'digest':_row[1] or ''})
 pool=[x for x in pool if
       (force and source_id and str(x.get('id'))==str(source_id))
       or (material_priority.category(x)=='regular' and ((source_id and force) or x.get('source_circle_id')!=str(circle)))
       or material_priority.local_source_allowed(x,circle)]
 if not pool:
  if manual_request is not None:
   blocked=material_store.schedule_source_reason(con,circle,source_id,kind,now)
   if not blocked:
    source_row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,str(source_id))).fetchone()
    if source_row:
     import subject_policy
     source_data=json.loads(source_row[0])
     blocked=subject_policy.dispatch_reason(con,circle,source_data,now=planned_at or now)
     if not blocked and source_data.get('sensitive'):
      blocked='敏感素材需与上一条同类素材至少间隔三天'
     if not blocked and str(source_data.get('source_circle_id') or '')==str(circle):
      blocked='素材来自本圈，不能重复搬运排期'
   raise ValueError(blocked or '素材已不在可排期列表，请刷新后重新选择')
  if source_id is not None:raise ValueError('这条素材当前不可发送，请检查是否已排期、已使用或仍在冷却期')
  raise ValueError('可用素材已经用完，请先补充素材')
 if kind!='anonymous':
  gender=actor_preferences.genders(con,circle,[u['userId'] for u in known_users]).get(str(actor))
  pool=[x for x in pool if actor_preferences.compatible(x.get('content'),gender)]
  if not pool:
   raise ValueError('素材正文与拟发帖账号的人设性别不符' if manual_request is not None else '暂无符合账号性别设定的可用素材')
  _state_pool=[];_state_err=None
  for _x in pool:
   _err=actor_preferences.check_state_conflict(con,circle,actor,_x.get('content'),kind=kind,now=planned_at or now)
   if _err:_state_err=_state_err or _err
   else:_state_pool.append(_x)
  pool=_state_pool
  if not pool:
   raise ValueError(_state_err if manual_request is not None else (_state_err or '暂无符合账号本周期状态设定的可用素材'))
 else:
  gender=None
 stable_draft=bool(planned_at and not manual_request and model_client.routing_pilot(os.environ.get('HUYOU_SCHOOL','')))
 if stable_draft:
  from random import Random
  rng=Random(f'{circle}:{task_id}:{planned_at}')
  pool.sort(key=lambda x:str(x['id']))
 else:
  rng=secrets.SystemRandom()
 rng.shuffle(pool)
 # Prefer unconsumed sources; dedup remains local to already prepared/published content.
 available=[x for x in pool if force or not fingerprint(con,str(x.get('content','')),'',False)]
 # 时段只是背景，不是选题。同时段的素材多给一点机会，其余照样能选中，不排他。
 # 真人不会「七点整就必须发起床帖」，所以这里只调概率，不划死范围。
 moment=moment_of(int(planned_at or now));bucket=moment['bucket']
 # 深夜素材（best_time=late）只排在深夜时段（22:00 之后），
 # 白天和傍晚的时点不选它——圈主要求「深夜的话得放在深夜的位置」。
 # 只有真的没有别的素材可选时才放行，避免时点空着。
 if bucket!='late' and not source_id:
  _day=[x for x in available if str(x.get('best_time') or 'any')!='late']
  if _day:available=_day
 if source_id:
  # 素材库指定的那一条，不参与随机挑
  available=[x for x in available if str(x.get('id'))==str(source_id)]
  if not available:
   body=next((str(x.get('content') or '') for x in pool if str(x.get('id'))==str(source_id)),'')
   if len(re.sub(r'\W','',body))<3:
    raise ValueError('素材有效正文不足三字，无法排期')
   raise ValueError('已有排期或历史发帖与这条素材重复，不能再次排期')
 else:
  available=sorted(available,key=lambda x:-math.log(max(rng.random(),1e-12))/time_bias(bucket,str(x.get('best_time') or 'any')))
 # 光靠查重不够：把本校这个周期已经排过/发过的内容一起交给选材模型，
 # 让它避开同样的题材和表达。以前只管活跃账户，现在所有账号都管 ——
 # 圈主要求同一所学校一天里尽量不重样。
 extra_rule=''
 try:
  _begin,_end=post_schedule.cycle(kind,now);_past=[]
  for (_raw,) in con.execute("SELECT value FROM posting_queue WHERE circle=? AND kind=? AND state IN ('submitted','verified','unknown','submitting','scheduled','pending_review')",(circle,kind)):
   _d=json.loads(_raw);_at=int(_d.get('scheduled_at') or _d.get('planned_slot') or 0)
   if _at and _begin<=_at<_end and _d.get('content'):_past.append(str(_d['content'])[:60])
  if _past:extra_rule='本校本周期已经发过这些内容，这次不要选同样的题材和表达：'+' / '.join(_past[-12:])
 except Exception:
  extra_rule=''
 _req=tasks.requirements(value)
 _facts_text='\n'.join(('%s %s'%(str(x.get('question') or ''),str(x.get('answer') or ''))) for x in facts)
 _night_prompt=''
 if kind=='anonymous':
  import content_guard_b2
  _night_prompt=content_guard_b2.slot_prompt(planned_at or now,_facts_text)
  _req=(_req+'\n' if _req else '')+_night_prompt
 if extra_rule:_req=(_req+'\n' if _req else '')+extra_rule
 import subject_policy
 # 指纹查询第一次会建表（写语句），先落地再调选材模型。
 con.commit()
 if not source_id:
  pools={category:[] for category in (*material_priority.DEFAULT_ORDER,'channel')}
  for candidate in available:
   _decision,_why=subject_policy.temporal(candidate,planned_at or now)
   if _why:
    subject_policy.skip_source(con,circle,candidate['id'],_why,now)
    continue
   verdict=material_store.permanent_policy(con,circle,candidate)
   if verdict['blocked']:
    material_store.invalidate_pending(con,circle,candidate['id'],verdict['reason'],now)
   else:
    pools[material_priority.category(candidate)].append(candidate)
  from seasonal_history import pools_in_order
  available,_spare=pools_in_order(pools,planned_at or now)
 else:
  _spare=[]
 _at=int(planned_at or now)
 _recent_tags=_recent_topic_tags(con,circle,kind,today,_at)
 _avoid_tags=set(_recent_tags[-1:]) if _recent_tags else set()
 # 先用确定性规则过滤候选，再交给模型排序；发布前仍会复查。
 def _pre_filter(cands):
  if force:return cands
  out=[]
  for candidate in cands:
   _why = subject_policy.dispatch_reason(con, circle, dict(candidate, kind=kind, material_source=candidate.get('id')), now=_at)
   if _why:
    stable=material_store.permanent_policy(con,circle,candidate)
    if stable['blocked']:
     material_store.invalidate_pending(con,circle,candidate['id'],stable['reason'],now)
    elif manual_request is None:
     subject_policy.skip_source(con, circle, candidate['id'], _why)
    if manual_request is not None:
     con.commit()
     raise ValueError(_why)
    continue
   _time_why = subject_policy.late_time_reason(candidate.get('content',''), _at) or subject_policy.time_reason(candidate.get('content',''), _at)
   if _time_why and _time_why!=confirmed_time_reason:
    if manual_request is not None:
     raise ManualTimeWarning(_time_why,_at)
    continue
   out.append(candidate)
  return out
 pre_filtered = _pre_filter(available)
 if not pre_filtered and _spare:
  # 选中的类别被规则整批筛空了：换其他类别再筛一遍，别让时点空着。
  # 以前这里直接失败，一个类别不合适就整天排不出来。
  pre_filtered = _pre_filter(_spare)
 con.commit()
 available = pre_filtered
 if available and material_priority.category(available[0]) in ('history','channel'):available=available[:12]
 if not available:
  raise ValueError('当前候选均未通过发布规则或时间检查，本次未调用排序模型')
 _edit=None
 if manual_request is not None or force:
  ranked,match_reason,match_meta=available,'手动指定素材',{}
 else:

  # 直接抛 UnboundLocalError（页面显示「准备失败，未发布」），所有圈的手动排期全坏。
  _boards=[{'id':str(b['boardId']),'name':b['boardName']} for b in boards]
  ranked,match_reason,match_meta,_edit=source_selector.rank(con,circle,key_path,available,persona[0],persona[1],_req,moment,_boards,avoid_tags=_avoid_tags)
  if not ranked and _spare:
   fallback=_pre_filter(_spare)
   con.commit()
   if fallback:ranked,match_reason,match_meta,_edit=source_selector.rank(con,circle,key_path,fallback,persona[0],persona[1],_req,moment,_boards,avoid_tags=_avoid_tags)
 if not ranked:raise ValueError('当前素材没有适合此账号的内容，未编造帖子')
 _at=int(planned_at or now)
 # 题材随机配额 + 时段分散摊派：对模型初选与兜底候选均按时段与配额重排，只调顺序不淘汰素材。
 _seen={str(c.get('id')) for c in ranked}
 _rest=[c for c in available if str(c.get('id')) not in _seen]
 try:
  import post_types
  ranked=post_types.prefer(con,circle,today,ranked,planned_at=_at)
  _rest=post_types.prefer(con,circle,today,_rest,planned_at=_at)
 except Exception:
  pass
 # 保住选材二合一 _edit 命中率：如果 _edit 对应的素材在 ranked 里，放回首位避免白调一次 source_editor。
 if _edit and _edit.get('id'):
  _eid=str(_edit.get('id'))
  _idx=next((i for i,c in enumerate(ranked) if str(c.get('id'))==_eid),None)
  if _idx:
   ranked=[ranked[_idx]]+ranked[:_idx]+ranked[_idx+1:]
 _cands=list(ranked)+_rest
 if _spare:
  _cands+=_pre_filter(_spare)
  con.commit()
 _tried_ids=set()
 for _review_try in range(4):
  source=None;_last_reason=''
  for _candidate in _cands[:30]:
   if len(_tried_ids)>=4:break
   _cid=str(_candidate.get('id'))
   _,_time_issue=subject_policy.temporal(_candidate,_at)
   if _time_issue:
    subject_policy.skip_source(con,circle,_cid,_time_issue,now);con.commit()
    _last_reason=_time_issue;_tried_ids.add(_cid);continue
   if _cid in _tried_ids:continue
   _why='' if force else subject_policy.dispatch_reason(con,circle,dict(_candidate,material_source=_candidate.get('id')),now=_at)
   if _why:
    _tried_ids.add(_cid)
    subject_policy.skip_source(con,circle,_candidate['id'],_why);con.commit();_last_reason=_why;continue
   _time_why='' if force else (subject_policy.late_time_reason(_candidate.get('content',''),_at) or subject_policy.time_reason(_candidate.get('content',''),_at))
   if _time_why and _time_why!=confirmed_time_reason:
    _tried_ids.add(_cid)
    _last_reason=_time_why;continue
   source=_candidate;_tried_ids.add(_cid);break
  if not source:
   raise ValueError((_last_reason or '当前素材没有适合此账号的内容')+'，素材已跳过')

  # 图片只有审核通过才随帖发出。看不了、拿不准的一律去掉图，只发文字。
  # 文字本身依赖图片的素材，在筛查阶段已经按 image 拦掉了。
  dropped=''
  if source.get('images'):
   analysis=None
   review=con.execute('SELECT value FROM image_reviews WHERE circle=? AND source=? ORDER BY created DESC,rowid DESC LIMIT 1',(circle,source['id'])).fetchone() if con.execute("SELECT 1 FROM sqlite_master WHERE name='image_reviews'").fetchone() else None
   if review:
    cached=json.loads(review[0])
    # 同一批图、同一版规则才复用；改过口径的旧结论一律重判
    if cached.get('images')==source['images'] and cached.get('rule')==vision.RULE:analysis=cached
   if analysis is None:
    try:
     analysis=vision.inspect(con,circle,source['id'],source,Path(key_path).with_name('vision-key.dpapi'))
    except Exception as e:
     analysis={'error':'%s: %s'%(type(e).__name__,str(e)[:120])}
    # 图片结论可能已经写库；先提交，别带着写事务去调正文模型。
    con.commit()
   if analysis.get('risk')=='allow':
    source['image_analysis']=analysis
   elif analysis.get('risk')=='review' and not analysis.get('error'):
    # 判不准的不当坏图处理：图不丢，这条也不发，整条素材退回待审核等圈主看一眼。
    # 圈主点通过时会把图片结论改成 allow，不会被拦第二次。
    _why='；'.join(analysis.get('reasons') or []) or '图片看不准'
    con.execute("UPDATE material_catalog SET state='disputed',job=NULL,reason=? "
                "WHERE circle=? AND source=? AND state='pending'",
                ('配图待确认：'+_why[:200],circle,source['id']))
    con.commit()
    raise ValueError('配图需要人工确认，已转到素材库待审核')
   else:
    dropped=analysis.get('error') or '图片未通过审核'
    source['images']=[]
  if manual_request is not None or force:
   preferred=str(source.get('board_id') or source.get('boardId') or '')
   board=next((b for b in boards if str(b['boardId'])==preferred),boards[0])
   prepared={'content':str(source.get('content') or '').strip(),'board':str(board['boardId']),
             'edit_mode':'keep','semantic_facts':[],'reason':'圈主手动选择素材'}
  else:
   prepared=None
   if _edit and str(_edit.get('id'))==str(source.get('id')):

    try:prepared=source_editor.finish(source,_boards,_edit)
    except ValueError:prepared=None
   if prepared is None:
    prepared=source_editor.prepare(con,circle,key_path,source,'',_boards,facts,moment,constraints=_night_prompt)
  text=prepared['content']
  if len(re.sub(r'\W','',text))<3:raise ValueError('素材有效正文不足三字，无法发布')
  if len(text)>1500:raise ValueError('正文超过 1500 字上限')
  _at=int(planned_at or now)
  _bucket='' if force else subject_policy.topic_bucket_reason(con,circle,text,_at)
  if _bucket:
   if manual_request is not None:raise ValueError(_bucket)
   _tried_ids.add(str(source['id']))
   subject_policy.skip_source(con,circle,source['id'],_bucket);con.commit()
   if _review_try<3 and source_id is None:continue
   raise ValueError(_bucket+'，素材已跳过')
  reason='' if force else subject_policy.assess(con,circle,{'content':text,'subject':source.get('subject'),
      'source':source.get('id'),'source_type':source.get('source_type'),
      'source_circle_id':source.get('source_circle_id'),'kind':kind},now=_at)['reason']
  if not force:reason=reason or subject_policy.editor_fact_reason(text,prepared['semantic_facts'],_at,source_type=source.get('source_type'))
  if reason:
   if manual_request is not None:
    raise ValueError(reason)
   _tried_ids.add(str(source['id']))
   subject_policy.skip_source(con,circle,source['id'],reason);con.commit()
   if _review_try<3 and source_id is None:continue
   raise ValueError(reason+'，素材已跳过')
  _late='' if force else subject_policy.late_time_reason(text,_at)
  if _late and _late!=confirmed_time_reason:
   if manual_request is not None:
    raise ManualTimeWarning(_late,_at)
   _tried_ids.add(str(source['id']))
   subject_policy.skip_source(con,circle,source['id'],_late);con.commit()
   if _review_try<3 and source_id is None:continue
   raise ValueError(_late+'，这条素材保留到合适时间')
  _time='' if force else subject_policy.time_reason(text,_at)
  if _time and _time!=confirmed_time_reason:
   if manual_request is not None:
    raise ManualTimeWarning(_time,_at)
   _tried_ids.add(str(source['id']))
   _hold=subject_policy.time_hold_until(text,_at) or _at+1800
   con.execute("UPDATE material_catalog SET hold_until=?,reason=? WHERE circle=? AND source=? AND state='pending'",
               (_hold,_time,circle,source['id']))
   con.commit()
   if _review_try<3 and source_id is None:continue
   raise ValueError(_time+'，这条素材已推迟到允许时段')

  if kind!='anonymous' and not actor_preferences.compatible(text,gender):raise ValueError('正文自述与账号性别设定不符')
  import persona_lock
  chosen_actor=actor
  if kind!='anonymous' and not is_admin and persona_lock.extract(text):
   chosen_actor=persona_lock.pick(con,circle,actor,known_users,text,kind,today,school_limit,prepared['board'],
      session.uid,tasks.muted_actors(con,circle),exclude=excluded_job,reserved=True,
      pinned=bool(explicit_actor is not None or replace_job or not value.get('default')))
   if not chosen_actor:
    if _review_try < 2 and manual_request is None and source_id is None:
     continue
    raise ValueError('没有可用且人设相容的账号，这条素材未排期')
  _reviewed_at=0
  _approval_context=None
  if planned_at and source_id is None and not hold:
   import catalog_review
   con.commit()
   reason=subject_policy.recent_topic_reason(con,circle,text,_at)
   if not reason:
    _approval_context=catalog_review.approval_context(con,circle,text,_at)
    reason=catalog_review.review(con,circle,key_path,text,_at,'填充帖',stage='排期准备',ref=source['id'],source=source,post_kind=kind)
   if not reason:
    _reviewed_at=int(time.time())
   if reason:
    _tried_ids.add(str(source['id']))
    subject_policy.skip_source(con,circle,source['id'],reason)
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle,'posting',now,json.dumps({'action':'发帖准备','result':'发布前拦截','kind':kind,
                 'reason':reason,'content':text,'planned_slot':_at},ensure_ascii=False)))
    con.commit()
    if _review_try < 3 and manual_request is None and source_id is None:
     continue
    raise CandidateBlocked(reason)
  break

 actor=chosen_actor
 board=prepared['board'];meta={k:prepared[k] for k in ['model','usage','semantic_facts'] if k in prepared}
 uid=secrets.token_hex(12)
 if not force and fingerprint(con,text,uid,True):raise ValueError('与已有草稿重复度过高，已拦截')
 # 指纹先落库再提交：下面要等跨校共享库（最多两个 5 秒超时），
 # 不能攥着本校写锁陪它等。
 con.commit()
 # 跨校占位：同一条素材当天只给一所学校用，别校 3 天内发过的也不再用；
 # 最终正文当天跨校相似度 >=85% 的同样拦下。先占位，发不出去再释放。
 import content_usage
 _digest=str(source.get('digest') or '')
 _claim=content_usage.claim_source(_digest,circle,uid,now,allow_history=manual_request is not None)
 if _claim!='ok' and not force:
  material_store.release(con,circle,uid);con.commit()
  if _claim=='cooling':raise ValueError('这条素材别校最近 3 天发过，换一条')
  if _claim=='taken':raise ValueError('这条素材今天已有别的学校在用，换一条')
 if content_usage.claim_text(text,circle,uid,now,allow_history=manual_request is not None)!='ok' and not force:
  material_store.release(con,circle,uid);con.commit()
  raise ValueError('与今天已发的其他学校内容太像，换一条')
 # 不再有「发布前审核」这一步：自动发帖生成后直接排期。
 # hold=True 只给素材库的「立即发送」用，它自己接管排期和投递。
 try:
  import content_guard_b2
  _night_meta=content_guard_b2.night_metadata(planned_at or now) if kind=='anonymous' else {}
  data={'material_source':str(source['id']),'source_type':source.get('source_type'),'review_required':True if hold else False,'content':text,'board':board,'board_name':next(b['boardName'] for b in boards if str(b['boardId'])==board),'reason':prepared['reason'],'match_reason':match_reason,'selection_model':match_meta.get('model'),'selection_usage':match_meta.get('usage'),'rule_version':'source-default-v3','time_bucket':bucket,'topic_tag':content_guard_b2.topic_tag(text),'moment':moment,'persona':persona[0],'interests':persona[1],'edit_mode':prepared['edit_mode'],'source_anonymous':source.get('source_anonymous'),'images':source.get('images',[]),'images_reviewed':bool(source.get('image_analysis')),'images_dropped':dropped,'topic_sources':[{'id':source['id'],'content':source.get('content',''),'url':source.get('url',''),'source_circle':source.get('source_circle','')}],'evidence':[],**({'review_ok_at':_reviewed_at,'review_ok_digest':__import__('hashlib').sha256(text.encode()).hexdigest(),'review_ok_rule_version':'2026-12-03-v2','review_ok_context':_approval_context} if _reviewed_at else {}),**_night_meta,**meta}
  if force:data['force_send']=True
  now=int(time.time());slot=con.execute('SELECT COALESCE(max(slot),-1)+1 FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind=?',(circle,actor,today,kind)).fetchone()[0]
  if explicit_actor is not None:data['explicit_actor']=True
  if planned_at:data['planned_slot']=int(planned_at)
  data['planned_at']=int(planned_at or now);data['kind']=kind
  if planned_at and source_id is None and not hold:data['auto_schedule']=True
  if manual_request is not None:
   import manual_schedule
   if not manual_schedule.lock_waiting(con,circle,manual_request,kind,str(source['id'])):
    raise ValueError('这条素材的排期已变更，请刷新')
   data['manual_schedule_id']=manual_request
   if confirmed_time_reason:
    data['manual_time_confirmation']={'reason':confirmed_time_reason,'slot':int(planned_at),'digest':hashlib.sha256(text.encode()).hexdigest()}
   data['selected_comments']=json.loads(con.execute(
    'SELECT selected_comments FROM manual_material_schedule WHERE circle=? AND id=?',
    (circle,manual_request)).fetchone()[0])
  material_store.claim(con,circle,str(source['id']),uid)
  con.execute('INSERT INTO posting_queue VALUES(?,?,?,?,?,?,?,?,?,?)',(uid,circle,task_id,actor,today,kind,json.dumps(data,ensure_ascii=False),'pending_review',now,slot))
 except Exception:
  # 指纹已经提交过，失败时要把指纹和跨校占位一起撤掉并落库，不然这条素材会被自己挡住。
  material_store.release(con,circle,uid);con.commit()
  raise
 if not data['review_required']:
  import publication_queue
  try:
   scheduled=publication_queue.schedule(con,circle,uid,now=now,planned_at=planned_at,replace_job=replace_job)
  except Exception:
   if manual_request is not None:
    con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
    material_store.release(con,circle,uid)
   raise
  if scheduled['state']!='scheduled':
   return scheduled

 con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',now,json.dumps({'action':'生成发帖','actor_id':actor,'content':text,'board':data['board_name'],'result':'pending_review' if data['review_required'] else 'scheduled','kind':kind,'reason':data['reason'],'model':meta.get('model',''),'job':uid,'topic_sources':data['topic_sources']},ensure_ascii=False)))
 con.commit()
 if replace_job is not None:
  try:content_usage.release(replace_job)
  except Exception:pass
 return {'id':uid,'state':'pending_review' if data['review_required'] else 'scheduled'}


def handle(session,con,circle,body,key_path):
 import publication_queue
 return publication_queue.handle(session,con,circle,body,key_path)

def default_draft_tick(session,con,circle,key_path,now=None):
 import publication_queue
 return publication_queue.tick(session,con,circle,key_path,now=now)
