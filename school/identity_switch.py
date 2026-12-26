"""Combined preview/confirmation, reusing avatar/nickname daily ledgers."""
import json,secrets,threading,time,re
import avatar_batch as av
import nickname_batch as nk
import anonymous_identity,actor_preferences
PILOT = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
RUN=threading.Lock()
def saved(c,circle):
 row=c.execute("SELECT value FROM settings WHERE circle=? AND scope='identity_switch_plan'",(circle,)).fetchone()
 return json.loads(row[0]) if row else {}
def save(c,circle,p):c.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'identity_switch_plan',json.dumps(p,ensure_ascii=False)))
def subplans(p):
 common={k:p[k] for k in ('id','created','day','admin','state')}
 a=dict(common,items=[{'actor':u['actor'],'name':u['name'],'before':u['before'],'code':u['code']} for u in p['items']])
 n=dict(common,items=[{'actor':u['actor'],'before':u['name'],'proposed':u['proposed'],'style':u.get('style','')} for u in p['items']])
 return a,n
def fields(u):return tuple(u.get('fields',('nickname','avatar')))
def retryable(state,detail,attempted):
 if state=='skipped':return not attempted
 if state!='rejected':return False
 if re.search(r'每日|当日|今天|次数|一天|频繁|稍后再|24小时|too many|rate.?limit|daily.?limit',str(detail),re.I):return False
 if '上限' in str(detail) and not re.search(r'大小|字节|尺寸|长度|字符',str(detail)):return False
 message=str(detail).split('：')[-1].strip()
 return bool(re.search(r'[\u4e00-\u9fff]',message))
def combine(avatar,nickname):
 if avatar in ('verified','kept') and nickname in ('verified','kept'):return 'verified'
 if any(x in ('queued','applying') for x in (avatar,nickname)):return 'running'
 if any(x in ('verified','kept') for x in (avatar,nickname)):return 'partial'
 if 'unknown' in (avatar,nickname):return 'unknown'
 if avatar=='preview' and nickname=='preview':return 'preview'
 return 'skipped' if avatar=='skipped' and nickname=='skipped' else 'rejected'
def describe(c,circle,p=None):
 av.schema(c);nk.schema(c);p=p or saved(c,circle);items=[]
 ar={r[0]:r[1:] for r in c.execute('SELECT actor,state,detail,after,attempted FROM avatar_batch_attempts WHERE circle=? AND plan=?',(circle,p.get('id','')))}
 nr={r[0]:r[1:] for r in c.execute('SELECT actor,state,detail,after,tries,attempted FROM nickname_batch_attempts WHERE circle=? AND plan=?',(circle,p.get('id','')))}
 images=av.pool()
 for u in p.get('items',[]):
  x=dict(u);a=ar.get(u['actor'],('preview','','',0));n=nr.get(u['actor'],('preview','','',0,0))
  if 'avatar' not in fields(u):a=('kept','未改头像',u['before'],0)
  if 'nickname' not in fields(u):n=('kept','未改昵称',u['name'],0,0)
  x.update(avatar_state=a[0],avatar_detail=a[1],avatar_after=a[2],nickname_state=n[0],nickname_detail=n[1],nickname_after=n[2],tries=n[3],state=combine(a[0],n[0]),retry_avatar=retryable(a[0],a[1],a[3]),retry_nickname=retryable(n[0],n[1],n[4]),image=av.preview_image(u['code']) if u['code'] in images else '')
  items.append(x)
 return {k:v for k,v in dict(p,items=items,running=RUN.locked(),busy=RUN.locked() or av.RUN.locked() or nk.RUN.locked()).items() if k!='admin'}
