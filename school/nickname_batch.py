"""Previewed filler-only nickname updates. Retry confirmed collisions only."""
import datetime,json,secrets,threading,time,itertools,re
from zoneinfo import ZoneInfo
import actor_preferences,anonymous_identity,persona_custom,nickname_pool
TZ=ZoneInfo('Asia/Shanghai')
PILOT = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
RUN=threading.Lock()
SUFFIXES=('A','B','C','1','2','3')
DAILY_SUFFIX_LIMIT=3
MAX_ATTEMPTS=4+4*len(SUFFIXES)
AUTO_DAILY_ATTEMPTS=4
def day():return datetime.datetime.now(TZ).date().isoformat()
def schema(c):
 c.execute("""CREATE TABLE IF NOT EXISTS nickname_batch_attempts(
 circle TEXT,actor TEXT,day TEXT,plan TEXT,before TEXT,proposed TEXT,after TEXT DEFAULT '',
 state TEXT,attempted INTEGER DEFAULT 0,tries INTEGER DEFAULT 0,detail TEXT DEFAULT '',updated INTEGER,
 PRIMARY KEY(circle,actor,day))""")
 c.execute("""CREATE TABLE IF NOT EXISTS nickname_suffix_reservations(
 circle TEXT,day TEXT,actor TEXT,suffix TEXT,created INTEGER,
 PRIMARY KEY(circle,day,actor),UNIQUE(circle,day,suffix))""")
def auto_attempt_history(c,circle,actor,day):
 c.execute("""CREATE TABLE IF NOT EXISTS auto_nickname_attempts(
 circle TEXT,actor TEXT,day TEXT,candidate TEXT,
 PRIMARY KEY(circle,actor,day,candidate))""")
 since=(datetime.date.fromisoformat(day)-datetime.timedelta(days=7)).isoformat()
 rows=c.execute("""SELECT day,candidate FROM auto_nickname_attempts
 WHERE circle=? AND actor=? AND day>=?""",(circle,actor,since)).fetchall()
 return sum(d==day for d,_ in rows),{candidate for _,candidate in rows}

def saved(c,circle):
 row=c.execute("SELECT value FROM settings WHERE circle=? AND scope='nickname_batch_plan'",(circle,)).fetchone()
 return json.loads(row[0]) if row else {}
def save(c,circle,p):c.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'nickname_batch_plan',json.dumps(p,ensure_ascii=False)))
def success_today(c,circle,actor):
 """只认已经回读确认的昵称；unknown/applying 不算成功。"""
 schema(c)
 row=c.execute('SELECT state FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=?',(circle,actor,day())).fetchone()
 if row and str(row[0] or '')=='verified':return True
 if c.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
  row=c.execute("SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field='nickname'",(circle,actor,day())).fetchone()
  if row and str(row[0] or '')=='verified':return True
 return False


def used_today(c,circle,actor):
 """成功才算占用当天额度；平台拒绝/重名失败不占，下一次换名字重试。"""
 schema(c)
 row=c.execute('SELECT attempted,state FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=?',(circle,actor,day())).fetchone()
 if row and row[0]:
  state=str(row[1] or '')
  if state in ('verified','applying','unknown'):return True
  # rejected / skipped 不是成功：允许换一个名字再试。
 if c.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
  row=c.execute("SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field='nickname'",(circle,actor,day())).fetchone()
  if row and str(row[0] or '') in ('verified','pending','applying','unknown'):return True
 return False
def name(excluded=(),avoid=()):
 excluded={name_key(v) for v in excluded}
 for _ in range(25):
  base=nickname_pool.choose(excluded,avoid=[v for v in avoid if v])[1]
  base=re.sub(r'[0-9]+$','',base).strip()
  if name_key(base) not in excluded:return base
 raise ValueError('未选到不重复的昵称')
def variants(base, allow_suffix=False, other_bases=()):
 values=[base]
 if allow_suffix:
  suffixes=list(SUFFIXES);secrets.SystemRandom().shuffle(suffixes)
  values.extend(v[:12-len(s)]+s for v,s in itertools.product((base,*other_bases),suffixes))
 return list(dict.fromkeys(x for x in values if persona_custom.valid_nick(x)))

