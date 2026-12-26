"""总后台学校登记与单校服务期管理。

所有学校平级：没有「主校」这个身份，唯一默认学校只是最早的登记项，
卡密、注册、登录、有效期走完全相同的流程。
"""
import secrets,time,json,sqlite3
import service_access,school_cards,school_auth,circle_membership,material_codes
import lifecycle
OWN = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
OWN_NAME='本地圈子'

def schema(con):
 con.execute('CREATE TABLE IF NOT EXISTS schools(id TEXT PRIMARY KEY,name TEXT NOT NULL,note TEXT NOT NULL DEFAULT \'\',own INTEGER NOT NULL DEFAULT 0,suspended INTEGER NOT NULL DEFAULT 0,created INTEGER NOT NULL,days INTEGER NOT NULL DEFAULT 31)')
 columns={r[1] for r in con.execute('PRAGMA table_info(schools)')}
 if 'days' not in columns:con.execute('ALTER TABLE schools ADD COLUMN days INTEGER NOT NULL DEFAULT 31')
 if 'beta' not in columns:con.execute('ALTER TABLE schools ADD COLUMN beta INTEGER NOT NULL DEFAULT 0')
 service_access.schema(con)
 school_auth.schema(con)
 for uid in [r[0] for r in con.execute('SELECT id FROM schools')]:school_cards.ensure(con,uid)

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

def _circle(con,school):
 """该学校已绑定的圈子编号；未绑定或表不存在时返回空串。"""
 try:row=con.execute('SELECT circle FROM tenants WHERE school=?',(school,)).fetchone()
 except Exception:return ''
 return (row[0] or '') if row else ''

def handle(con,body):
 schema(con);action=body.get('action','list')
 if action=='logs':
  return {'items':[{'id':r[0],'at':r[1],'detail':r[2]} for r in con.execute("SELECT id,at,detail FROM events WHERE circle='__platform__' AND category='platform' ORDER BY id DESC LIMIT 100")]}
 if action=='list':
  items=[]
  for r in con.execute('SELECT id,name,note,suspended,days,beta FROM schools ORDER BY created DESC'):
   school_cards.ensure(con,r[0])
   items.append({'id':r[0],'name':r[1],'note':r[2],'suspended':bool(r[3]),'days':r[4],'circle':_circle(con,r[0]),'beta':bool(r[5]),'is_test':r[0]==OWN,
                 'access':access(con,r[0]),'account':school_auth.account_of(con,circle_membership.linked_owner(con,r[0])),'owner':circle_membership.linked_owner(con,r[0]),
                 'provisioning':{'state':'available','entry_url':'https://school.example.invalid/'},'activation':school_cards.describe(con,r[0])})
  return {'items':items}
 if action=='opening-info':
  raise ValueError('学校空间尚未部署，暂不能发送开通信息')
 if action=='create':
  name=str(body.get('name','')).strip();note=str(body.get('note','')).strip();days=_days(body.get('days',31))
  if not name or len(name)>100 or len(note)>500:raise ValueError('请填写学校显示名称，名称不超过100字，备注不超过500字')
  uid=secrets.token_hex(16)
  con.execute('INSERT INTO schools(id,name,note,own,suspended,created,days) VALUES(?,?,?,0,0,?,?)',(uid,name,note,int(time.time()),days))
  material_code=material_codes.ensure(con,uid,None,name)
  result={'created':True,'days':days,'material_code':material_code}
 else:
  uid=str(body.get('id',''));row=con.execute('SELECT name FROM schools WHERE id=?',(uid,)).fetchone()
  if not row:raise ValueError('学校不存在')
  if action=='update':
   name=str(body.get('name','')).strip();note=str(body.get('note','')).strip()
   if not name or len(name)>100 or len(note)>500:raise ValueError('名称或备注长度无效')
   con.execute('UPDATE schools SET name=?,note=? WHERE id=?',(name,note,uid));result={'saved':True}
  elif action in {'pause','resume'}:con.execute('UPDATE schools SET suspended=? WHERE id=?',(1 if action=='pause' else 0,uid));result={'saved':True}
  elif action=='extend':
   days=_days(body.get('days',31))
   used=con.execute('SELECT used FROM school_cards WHERE school=?',(uid,)).fetchone()
   if used and used[0]:result=service_access.grant(con,uid,days,renew=True)
   else:
    con.execute('UPDATE schools SET days=? WHERE id=?',(days,uid));result={'saved':True,'pending':True,'days':days}
  elif action=='reset-password':
   temporary=school_auth.reset_password(con,uid)
   dropped=school_auth.drop_sessions(con,uid)
   result={'saved':True,'dropped':dropped,'account':school_auth.account_of(con,uid),'default_password':temporary}
  elif action=='regenerate-card':
   school_cards.regenerate(con,uid);result={'saved':True}
  elif action=='beta':
   beta=1 if body.get('beta') else 0
   con.execute('UPDATE schools SET beta=? WHERE id=?',(beta,uid));result={'saved':True,'beta':beta}
  else:raise ValueError('管理操作无效')
 con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','platform',int(time.time()),json.dumps({'action':action,'school':uid,'name':body.get('name',row[0] if action!='create' else name),'days':body.get('days'),'role':'super_admin'},ensure_ascii=False)))
 return {'id':uid,**result,'activation':school_cards.ensure(con,uid)}