def preview(session,c,circle):
 if RUN.locked() or av.RUN.locked() or nk.RUN.locked():raise ValueError('正在切换，请先查看记录')
 a=av.preview(session,c,circle);n=nk.preview(session,c,circle)
 amap={u['actor']:u for u in a['items']};nmap={u['actor']:u for u in n['items']}
 ids=[u['actor'] for u in a['items'] if u['actor'] in nmap]
 if not ids:raise ValueError('没有同时可更换头像和昵称的账号；长期人设及今日已尝试的账号会跳过')
 items=[dict(amap[uid],proposed=nmap[uid]['proposed'],style=nmap[uid].get('style','')) for uid in ids]
 # Discard UI-only fields from avatar describe.
 for u in items:
  for key in ('image','state','detail'):u.pop(key,None)
 users=anonymous_identity.users(session,circle);protected=actor_preferences.long_term(c,circle)
 eligible=[str(u.get('userId')) for u in users if str(u.get('userId') or '').isdigit() and str(u.get('userId'))!=str(session.uid)]
 p={'id':secrets.token_hex(16),'created':int(time.time()),'day':nk.day(),'admin':str(session.uid),'state':'preview','items':items,'skip_long':sum(x in protected for x in eligible),'skip_day':sum(x not in protected and x not in ids for x in eligible)}
 save(c,circle,p);return describe(c,circle,p)
def preflight(session,c,circle,p,u,check,users=None,images=None):
 now=nk.datetime.datetime.now(nk.TZ)
 if nk.day()!=p['day'] or now.hour==23 and now.minute==59:return '临近日期切换，请重新预览'
 if not check() or str(session.uid)!=p['admin']:return '授权或服务状态已变化'
 if u['actor']==str(session.uid):return '管理员不参与'
 if u['actor'] in actor_preferences.long_term(c,circle):return '已勾选长期人设'
 rows=anonymous_identity.users(session,circle) if users is None else users
 current=next((x for x in rows if str(x.get('userId'))==u['actor']),None)
 if not current:return '不属于本圈填充账号'
 if 'nickname' in fields(u) and str(current.get('userName') or '')!=u['name']:return '昵称已变化，请同步后重新预览'
 if 'avatar' in fields(u) and str(current.get('avatar') or '')!=u['before']:return '头像已变化，请同步后重新预览'
 path=(av.pool() if images is None else images).get(u['code'])
 if 'avatar' in fields(u) and (not path or not 0<path.stat().st_size<=8000):return '所选头像不可用，请重新预览'
 return ''
def outcome(c,circle,p,u):
 a=c.execute('SELECT state,detail,after FROM avatar_batch_attempts WHERE circle=? AND actor=? AND day=? AND plan=?',(circle,u['actor'],p['day'],p['id'])).fetchone() if 'avatar' in fields(u) else ('kept','未改头像',u['before'])
 n=c.execute('SELECT state,detail,after FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=? AND plan=?',(circle,u['actor'],p['day'],p['id'])).fetchone() if 'nickname' in fields(u) else ('kept','未改昵称',u['name'])
 return a,n
def audit(c,circle,p,u):
 a,n=outcome(c,circle,p,u)
 if a and n:
  detail={'action':'切换人设','actor':u['actor'],'plan':p['id'],'day':p['day'],'fields':list(fields(u)),'result':combine(a[0],n[0]),'avatar':{'state':a[0],'target':u['code'],'before':u['before'],'after':a[2],'detail':a[1]},'nickname':{'state':n[0],'target':u['proposed'],'before':u['name'],'after':n[2],'detail':n[1]}}
  c.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',int(time.time()),json.dumps(detail,ensure_ascii=False)));c.commit()