def reserve_suffix(c,circle,actor,day,suffix):
 schema(c)
 if suffix not in SUFFIXES:return False
 if c.execute('SELECT count(*) FROM nickname_suffix_reservations WHERE circle=? AND day=?',(circle,day)).fetchone()[0]>=DAILY_SUFFIX_LIMIT:return False
 if c.execute('SELECT 1 FROM nickname_suffix_reservations WHERE circle=? AND day=? AND suffix=?',(circle,day,suffix)).fetchone():return False
 try:
  c.execute('INSERT INTO nickname_suffix_reservations(circle,day,actor,suffix,created) VALUES(?,?,?,?,?)',(circle,day,str(actor),suffix,int(time.time())))
  c.commit();return True
 except Exception:
  c.rollback();return False

def release_suffix(c,circle,actor,day):
 c.execute('DELETE FROM nickname_suffix_reservations WHERE circle=? AND day=? AND actor=?',(circle,day,str(actor)))
 c.commit()
def name_key(value):
 return str(value or '').strip().casefold()
def collision(r):
 msg=str(r.get('desc') or r.get('message') or r.get('msg') or '')
 return persona_custom.duplicate(r) or any(x in msg for x in ('昵称已使用','昵称被占用','昵称已经存在','昵称已经被使用','昵称已有人使用'))
def describe(c,circle,p=None):
 schema(c);p=p or saved(c,circle)
 rows={r[0]:dict(zip(('state','after','tries','detail'),r[1:])) for r in c.execute('SELECT actor,state,after,tries,detail FROM nickname_batch_attempts WHERE circle=? AND plan=?',(circle,p.get('id','')))}
 items=[dict(u,**rows.get(u['actor'],{'state':'preview','after':'','tries':0,'detail':''})) for u in p.get('items',[])]
 return {k:v for k,v in dict(p,items=items,running=RUN.locked()).items() if k!='admin'}
def preview(session,c,circle):
 schema(c)
 if RUN.locked():raise ValueError('上一批昵称正在处理')
 protected=actor_preferences.long_term(c,circle);rows=anonymous_identity.users(session,circle)
 current={str(u.get('userName') or '') for u in rows};existing=set(current);items=[];skip_long=0;skip_day=0
 history_row=c.execute("SELECT value FROM settings WHERE circle=? AND scope='nickname_preview_history'",(circle,)).fetchone()
 history=json.loads(history_row[0]) if history_row else {}
 recent=list(history.get('names',[]));previous=history.get('styles',{})
 old=saved(c,circle)
 existing.update(recent)
 existing.update(u.get('proposed','') for u in old.get('items',[]))
 old_by_actor={u['actor']:u.get('proposed','') for u in old.get('items',[])}
 counts={style:0 for style in nickname_pool.data()}
 for u in rows:
  actor=str(u.get('userId') or '')
  if not actor.isdigit() or actor==str(session.uid):continue
  if actor in protected:skip_long+=1;continue
  if used_today(c,circle,actor):skip_day+=1;continue
  eligible_styles=[style for style in counts if style!=previous.get(actor)]
  floor=min(counts[style] for style in eligible_styles)
  style=secrets.choice([style for style in eligible_styles if counts[style]==floor])
  style,proposed=nickname_pool.choose(existing,style,[*current,old_by_actor.get(actor,''),*(x['proposed'] for x in items)])
  existing.add(proposed);counts[style]+=1
  items.append({'actor':actor,'before':str(u.get('userName') or ''),'proposed':proposed,'style':style})
 if not items:raise ValueError('暂无可更换账号，长期人设及今日已尝试修改的账号会跳过')
 p={'version':nickname_pool.SCHEDULE_VERSION,'id':secrets.token_hex(16),'created':int(time.time()),'day':day(),'admin':str(session.uid),'state':'preview','items':items,'skip_long':skip_long,'skip_day':skip_day}
 recent.extend(u['proposed'] for u in items)
 c.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'nickname_preview_history',json.dumps({'names':recent[-2000:],'styles':{u['actor']:u['style'] for u in items}},ensure_ascii=False)))
 save(c,circle,p);return describe(c,circle,p)
def record(c,circle,p,u,state,detail,after=''):
 if state=='verified' and str(p['id']).startswith('auto'):
  import persona_lock
  persona_lock.reset(c,circle,u['actor'],int(time.time()))
 c.execute('UPDATE nickname_batch_attempts SET state=?,detail=?,after=?,updated=? WHERE circle=? AND actor=? AND day=? AND plan=?',
 (state,detail[:180],after,int(time.time()),circle,u['actor'],p['day'],p['id']))
 c.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',int(time.time()),json.dumps({'action':'批量更换昵称','actor':u['actor'],'before':u['before'],'after':after,'result':state,'reason':detail[:180],'plan':p['id']},ensure_ascii=False)))
 c.commit()
