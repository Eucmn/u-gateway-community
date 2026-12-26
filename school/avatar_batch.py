"""Manual, previewed avatar-only batches. Never changes administrator/name/persona."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import base64,datetime,json,secrets,sqlite3,threading,time
import io
from functools import lru_cache
from urllib.parse import urlparse
from urllib.request import urlopen
from concurrent.futures import ThreadPoolExecutor
from PIL import Image,ImageOps
from pathlib import Path
from zoneinfo import ZoneInfo
import actor_preferences,anonymous_identity,persona_custom
TZ=ZoneInfo('Asia/Shanghai')
BASE=Path((_data_home() + '/school/assets/avatars'))
RUN=threading.Lock()

def schema(c):
 c.execute("""CREATE TABLE IF NOT EXISTS avatar_batch_attempts(
  circle TEXT,actor TEXT,day TEXT,plan TEXT,code TEXT,before TEXT,after TEXT DEFAULT '',
  state TEXT,attempted INTEGER DEFAULT 0,detail TEXT DEFAULT '',updated INTEGER,
  PRIMARY KEY(circle,actor,day))""")

def day(now=None):return datetime.datetime.fromtimestamp(time.time() if now is None else now,TZ).date().isoformat()

def pool():
 c=sqlite3.connect(('file:' + _data_home() + '/registry/registry.sqlite3?mode=ro'),uri=True,timeout=3)
 try:rows=c.execute("SELECT code,file FROM avatar_pool WHERE state='ok' ORDER BY code").fetchall()
 finally:c.close()
 return {str(code):BASE/'pool'/str(file) for code,file in rows if str(code).isdigit() and str(file)==str(code)+'.jpg' and (BASE/'pool'/str(file)).is_file()}

def preview_image(code):
 try:raw=(BASE/'thumb'/(code+'.jpg')).read_bytes()
 except OSError:raw=pool()[code].read_bytes()
 return 'data:image/jpeg;base64,'+base64.b64encode(raw).decode()

def saved(c,circle):
 r=c.execute("SELECT value FROM settings WHERE circle=? AND scope='avatar_batch_plan'",(circle,)).fetchone()
 return json.loads(r[0]) if r else {}

def save(c,circle,p):
 c.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",(circle,'avatar_batch_plan',json.dumps(p,ensure_ascii=False)))

def history(c,circle):
 used={};current={};previous=set();last_plan=''
 for stamp,raw in c.execute("SELECT at,detail FROM events WHERE circle=? AND category='configuration' AND json_valid(detail) ORDER BY at",(circle,)):
  d=json.loads(raw)
  if not isinstance(d,dict):continue
  if d.get('action')=='更换头像' and d.get('result')=='完成' and d.get('code'):
   code=str(d['code']);used[code]=max(used.get(code,0),int(stamp));current[str(d.get('actor') or d.get('actor_id'))]=code
 for actor,code,plan,stamp in c.execute("SELECT actor,code,plan,updated FROM avatar_batch_attempts WHERE circle=? AND attempted=1 ORDER BY updated",(circle,)):
  used[code]=max(used.get(code,0),int(stamp));current[actor]=code;last_plan=plan
 if last_plan:previous={r[0] for r in c.execute("SELECT code FROM avatar_batch_attempts WHERE circle=? AND plan=? AND attempted=1",(circle,last_plan))}
 return used,current,previous

def image_signature(raw):
 with Image.open(io.BytesIO(raw)) as img:
  rgba=ImageOps.exif_transpose(img).convert('RGBA')
  flat=Image.new('RGB',rgba.size,'white')
  flat.paste(rgba,mask=rgba.getchannel('A'))
  pix=ImageOps.fit(flat,(16,16),Image.LANCZOS)
  g=list(pix.convert('L').resize((9,8),Image.LANCZOS).getdata())
 diff=sum((g[y*9+x]>g[y*9+x+1])<<(y*8+x) for y in range(8) for x in range(8))
 return diff,pix.tobytes()

def similar_image(a,b):
 return (a[0]^b[0]).bit_count()<=9 and sum(abs(x-y) for x,y in zip(a[1],b[1]))<=8448

@lru_cache(maxsize=2048)
def current_signature(url):
 parsed=urlparse(url)
 if parsed.scheme!='https' or not (parsed.hostname or '').endswith('.cdn.sohucs.com'):
  raise ValueError('无法核实头像图片来源')
 with urlopen(url,timeout=4) as response:
  raw=response.read(3_000_001)
 if len(raw)>3_000_000:raise ValueError('头像超出核验大小')
 return image_signature(raw)

def roster_signatures(users,actor):
 urls={str(user.get('avatar') or '') for user in users if str(user.get('userId'))!=str(actor)}
 urls.discard('')
 with ThreadPoolExecutor(max_workers=6) as executor:
  return list(executor.map(current_signature,urls))

def duplicates_current_image(raw,users,actor):
 image=image_signature(raw)
 return any(similar_image(image,used) for used in roster_signatures(users,actor))

def occupied_codes(c,circle,users,actor):
 schema(c)
 ids={str(u.get('userId') or '') for u in users}-{str(actor)}
 codes=set()
 current={}
 urls={str(u.get('userId') or ''):str(u.get('avatar') or '') for u in users}
 for uid,code,state,after in c.execute("SELECT actor,code,state,after FROM avatar_batch_attempts WHERE circle=? AND state IN ('queued','applying','unknown','verified') ORDER BY updated",(circle,)):
  if uid not in ids or not code:continue
  if state in ('queued','applying','unknown'):
   codes.add(str(code))
  elif after and after==urls.get(uid):
   current[uid]=str(code)
 # Older manual selections may only have an event/attempt mapping.
 _,history_codes,_=history(c,circle)
 codes.update(current.get(uid,history_codes.get(uid,'')) for uid in ids)
 return codes

def available_codes(c,circle,users,actor,images):
 occupied=occupied_codes(c,circle,users,actor)
 recent={str(r[0]) for r in c.execute(
  "SELECT code FROM avatar_batch_attempts WHERE circle=? AND actor=? AND attempted=1 AND state IN ('verified','unknown') ORDER BY updated DESC LIMIT 2",
  (circle,actor))}
 allowed=sorted(set(images)-occupied)
 preferred=[code for code in allowed if code not in recent]
 return preferred or allowed

def used_today(c,circle,actor):
 schema(c)
 r=c.execute("SELECT attempted,state FROM avatar_batch_attempts WHERE circle=? AND actor=? AND day=?",(circle,str(actor),day())).fetchone()
 if r and r[0] and str(r[1] or '') not in ('rejected','skipped'):return True
 start=int(datetime.datetime.combine(datetime.datetime.now(TZ).date(),datetime.time(),TZ).timestamp())
 for raw, in c.execute("SELECT detail FROM events WHERE circle=? AND category='configuration' AND at>=? AND json_valid(detail)",(circle,start)):
  d=json.loads(raw)
  if isinstance(d,dict) and d.get('action')=='更换头像' and str(d.get('actor') or d.get('actor_id'))==str(actor) and d.get('result')=='完成':return True
 if c.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
  row=c.execute("SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field='avatar'",(circle,str(actor),day())).fetchone()
  if row and str(row[0] or '') not in ('rejected','skipped'):return True
 return False

def preview(session,c,circle):
 schema(c)
 if RUN.locked():raise ValueError('上一批头像正在处理，请先查看进度')
 users=anonymous_identity.users(session,circle)
 protected=actor_preferences.long_term(c,circle);targets=[];skip_long=0;skip_day=0
 for u in users:
  actor=str(u.get('userId') or '')
  if not actor.isdigit() or actor==str(session.uid):continue
  if actor in protected:skip_long+=1;continue
  if used_today(c,circle,actor):skip_day+=1;continue
  targets.append({'actor':actor,'name':str(u.get('userName') or ''),'before':str(u.get('avatar') or '')})
 if not targets:raise ValueError('没有可更换的填充账号：长期人设及本周期已尝试修改的账号会跳过')
 images=pool();used,current,previous=history(c,circle)
 current={actor:code for actor,code in current.items() if actor in {str(u.get('userId')) for u in users}}
 excluded=set(current.values())|previous
 available=[k for k in images if k not in excluded]
 if len(available)<len(targets):raise ValueError('可选头像不足，无法保证本批不重复并避开上一批，请先补充头像')
 rng=secrets.SystemRandom();rng.shuffle(available)
 available.sort(key=lambda k:used.get(k,0))
 chosen=available[:len(targets)]
 for user,code in zip(targets,chosen):user['code']=code
 plan={'id':secrets.token_hex(16),'created':int(time.time()),'admin':str(session.uid),'day':day(),'state':'preview','items':targets,'skip_long':skip_long,'skip_day':skip_day,'reused':sum(k in used for k in chosen)}
 save(c,circle,plan)
 return describe(c,circle,plan)

def describe(c,circle,p=None):
 schema(c);p=p or saved(c,circle)
 images=pool()
 rows={r[0]:dict(zip(['state','detail','code'],r[1:])) for r in c.execute("SELECT actor,state,detail,code FROM avatar_batch_attempts WHERE circle=? AND plan=?",(circle,p.get('id','')))}
 items=[]
 for u in p.get('items',[]):
  x=dict(u);x.update(rows.get(u['actor'],{'state':'preview','detail':''}));x['image']=preview_image(x['code']) if x['code'] in images else ''
  items.append(x)
 return {**{k:v for k,v in p.items() if k!='admin'},'items':items,'running':RUN.locked(),'finished':bool(p.get('state')!='preview' and items and all(x['state'] not in ('queued','applying') for x in items))}

def record(c,circle,p,u,state,detail,after=''):
 if state=='verified' and str(p['id']).startswith('auto'):
  import persona_lock
  persona_lock.reset(c,circle,u['actor'],int(time.time()))
 c.execute("UPDATE avatar_batch_attempts SET state=?,detail=?,after=?,updated=? WHERE circle=? AND actor=? AND day=? AND plan=?",
   (state,detail,after,int(time.time()),circle,u['actor'],p['day'],p['id']))
 c.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",(circle,'configuration',int(time.time()),json.dumps(
  {'action':'批量更换头像','actor':u['actor'],'code':u['code'],'result':state,'reason':detail,'plan':p['id']},ensure_ascii=False)))

def apply_one(session,c,circle,p,u,check_access):
 actor=u['actor'];schema(c)
 now=datetime.datetime.now(TZ)
 if day()!=p['day'] or (23*3600+59*60+60-(now.hour*3600+now.minute*60+now.second))<60:
  record(c,circle,p,u,'skipped','临近日期切换，请稍后重新预览');c.commit();return

 if not check_access() or str(session.uid)!=p['admin']:
  record(c,circle,p,u,'skipped','账号授权或服务状态已变化');c.commit();return
 # All three checks happen again immediately before any external mutation.
 users=anonymous_identity.users(session,circle);before=next((x for x in users if str(x.get('userId'))==actor),None)
 if actor==str(session.uid) or not before:
  record(c,circle,p,u,'skipped','不属于本圈填充账号');c.commit();return
 if actor in actor_preferences.long_term(c,circle):
  record(c,circle,p,u,'skipped','已勾选长期人设');c.commit();return
 if str(before.get('avatar') or '')!=u['before']:
  record(c,circle,p,u,'skipped','头像已变化，请同步后重新预览');c.commit();return
 images=pool();path=images.get(u['code'])
 if u['code'] in occupied_codes(c,circle,users,actor):
  record(c,circle,p,u,'skipped','头像已被本圈其他填充账号使用或预留');c.commit();return
 if not path:record(c,circle,p,u,'skipped','头像已从库中移除');c.commit();return
 raw=path.read_bytes()
 if not 0<len(raw)<=8000:record(c,circle,p,u,'skipped','头像文件不符合平台大小限制');c.commit();return
 try:
  duplicate=duplicates_current_image(raw,users,actor)
 except Exception:
  record(c,circle,p,u,'skipped','无法核验本圈现用头像');return
 if duplicate:
  record(c,circle,p,u,'skipped','本圈已有填充账号使用相同头像');return
 if not check_access() or actor in actor_preferences.long_term(c,circle):
  record(c,circle,p,u,'skipped','授权或长期人设设置已变化');return
 # Durable reservation: restart/timeout must never repeat a platform write.
 got=c.execute("UPDATE avatar_batch_attempts SET state='applying',attempted=1,updated=? WHERE circle=? AND actor=? AND day=? AND plan=? AND state='queued' AND attempted=0",
   (int(time.time()),circle,actor,p['day'],p['id'])).rowcount;c.commit()
 if not got:return
 try:
  response=persona_custom.avatar_upload(session,circle,actor,raw)
  rows=anonymous_identity.users(session,circle);after=next((x for x in rows if str(x.get('userId'))==actor),{})
  image=str(after.get('avatar') or '')
  if response.get('status')==100000 and image and image!=u['before']:
   record(c,circle,p,u,'verified','头像已更新',image)
  elif response.get('status')!=100000:
   record(c,circle,p,u,'rejected','平台未接受：'+str(response.get('desc') or response.get('status'))[:120],image)
  else:record(c,circle,p,u,'unknown','平台已接收，回读尚未确认；不会重复提交',image)
 except Exception:
  record(c,circle,p,u,'unknown','提交结果待核对，请同步头像；不会重复提交')
 c.commit()

def start(session,c,circle,token,connect,check_access):
 schema(c);p=saved(c,circle)
 if not p or p.get('id')!=token or p.get('state')!='preview':raise ValueError('预览已失效，请重新预览')
 if p.get('day')!=day() or time.time()-p['created']>900 or str(session.uid)!=p['admin']:raise ValueError('预览已过期或授权已变化，请重新预览')
 if not RUN.acquire(False):raise ValueError('已有头像批次正在处理')
 try:
  if not check_access():raise ValueError('后台当前不可执行此操作')
  for u in p['items']:
   if used_today(c,circle,u['actor']):raise ValueError('账号今日修改状态已变化，请重新预览')
  for u in p['items']:
   c.execute("INSERT OR REPLACE INTO avatar_batch_attempts(circle,actor,day,plan,code,before,state,attempted,updated) VALUES(?,?,?,?,?,?,'queued',0,?)",
     (circle,u['actor'],p['day'],p['id'],u['code'],u['before'],int(time.time())))
  p['state']='started';save(c,circle,p);c.commit()
  def run():
   try:
    for u in p['items']:
     try:
      with connect() as db:apply_one(session,db,circle,p,u,check_access)
     except Exception:
      with connect() as db:
       row=db.execute("SELECT attempted FROM avatar_batch_attempts WHERE circle=? AND actor=? AND day=?",(circle,u['actor'],p['day'])).fetchone()
       record(db,circle,p,u,'unknown' if row and row[0] else 'skipped','暂未完成，请同步账号核对');db.commit()
   finally:RUN.release()
  threading.Thread(target=run,daemon=True,name='avatar-only-batch').start()
 except Exception:
  RUN.release();raise
 return {'started':True,'id':p['id']}

def status(c,circle):
 schema(c)
 # A lost process never resumes queued profile changes automatically.
 if not RUN.locked():
  c.execute("UPDATE avatar_batch_attempts SET state=CASE WHEN attempted=1 THEN 'unknown' ELSE 'skipped' END,detail='批次已中断，请同步账号核对' WHERE circle=? AND state IN ('queued','applying')",(circle,))
 return describe(c,circle)