def retry_preview(session,c,circle,actor,field,old_plan):
 if field not in ('avatar','nickname') or not str(actor).isdigit():raise ValueError('请选择要补换的一项')
 if RUN.locked() or av.RUN.locked() or nk.RUN.locked():raise ValueError('已有切换任务正在处理')
 table='avatar_batch_attempts' if field=='avatar' else 'nickname_batch_attempts'
 av.schema(c);nk.schema(c)
 target_col='code' if field=='avatar' else 'proposed'
 row=c.execute('SELECT state,detail,attempted,day,plan,'+target_col+',before FROM '+table+' WHERE circle=? AND actor=? ORDER BY day DESC LIMIT 1',(circle,str(actor))).fetchone()
 if not row or row[4]!=old_plan:raise ValueError('记录已更新，请刷新后重试')
 if row[3]!=nk.day():raise ValueError('已进入新的一天，请从切换人设重新预览')
 if not retryable(row[0],row[1],row[2]):raise ValueError('该项已成功、达到平台限制或结果不确定，不能直接补换')
 # Normal preview supplies the unused field's history/style rules; the failed field
 # is allowed only after exact ledger-state validation at confirmation.
 users=anonymous_identity.users(session,circle)
 user=next((x for x in users if str(x.get('userId'))==str(actor)),None)
 if not user or str(actor)==str(session.uid):raise ValueError('只能补换本圈填充账号')
 if str(actor) in actor_preferences.long_term(c,circle):raise ValueError('长期人设账号不参与')
 current_name=str(user.get('userName') or '');before=str(user.get('avatar') or '')
 if field=='nickname' and current_name!=row[6] or field=='avatar' and before!=row[6]:raise ValueError('平台资料已经变化，请先同步核对，避免重复修改')
 code=''
 if field=='avatar':
  images=av.pool();used,current,previous=av.history(c,circle)
  choices=[k for k in images if k not in previous and k!=current.get(str(actor))]
  if not choices:raise ValueError('暂无可更换头像，请补充头像库')
  secrets.SystemRandom().shuffle(choices);choices.sort(key=lambda k:used.get(k,0));code=choices[0]
 proposed=nk.name({str(x.get('userName') or '') for x in users}|{str(row[5])}) if field=='nickname' else current_name
 p={'id':secrets.token_hex(16),'created':int(time.time()),'day':nk.day(),'admin':str(session.uid),'state':'preview','items':[{'actor':str(actor),'name':current_name,'before':before,'code':code,'proposed':proposed,'fields':[field],'retry_from':{'plan':old_plan,'state':row[0],'attempted':row[2],'field':field}}],'skip_long':0,'skip_day':0,'single_retry':True}
 save(c,circle,p);return describe(c,circle,p)