def eligible(session,c,circle,p,u,check):
 now=datetime.datetime.now(TZ)
 if day()!=p['day'] or now.hour==23 and now.minute==59:return '临近日期切换，请重新预览'
 if not check() or str(session.uid)!=p['admin']:return '授权或服务状态已变化'
 if u['actor']==str(session.uid):return '管理员不参与'
 if u['actor'] in actor_preferences.long_term(c,circle):return '已勾选长期人设'
 rows=anonymous_identity.users(session,circle)
 actual=next((x for x in rows if str(x.get('userId'))==u['actor']),None)
 if not actual:return '不属于本圈填充账号'
 if str(actual.get('userName') or '')!=u['before']:return '昵称已变化，请同步后重新预览'
 return ''
def apply_one(session,c,circle,p,u,check):
 auto=str(p['id']).startswith('auto')
 today,tried_before=auto_attempt_history(c,circle,u['actor'],p['day']) if auto else (0,set())
 budget=max(0,AUTO_DAILY_ATTEMPTS-today) if auto else MAX_ATTEMPTS
 if auto and not budget:
  record(c,circle,p,u,'skipped','今日自动改名已达上限，明天再试')
  return
 reason=eligible(session,c,circle,p,u,check)
 if reason:record(c,circle,p,u,'skipped',reason);return
 got=c.execute("UPDATE nickname_batch_attempts SET attempted=1,state='applying',updated=? WHERE circle=? AND actor=? AND day=? AND plan=? AND state='queued' AND attempted=0",(int(time.time()),circle,u['actor'],p['day'],p['id'])).rowcount;c.commit()
 if not got:return
 # Shared field ledger prevents the old customization endpoint from resubmitting today.
 c.execute("CREATE TABLE IF NOT EXISTS profile_custom_attempts(circle TEXT,actor TEXT,day TEXT,field TEXT,state TEXT,PRIMARY KEY(circle,actor,day,field))")
 ledger=c.execute("SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field='nickname'",(circle,u['actor'],p['day'])).fetchone()
 if ledger:
  if str(ledger[0] or '')!='rejected':record(c,circle,p,u,'skipped','今日昵称已尝试修改');return
  c.execute("UPDATE profile_custom_attempts SET state='pending' WHERE circle=? AND actor=? AND day=? AND field='nickname'",(circle,u['actor'],p['day']))
 else:
  got=c.execute("INSERT OR IGNORE INTO profile_custom_attempts VALUES(?,?,?,'nickname','pending')",(circle,u['actor'],p['day'])).rowcount
  if not got:record(c,circle,p,u,'skipped','今日昵称已尝试修改');return
 c.commit()
 bases=[u['proposed']];tried=set(tried_before);total=0;rejects=0;last_reject=''
 occupied={str(x.get('userName') or '') for x in anonymous_identity.users(session,circle) if str(x.get('userId'))!=u['actor']}
 reserved={x['proposed'] for x in (p.get('items') or [u]) if x['actor']!=u['actor']}
 avoid=occupied|reserved
 occupied_keys={name_key(x) for x in avoid}
 if re.search(r'\d$', bases[0].strip()):
  bases[0]=name(occupied|{u['before'],bases[0]},avoid=avoid|set(bases))
 while len(bases)<=4:
  base=bases[-1]
  for candidate in variants(base,not auto and len(bases)==4,bases[:-1]):
   if name_key(candidate) in tried or name_key(candidate) in occupied_keys or nickname_pool.conflicts(candidate,avoid):continue
   if total>=budget:break
   suffix=''
   if len(bases)==4 and candidate[-1] in SUFFIXES and candidate[:-1] in bases:
    suffix=candidate[-1]
    if not reserve_suffix(c,circle,u['actor'],p['day'],suffix):continue
   reason=eligible(session,c,circle,p,u,check)
   if reason:
    if suffix:release_suffix(c,circle,u['actor'],p['day'])
    record(c,circle,p,u,'skipped',reason);return
   if auto:
    claimed=c.execute("INSERT OR IGNORE INTO auto_nickname_attempts SELECT ?,?,?,? WHERE (SELECT COUNT(*) FROM auto_nickname_attempts WHERE circle=? AND actor=? AND day=?) < ?",
                      (circle,u['actor'],p['day'],name_key(candidate),circle,u['actor'],p['day'],AUTO_DAILY_ATTEMPTS)).rowcount
    if not claimed:continue
   tried.add(name_key(candidate));total+=1
   c.execute('UPDATE nickname_batch_attempts SET tries=?,proposed=?,updated=? WHERE circle=? AND actor=? AND day=?',(total,candidate,int(time.time()),circle,u['actor'],p['day']));c.commit()
   try:
    res=session.core('/circle/bump/user/update/v20',{'circle_id':circle,'bump_user_id':u['actor'],'user_name':candidate,'banned_word':1},post=True)
   except Exception:record(c,circle,p,u,'unknown','提交结果待核对，不会自动重复提交');return
   if not isinstance(res,dict):record(c,circle,p,u,'unknown','平台回包无法识别，不会自动重复提交');return
   if res.get('status')==100000:
    try:
     actual=next((x for x in anonymous_identity.users(session,circle) if str(x.get('userId'))==u['actor']),{})
     after=str(actual.get('userName') or '')
    except Exception:after=''
    state='verified' if after==candidate else 'unknown'
    c.execute("UPDATE profile_custom_attempts SET state=? WHERE circle=? AND actor=? AND day=? AND field='nickname'",(state,circle,u['actor'],p['day']))
    record(c,circle,p,u,state,'昵称已更新' if state=='verified' else '平台已接收，回读待核对；不会重复提交',after);return
   if suffix:release_suffix(c,circle,u['actor'],p['day'])
   if not collision(res):
    rejects+=1
    last_reject=str(res.get('desc') or res.get('message') or res.get('status'))[:120]
    break
   time.sleep(.8)
  if rejects or len(bases)==4 or total>=budget:break
  try:bases.append(name(set(bases)|tried|occupied,avoid=avoid|set(bases)))
  except ValueError:break
 c.execute("UPDATE profile_custom_attempts SET state='rejected' WHERE circle=? AND actor=? AND day=? AND field='nickname'",(circle,u['actor'],p['day']))
 if auto and total>=budget and not last_reject:
  detail='本周期自动改名尝试已达上限，下个周期再试'
 elif last_reject:detail='平台未接受：'+last_reject
 elif total:detail='本轮提交的候选均被平台判重'
 else:detail='本地没有符合去重规则的候选，未提交平台'
 record(c,circle,p,u,'rejected',detail)
def start(session,c,circle,token,connect,check):
 schema(c);p=saved(c,circle)
 if not p or token!=p.get('id') or p.get('state')!='preview' or p.get('version')!=nickname_pool.SCHEDULE_VERSION:raise ValueError('预览已失效，请重新预览')
 if day()!=p.get('day') or time.time()-p['created']>900 or str(session.uid)!=p['admin']:raise ValueError('预览已过期或授权已变化')
 if not RUN.acquire(False):raise ValueError('已有昵称批次正在处理')
 try:
  if not check():raise ValueError('当前无法执行此操作')
  for u in p['items']:
   if used_today(c,circle,u['actor']):raise ValueError('今日修改状态已变化，请重新预览')
  for u in p['items']:c.execute("INSERT OR REPLACE INTO nickname_batch_attempts(circle,actor,day,plan,before,proposed,state,updated) VALUES(?,?,?,?,?,?,'queued',?)",(circle,u['actor'],p['day'],p['id'],u['before'],u['proposed'],int(time.time())))
  p['state']='started';save(c,circle,p);c.commit()
  def run():
   try:
    for u in p['items']:
     try:
      with connect() as db:apply_one(session,db,circle,p,u,check)
     except Exception:
      with connect() as db:
       row=db.execute('SELECT attempted FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=?',(circle,u['actor'],p['day'])).fetchone()
       record(db,circle,p,u,'unknown' if row and row[0] else 'skipped','暂未完成，请同步账号核对')
   finally:RUN.release()
  threading.Thread(target=run,daemon=True,name='nickname-only-batch').start()
 except Exception:RUN.release();raise
 return {'started':True,'id':p['id']}
def status(c,circle):
 schema(c)
 if not RUN.locked():c.execute("UPDATE nickname_batch_attempts SET state=CASE WHEN attempted=1 THEN 'unknown' ELSE 'skipped' END,detail='批次已中断，请同步账号核对' WHERE circle=? AND state IN ('queued','applying')",(circle,))
 return describe(c,circle)