def start(session,c,circle,token,connect,check):
 av.schema(c);nk.schema(c);p=saved(c,circle)
 if not p or p.get('id')!=token or p.get('state')!='preview':raise ValueError('预览已失效，请重新预览')
 if p.get('day')!=nk.day() or time.time()-p['created']>900 or str(session.uid)!=p['admin']:raise ValueError('预览已过期或授权已变化')
 acquired=[]
 try:
  for lock in (RUN,av.RUN,nk.RUN):
   if not lock.acquire(False):raise ValueError('已有切换任务正在处理')
   acquired.append(lock)
  if not check():raise ValueError('当前无法执行此操作')
  users=anonymous_identity.users(session,circle);images=av.pool()
  for u in p['items']:
   retry=u.get('retry_from')
   if retry:
    table='avatar_batch_attempts' if retry['field']=='avatar' else 'nickname_batch_attempts'
    row=c.execute('SELECT state,detail,attempted,plan FROM '+table+' WHERE circle=? AND actor=? AND day=?',(circle,u['actor'],p['day'])).fetchone()
    if not row or (row[0],row[2],row[3])!=(retry['state'],retry['attempted'],retry['plan']) or not retryable(row[0],row[1],row[2]):raise ValueError('失败记录已更新或不能补换，请刷新')
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
     r=c.execute('SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field=?',(circle,u['actor'],p['day'],retry['field'])).fetchone()
     if r and r[0] not in ('rejected',):raise ValueError('当天修改结果待核对，不能补换')
   elif av.used_today(c,circle,u['actor']) or nk.used_today(c,circle,u['actor']):raise ValueError('今日修改状态已变化，请重新预览')
   reason=preflight(session,c,circle,p,u,check,users,images)
   if reason:raise ValueError(reason)
  for u in p['items']:
   if u.get('retry_from') and c.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
    c.execute("DELETE FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field=? AND state='rejected'",(circle,u['actor'],p['day'],u['retry_from']['field']))
   if 'avatar' in fields(u):c.execute("INSERT OR REPLACE INTO avatar_batch_attempts(circle,actor,day,plan,code,before,state,attempted,updated) VALUES(?,?,?,?,?,?,'queued',0,?)",(circle,u['actor'],p['day'],p['id'],u['code'],u['before'],int(time.time())))
   if 'nickname' in fields(u):c.execute("INSERT OR REPLACE INTO nickname_batch_attempts(circle,actor,day,plan,before,proposed,state,attempted,updated) VALUES(?,?,?,?,?,?,'queued',0,?)",(circle,u['actor'],p['day'],p['id'],u['name'],u['proposed'],int(time.time())))
  p['state']='started';save(c,circle,p);a,n=subplans(p);c.commit()
  def run():
   try:
    for u,au,nu in zip(p['items'],a['items'],n['items']):
     try:
      with connect() as db:
       reason=preflight(session,db,circle,p,u,check)
       if reason:
        if 'nickname' in fields(u):nk.record(db,circle,n,nu,'skipped',reason)
        if 'avatar' in fields(u):av.record(db,circle,a,au,'skipped',reason);db.commit()
       else:
        if 'nickname' in fields(u):nk.apply_one(session,db,circle,n,nu,check)
        if 'avatar' in fields(u):
         state=db.execute('SELECT state FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=? AND plan=?',(circle,u['actor'],p['day'],p['id'])).fetchone() if 'nickname' in fields(u) else ('verified',)
         if state and state[0]=='verified':av.apply_one(session,db,circle,a,au,check)
         else:av.record(db,circle,a,au,'skipped','昵称未完成，未更换头像');db.commit()
       audit(db,circle,p,u)
     except Exception:
      with connect() as db:
       for module,table,plan,item,field in [(nk,'nickname_batch_attempts',n,nu,'nickname'),(av,'avatar_batch_attempts',a,au,'avatar')]:
        if field not in fields(u):continue
        row=db.execute('SELECT state,attempted FROM '+table+' WHERE circle=? AND actor=? AND day=? AND plan=?',(circle,u['actor'],p['day'],p['id'])).fetchone()
        if row and row[0] in ('queued','applying'):module.record(db,circle,plan,item,'unknown' if row[1] else 'skipped','暂未完成，请同步账号核对');db.commit()
       audit(db,circle,p,u)
   finally:
    for lock in reversed(acquired):lock.release()
  threading.Thread(target=run,daemon=True,name='identity-switch-batch').start()
 except Exception:
  for lock in reversed(acquired):lock.release()
  raise
 return {'started':True,'id':p['id']}
def status(c,circle):
 if not RUN.locked():
  av.status(c,circle);nk.status(c,circle)
 return describe(c,circle)
def records(c,circle):
 status(c,circle)
 # Existing standalone records remain readable; no history is deleted by UI merge.
 merged={}
 for table,kind,cols in [('avatar_batch_attempts','avatar','code'),('nickname_batch_attempts','nickname','proposed')]:
  for actor,day,plan,before,after,state,detail,updated,target,attempted in c.execute('SELECT actor,day,plan,before,after,state,detail,updated,'+cols+',attempted FROM '+table+' WHERE circle=? ORDER BY updated DESC LIMIT 200',(circle,)):
   key=(actor,day,plan);item=merged.setdefault(key,{'actor':actor,'day':day,'plan':plan,'updated':updated})
   item.update(updated=max(item['updated'],updated));item[kind]={'before':before,'after':after,'state':state,'detail':detail,'target':target,'retry':retryable(state,detail,attempted)}
 for at,raw in c.execute("SELECT at,detail FROM events WHERE circle=? AND category='configuration' AND json_valid(detail) AND json_extract(detail,'$.action')='切换人设' ORDER BY at DESC LIMIT 100",(circle,)):
  d=json.loads(raw);key=(d.get('actor'),d.get('day'),d.get('plan'))
  if key not in merged:merged[key]={'actor':d.get('actor'),'day':d.get('day'),'plan':d.get('plan'),'updated':at,'avatar':dict(d.get('avatar',{}),retry=False),'nickname':dict(d.get('nickname',{}),retry=False)}
 items=sorted(merged.values(),key=lambda x:x['updated'],reverse=True)[:100]
 return {'items':items,'running':RUN.locked()}
