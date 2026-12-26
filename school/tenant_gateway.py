"""Public school gateway: central login, private per-school workers."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import os,json,time,secrets,sqlite3,socket,subprocess,threading,http.client,hmac,hashlib,random,re,datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
import sys
sys.path.insert(0,str(Path(__file__).parent.parent/'huyou-login'))
sys.path.insert(0,str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'portal'))
import registry,school_auth,school_pages,school_cards,service_access
import errlog,u_sso
from cryptography.fernet import Fernet

ROOT=Path(__file__).parent
POOL={}
POOL_LOCK=threading.RLock()
BUSY={}
BUSY_LOCK=threading.Lock()
APPLIED={}
AUTH_LOCK=threading.RLock()
SSO_KEY_PATH=os.environ.get('HUYOU_SSO_KEY','data/portal/sso-huyou.key')
U_ENTER=os.environ.get('U_ENTER','https://portal.example.invalid/enter')
SSO_NONCES=u_sso.NonceCache()
U_SWITCH_URL=os.environ.get('U_SWITCH_URL','https://portal.example.invalid/switch')

APPLY_SECRET=secrets.token_bytes(32)
APPLY_TTL=86400          # 自助码 24 小时；人工发卡那条路仍是 school_cards.CARD_TTL
APPLY_IP_LIMIT=3         # 同一 IP 24 小时内最多申请几次
APPLY_NOTE='自助申请'

class ApplyError(ValueError):
    """申请被拒：带一句给圈主看的话和一个状态码。"""
    def __init__(self,message,status=400):
        super().__init__(message)
        self.status=status

def make_challenge():
    """出一道算术题。答案不进内存也不进库，靠签名校验，多线程不用加锁。"""
    a,b=random.randint(1,9),random.randint(1,9)
    nonce=secrets.token_urlsafe(8)
    sig=hmac.new(APPLY_SECRET,(nonce+str(a+b)).encode(),hashlib.sha256).hexdigest()[:16]
    return {'nonce':nonce,'sig':sig,'question':'%d + %d = ?'%(a,b)}

def check_challenge(nonce,answer,sig):
    try:total=int(str(answer).strip())
    except (TypeError,ValueError):return False
    expect=hmac.new(APPLY_SECRET,(str(nonce)+str(total)).encode(),hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(expect,str(sig))

def expires_hint(days=7):
    """体验期到哪天：开通当天可用，从次日零点起算，和 service_access 一个口径。"""
    _starts,expires=service_access.window(int(time.time()),days)
    return datetime.datetime.fromtimestamp(expires,ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')+' 到期'

def _school_name(con,school):
    row=con.execute('SELECT name FROM schools WHERE id=?',(school,)).fetchone()
    return row[0] if row else ''

def apply_trial(body,ip,ua):
    """圈主自助申请：建校，发一枚 24 小时的体验卡密。"""
    if not check_challenge(body.get('nonce'),body.get('answer'),body.get('sig')):
        raise ApplyError('验证答案不对，请重试')
    name=str(body.get('name') or '').strip()
    wechat=str(body.get('wechat') or '').strip()
    if not 2<=len(name)<=40:raise ApplyError('圈子名称请填 2 至 40 个字')
    if not re.fullmatch(r'[A-Za-z0-9_@.\-]{5,20}',wechat):
        raise ApplyError('微信号请填 5 至 20 位字母、数字，可用 _ - @ .')
    now=int(time.time())
    with registry.connect() as con:
        con.execute('BEGIN IMMEDIATE')
        registry.trial_schema(con)
        recent=con.execute('SELECT COUNT(*) FROM trial_apps WHERE ip=? AND at>?',(ip,now-86400)).fetchone()[0]
        if recent>=APPLY_IP_LIMIT:raise ApplyError('同一网络 24 小时内最多申请 3 次，请明天再试',429)
        # 同一微信号严格一次，但允许「码过期后重新生成一次」
        old=con.execute('SELECT school,regen_at,promoted_at FROM trial_apps WHERE wechat=? ORDER BY id DESC',(wechat,)).fetchone()
        if old:
            school,regen_at,promoted_at=old
            row=con.execute('SELECT used,bound_at,issued_at,ttl FROM school_cards WHERE school=?',(school,)).fetchone()
            used,bound_at,issued_at,ttl=row if row else (0,None,None,0)
            ttl=int(ttl or 0) or school_cards.CARD_TTL
            if promoted_at or used or bound_at:
                raise ApplyError('这个微信号已经开通过了，请直接用账号登录')
            if issued_at and now<int(issued_at)+ttl:
                raise ApplyError('这个微信号已经申请过了，请用收到的卡密注册')
            if regen_at:
                raise ApplyError('这个微信号的体验码已经过期，请联系管理员')
            card=school_cards.regenerate(con,school)
            con.execute('UPDATE trial_apps SET regen_at=?,code=? WHERE school=?',(now,card['code'],school))
            return {'ok':True,'code':card['code'],'school_name':_school_name(con,school),
                    'expires_hint':expires_hint(),'card_hint':'请在 24 小时内完成注册'}
        # 同一个圈子只能申请一次。名称按 trim 后比 —— 严格比对的前提也是 trim。
        if con.execute('SELECT 1 FROM trial_apps WHERE trim(circle_name)=trim(?)',(name,)).fetchone():
            raise ApplyError('这个圈子已经申请过体验了，同一个圈子只能申请一次')
        if con.execute('SELECT 1 FROM schools WHERE name=?',(name,)).fetchone() or \
           con.execute('SELECT 1 FROM trial_apps WHERE circle_name=?',(name,)).fetchone():
            raise ApplyError('这个圈子名称已经申请过或已开通')
        uid=secrets.token_hex(16)
        con.execute('INSERT INTO schools(id,name,note,own,suspended,created,days) VALUES(?,?,?,0,0,?,7)',
                    (uid,name,APPLY_NOTE,now))
        card=school_cards.ensure(con,uid)
        con.execute('UPDATE school_cards SET ttl=? WHERE school=?',(APPLY_TTL,uid))
        con.execute('INSERT INTO trial_apps(school,circle_name,wechat,ip,ua,at,code) VALUES(?,?,?,?,?,?,?)',
                    (uid,name,wechat,ip,ua[:300],now,card['code']))
        return {'ok':True,'code':card['code'],'school_name':name,
                'expires_hint':expires_hint(),'card_hint':'请在 24 小时内完成注册'}

MAX_WORKERS=int(os.environ.get('HUYOU_MAX_WORKERS','16'))

def worker(school):
    with POOL_LOCK:
        old=POOL.get(school)
        if old and old['process'].poll() is None:return old
        for key,value in list(POOL.items()):
            if value['process'].poll() is not None:POOL.pop(key)
        if len(POOL)>=MAX_WORKERS:raise ValueError('当前运行学校数量已达容量，请联系超级管理员')
        path=registry.work(school)
        path.mkdir(parents=True,exist_ok=True,mode=0o700)
        key=path/'vault.key'
        if not key.exists():
            fd=os.open(key,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as f:f.write(Fernet.generate_key())
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        secret=secrets.token_urlsafe(32)
        env={**os.environ,'HUYOU_SCHOOL':school,'HUYOU_WORK':str(path),'HUYOU_VAULT':str(path/'huyou-session.dpapi'),'HUYOU_VAULT_KEY':str(key),'HUYOU_WORKER_PORT':str(port),'HUYOU_WORKER_SECRET':secret}
        # 每所学校跑自己那份代码：tenants/<校号>/app 指向某个版本目录。
        # 没配就回落共用那份；配了但起不来也回落 —— 学校不能因为代码目录有问题就停摆。
        shared=str(ROOT/'server.py')
        code=str(registry.code(school))
        log=open(path/'worker.log','ab',buffering=0)
        process=subprocess.Popen(['/usr/bin/python3','-u',code],env=env,stdout=log,stderr=log)
        log.close()
        ok=False
        for _ in range(100):
            if process.poll() is not None:break
            try:
                with socket.create_connection(('127.0.0.1',port),timeout=.15):ok=True;break
            except OSError:time.sleep(.05)
        if not ok and code!=shared:
            errlog.note('独立代码目录启动失败，已回落共用代码',code)
            log=open(path/'worker.log','ab',buffering=0)
            process=subprocess.Popen(['/usr/bin/python3','-u',shared],env=env,stdout=log,stderr=log)
            log.close()
            for _ in range(100):
                if process.poll() is not None:raise ValueError('学校服务启动失败，请联系超级管理员')
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=.15):ok=True;break
                except OSError:time.sleep(.05)
        if not ok:
            process.terminate();raise ValueError('学校服务启动超时')
        value={'port':port,'secret':secret,'process':process,'last_used':time.monotonic()}
        POOL[school]=value
        return value

def _versions():
    """读推送记录。读不到就返回空表，这一轮什么都不动。"""
    try:
        with open((_data_home() + '/registry/school_versions.json'),encoding='utf-8') as f:
            data=json.load(f)
        return data if isinstance(data,dict) else {}
    except Exception:
        return {}

def _desired(school,data):
    """按推送记录，这所学校该跑哪个版本目录。读不到就返回 None，不动它。"""
    ver=str(data.get(school) or data.get('*') or '')
    if not ver:return None
    target=Path('releases/code')/ver
    return target if target.exists() else None

def _relink(link,target):
    """把 link 指到 target。先建临时链接再原子替换，不会出现半截状态。"""
    tmp=str(link)+'.new'
    if os.path.lexists(tmp):os.unlink(tmp)
    os.symlink(str(target),tmp)
    os.replace(tmp,link)

def _apply(school,target):
    """换一所学校的代码链接，并把还在跑旧代码的 worker 停掉。

    返回 'same' / 'busy' / 'switched' / 'failed'。
    有请求正在跑就先不动 —— 不能把人家正在用的页面掐断，下一轮再来。
    """
    link=registry.work(school)/'app'
    try:
        cur=Path(os.readlink(link)).resolve() if link.is_symlink() else None
    except OSError:
        cur=None
    if cur is not None and cur==Path(target).resolve():return 'same'
    with BUSY_LOCK:
        if BUSY.get(school,0):return 'busy'
    try:
        _relink(link,target)
    except OSError:
        errlog.note('切换代码版本失败',school)
        return 'failed'
    with POOL_LOCK:
        value=POOL.pop(school,None)
    if value:
        try:
            value['process'].terminate()
            value['process'].wait(timeout=5)
        except Exception:
            pass
    print('[release] %s 代码切到 %s，已换新代码重新拉起'%(school,target.name),flush=True)
    # 立刻用新代码拉起来。不拉的话进程一直躺着，学校后台打不开，在线状态也不会更新。
    try:
        if registry.access(school)['active']:worker(school)
    except Exception:
        errlog.note('切完代码后没能重新拉起',school)
    return 'switched'

def expired_trial(con, school, now):
    row=con.execute(
        "SELECT COALESCE(b.paid,0) FROM service_access a "
        "JOIN tenants t ON t.school=a.circle AND t.circle IS NOT NULL "
        "JOIN school_cards k ON k.school=a.circle AND k.used=1 "
        "LEFT JOIN circle_billing b ON b.school=a.circle "
        "WHERE a.circle=? AND a.opened<=? AND a.expires<=?",
        (school,now,now),
    ).fetchone()
    return bool(row and not row[0])


def reap_expired_trials(now, idle_at):
    with POOL_LOCK:
        candidates=tuple(POOL)
    with registry.connect() as con:
        for school in candidates:
            with BUSY_LOCK, POOL_LOCK:
                value=POOL.get(school)
                if not value or BUSY.get(school,0) or value['last_used']>idle_at:
                    continue
                if not expired_trial(con,school,now):
                    continue
                proc=value['process']
                if proc.poll() is None:
                    proc.terminate()
                POOL.pop(school)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                errlog.note('到期体验圈进程未在回收时限内退出',school)
            else:
                print('[trial] 到期体验圈空闲进程已回收 '+school,flush=True)


def reclaim_expired_signup_credit(now):
    from contextlib import closing
    import credit_api,lifecycle
    with registry.connect() as reg:
        schools=reg.execute(
            "SELECT DISTINCT circle FROM events WHERE category='anon_trial_enrollment' AND at<=? "
            "AND circle<>'demo_payathon_2026'", (now-2*86400+1,)).fetchall()
    for (school,) in schools:
        # Serialize eligibility against renewals and ownership changes.
        with registry.connect() as reg:
            reg.execute('BEGIN IMMEDIATE')
            service=lifecycle._service(reg,school)
            paid=lifecycle._paid(reg,school)
            if not service or not service[0] or not service[2]:
                continue
            cutoff=lifecycle.signup_trial_cutoff(reg,school,int(service[0]),int(service[2]),bool(paid and paid[0]))
            if cutoff is None or now<cutoff:
                continue
            owner=reg.execute('SELECT owner_school FROM school_memberships WHERE school=?',(school,)).fetchone()
            account=str(owner[0]) if owner else school
            if account=='demo_payathon_2026' or account!=school:
                # Signup grants were issued only into the original standalone account.
                continue
            active_paid=reg.execute(
                "SELECT 1 FROM circle_billing b JOIN service_access a ON a.circle=b.school "
                "JOIN schools s ON s.id=b.school WHERE b.paid=1 AND a.opened<=? AND a.expires>? "
                "AND NOT COALESCE(s.archived,0) AND NOT COALESCE(s.suspended,0) "
                "AND (b.school=? OR b.school IN "
                "(SELECT school FROM school_memberships WHERE owner_school=?)) LIMIT 1",
                (now,now,account,account)).fetchone()
            if not active_paid:
                with closing(credit_api.credit.connect(timeout=3)) as ledger:
                    credit_api.reclaim_signup_gift(ledger,school,account,cutoff)


def reconcile():
    """推送之后把代码也切过去。

    总后台只能写 school_versions.json（它没有学校目录的写权限），
    所以「把 tenants/<校号>/app 指到新版本 + 停掉旧 worker」只能在这里做。

    主校（legacy）永远跳过：它跑的是正在开发的那份，不跟推送走。
    """
    while True:
        time.sleep(30)
        try:
            reap_expired_trials(int(time.time()),time.monotonic()-300)
        except (OSError,sqlite3.Error):
            errlog.note('到期体验圈进程回收检查失败')
        try:
            reclaim_expired_signup_credit(int(time.time()))
        except (OSError,sqlite3.Error,ValueError):
            errlog.note('体验赠额到期回收暂缓')
        data=_versions()
        if not data:continue
        try:
            with registry.connect() as con:
                rows=list(con.execute('SELECT school,legacy FROM tenants WHERE circle IS NOT NULL'))
        except Exception:
            errlog.note('读学校列表失败，这一轮不切代码')
            continue
        for school,legacy in rows:
            try:
                if legacy or school=='demo_payathon_2026':continue
                target=_desired(school,data)
                if target is None:continue
                # 上一轮已经切到这个版本了，不必再去碰磁盘
                if APPLIED.get(school)==target.name:continue
                state=_apply(school,target)
                if state in ('same','switched'):APPLIED[school]=target.name
            except Exception:
                errlog.note('切换代码版本出错',school)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def send(self,value,status=200,html=False,cookie=None):
        raw=(value if html else json.dumps(value,ensure_ascii=False)).encode()
        self.send_response(status)
        self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8')
        for k,v in [('Cache-Control','no-store'),('X-Content-Type-Options','nosniff'),('X-Frame-Options','DENY'),('Referrer-Policy','no-referrer'),('Content-Security-Policy',"default-src 'self';script-src 'self' 'unsafe-inline';style-src 'self' 'unsafe-inline';img-src 'self' data: https:;form-action 'self';object-src 'none';base-uri 'none';frame-ancestors 'none'")]:self.send_header(k,v)
        if cookie:self.send_header('Set-Cookie',cookie)
        self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def redirect(self,url):
        self.send_response(302)
        self.send_header('Location',url)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length','0')
        self.end_headers()
    def valid(self):return self.headers.get('Host')=='school.example.invalid'
    def u_switch(self):
        json_mode='application/json' in (self.headers.get('Accept') or '').lower()
        sid,school=registry.session(self.headers.get('Cookie'))
        if not sid:
            if json_mode:return self.send({'ok':False,'error':'登录状态已失效，请重新登录'},401)
            return self.redirect('/')
        try:
            key=u_sso.read_key(SSO_KEY_PATH)
            ticket=u_sso.make_ticket(key,'switch-huyou',school,'',ttl=60)
        except u_sso.TicketError as e:
            return self.send({'ok':False,'error':str(e)},500)
        if json_mode:return self.send({'ok':True,'ticket':ticket,'target':'channel'})
        return self.redirect(U_SWITCH_URL+'#t='+ticket)
    def sso_page(self):
        """U 入口的一次性登录页。票据放在 # 片段里，不进访问日志、不进 Referer。"""
        page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>正在进入狐友</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f6f7f1;font:15px/1.6 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#4c554d;padding:24px}
.card{width:min(430px,100%);background:#fff;border:1px solid #e3e7dc;border-radius:24px;padding:34px 30px;text-align:center;box-shadow:0 10px 30px rgba(35,42,36,.06)}
.mark{width:56px;height:56px;margin:0 auto 18px;display:grid;place-items:center;border-radius:17px;background:#ffdf59;color:#232a24;font-size:28px;font-weight:800}
h1{font-size:21px;margin:0 0 6px;color:#232a24}p{margin:0;font-size:13px;color:#8b9488;min-height:20px}
a{display:inline-block;margin-top:20px;font-size:12.5px;color:#2f6b4f;text-decoration:none;font-weight:600}
.sp{width:110px;height:4px;margin:20px auto 12px;border-radius:99px;background:#e7ebdf;overflow:hidden}.sp span{display:block;width:40%;height:100%;background:#d9ab16;animation:s 1.1s ease-in-out infinite}@keyframes s{0%{transform:translateX(-110%)}100%{transform:translateX(260%)}}
</style>
<h1>正在校验登录</h1>
<div class="sp"><span></span></div>
<p id="msg">正在进入狐友…</p>
<a href="/">返回狐友后台</a>
<script>
(function(){
  var raw=location.hash||'';
  var ticket=raw.indexOf('#t=')===0?raw.slice(3):'';
  if(ticket)history.replaceState(null,'','/sso');
  var msg=document.getElementById('msg');
  function fail(text){msg.textContent=text;}
  if(!ticket){fail('登录链接无效，请回到 U 重新进入。');return;}
  fetch('/api/sso-accept?p=huyou',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket:ticket})})
    .then(function(r){return r.json().catch(function(){return {};}).then(function(d){return {ok:r.ok,d:d};});})
    .then(function(x){
      if(x.d&&x.d.ok){try{document.cookie='u_view=huyou; Path=/; Secure; SameSite=Lax';}catch(e){}location.replace('/');return;}
      fail((x.d&&x.d.error)||'登录没有完成，请回到 U 重新进入。');
    })
    .catch(function(){fail('网络连接失败，请回到 U 重新进入。');});
})();
</script>
</html>'''
        return self.send(page,html=True)
    def sso_accept(self,body):
        try:
            key=u_sso.read_key(SSO_KEY_PATH)
            data=u_sso.verify(body.get('ticket',''),key,'huyou',SSO_NONCES)
        except u_sso.TicketError as e:
            return self.send({'error':str(e)},400)
        school=str(data.get('sub') or '')
        with registry.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row=con.execute('SELECT name,suspended,archived FROM schools WHERE id=?',(school,)).fetchone()
            if not row or row[1] or row[2]:return self.send({'error':'学校当前不可用，请联系管理员'},403)
            sid=school_auth.create_session(con,school)
            school_auth.activate(con,school)
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                        (school,'configuration',int(time.time()),
                         json.dumps({'action':'U 入口登录'},ensure_ascii=False)))
        return self.send({'ok':True},cookie='school_session='+sid+'; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age='+str(school_auth.SESSION_TTL))
    def sso_identity(self):
        sid,school=registry.session(self.headers.get('Cookie'))
        if not sid:return self.send({'error':'请先登录'},403)
        now=int(time.time())
        with registry.connect() as con:
            row=con.execute('SELECT name,suspended,archived FROM schools WHERE id=?',(school,)).fetchone()
            if not row:return self.send({'error':'学校不存在'},404)
            access=con.execute('SELECT opened,starts,expires FROM service_access WHERE circle=?',(school,)).fetchone()
            suspended=bool(row[1])
            if not access:
                info={'state':'unconfigured','active':False,'opened':None,'starts':None,'expires':None}
            else:
                opened,starts,expires=access
                active=bool(opened and opened<=now<expires and not suspended)
                info={'state':'suspended' if suspended else 'active' if active else 'expired',
                      'active':active,'opened':opened,'starts':starts,'expires':expires}
            acc=con.execute('SELECT username FROM school_accounts WHERE school=?',(school,)).fetchone()
        return self.send({'ok':True,'school':school,'name':row[0],'account':(acc[0] if acc else ''),
                          'suspended':suspended,'archived':bool(row[2]),'access':info})
    def u_enter(self):
        """登录成功后给 U 门户签一张一次性票据，让它直接认出这个学校。"""
        sid,school=registry.session(self.headers.get('Cookie'))
        if not sid:return self.send({'error':'请先登录'},403)
        try:
            info=registry.info(school)
            key=u_sso.read_key(SSO_KEY_PATH)
            ticket=u_sso.make_ticket(key,'enter-huyou',school,info.get('name') or '',ttl=60)
        except u_sso.TicketError as e:
            return self.send({'error':'统一入口暂不可用：%s'%str(e)[:60]},500)
        return self.send({'url':(U_ENTER or 'https://portal.example.invalid/enter')+'?t='+ticket})


    def renew_circles(self):
        sid, school = registry.session(self.headers.get('Cookie') or '')
        if not school:
            return self.send({'error': '未登录'}, 401)
        import time as _t
        with registry.connect() as con:
            row = con.execute('SELECT owner_school FROM school_memberships WHERE school=?', (school,)).fetchone()
            root = row[0] if row else school
            rows = con.execute("""
                SELECT s.id, s.name, a.expires, COALESCE(b.paid, 0), t.paid_at, COALESCE(s.created, 0)
                  FROM schools s LEFT JOIN service_access a ON a.circle = s.id
                  LEFT JOIN circle_billing b ON b.school = s.id
                  LEFT JOIN huyou_trial_live t ON t.school = s.id
                 WHERE s.archived=0 AND (s.id=? OR s.id IN
                       (SELECT school FROM school_memberships WHERE owner_school=?))
                 ORDER BY (s.id=?) DESC, COALESCE(s.created, 0) ASC, s.id ASC
            """, (root, root, school)).fetchall()
        now = int(_t.time())
        return self.send({'school': root, 'current_school': school,
                          'items': [{'id': r[0], 'name': r[1], 'expires': int(r[2] or 0),
                                     'active': bool(r[2] and r[2] > now),
                                     'trial_purchased': bool(r[4]),
                                     'trial_eligible': not bool(r[3] or r[4]),
                                     'trial_early_until': 0,
                                     'trial_early_eligible': False} for r in rows]})
    def do_GET(self):
        if not self.valid():return self.send({'error':'来源无效'},403)
        path=self.path.split('?',1)[0]
        short_post = re.fullmatch(r'/p/([a-z0-9]{1,13})', path)
        if short_post:
            feed_id = int(short_post.group(1), 36)
            if not 0 < feed_id < 2**64:
                return self.send({'error':'原帖链接无效'},404)
            self.send_response(302)
            self.send_header('Location', 'https://hy.sns.sohu.com/?feedDetail=' + str(feed_id))
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        tutorial = re.fullmatch(r'/huyou-tutorial/([a-f0-9]{32}\.webp)', path)
        if tutorial:
            sid,_=registry.session(self.headers.get('Cookie'))
            if not sid:return self.send({'error':'请先登录'},403)
            try:
                data=(ROOT/'tutorial-assets'/tutorial.group(1)).read_bytes()
            except FileNotFoundError:
                return self.send({'error':'图片不存在'},404)
            self.send_response(200)
            self.send_header('Content-Type','image/webp')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Cache-Control','private, max-age=31536000, immutable')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path=='/u-switch':return self.u_switch()
        if path=='/sso':return self.sso_page()
        if path=='/api/sso-identity':return self.sso_identity()
        if path=='/api/u-enter':return self.u_enter()
        if self.path.startswith('/channel-image/'):
            sid,school=registry.session(self.headers.get('Cookie'))
            if not sid:return self.send({'error':'请先登录'},403)
            return self.forward(school)
        if self.path.startswith('/kw-image/'):
            sid,school=registry.session(self.headers.get('Cookie'))
            if not sid:return self.send({'error':'请先登录'},403)
            return self.forward(school)
        if self.path.startswith('/avatar/'):
            sid,school=registry.session(self.headers.get('Cookie'))
            if not sid:return self.send({'error':'请先登录'},403)
            return self.forward(school)
        if path == '/api/renew/circles':
            return self.renew_circles()
        if path in {'/api/comments','/api/config'}:
            sid,school=registry.session(self.headers.get('Cookie'))
            if not sid:return self.send({'error':'请先登录'},403)
            return self.forward(school)
        if path not in {'/','/apply','/setup'}:return self.send({'error':'不存在'},404)
        if path=='/apply':return self.send(school_pages.login_page(tab='open'),html=True)
        sid,school=registry.session(self.headers.get('Cookie'))
        if not sid:return self.send(school_pages.login_page(tab='login'),html=True)
        return self.forward(school)
    def do_POST(self):
        self.path=self.path.split('?',1)[0]
        origin=self.headers.get('Origin')
        if not self.valid() or (origin not in (None,'https://school.example.invalid') and not (self.path=='/api/sso-accept' and origin=='https://portal.example.invalid')):return self.send({'error':'来源无效'},403)
        try:length=int(self.headers.get('Content-Length','0'))
        except ValueError:return self.send({'error':'请求无效'},400)
        if not 0<=length<=(4*((8*1024*1024+2)//3)+1024 if self.path=='/api/keyword-image' else 8*1024*1024 if self.path=='/api/avatar-upload' else 11_200_000 if self.path=='/api/morning-brief' else 16000):return self.send({'error':'请求过大'},413)
        raw=self.rfile.read(length)
        if self.path == '/api/channel-submission':
            if (self.headers.get('X-Channel-Submission') != '1'
                    or self.headers.get('X-Real-IP') not in (None, '', '127.0.0.1')):
                return self.send({'error':'来源无效'},403)
            try:
                body=json.loads(raw or '{}')
                if not isinstance(body,dict):raise ValueError('请求无效')
            except (ValueError,TypeError):
                return self.send({'error':'请求格式无效'},400)
            school=str(body.get('school') or '').strip()
            with registry.connect() as con:
                row=con.execute('SELECT suspended,archived FROM schools WHERE id=?',(school,)).fetchone()
            if not row or row[0] or row[1]:
                return self.send({'error':'学校不可用'},403)
            return self.forward(school,raw)
        if self.path.startswith(('/api/qq-pair/', '/api/qq-pair-relay/')):
            relay = self.path.startswith('/api/qq-pair-relay/')
            pattern = (r'/api/qq-pair-relay/([A-Za-z0-9_-]{1,80})/([A-Za-z0-9_-]{4,64})'
                       if relay else r'/api/qq-pair/([A-Za-z0-9_-]{1,80})/([A-Za-z0-9_-]{4,64})/[A-Za-z0-9_-]{32}')
            route = re.fullmatch(pattern, self.path)
            if not route or origin is not None:
                return self.send({}, 404)
            school, bot = route.groups()
            if self.headers.get('X-Bot-Appid') != bot:
                return self.send({}, 403)
            with POOL_LOCK:
                target = POOL.get(school)
                if not target or target['process'].poll() is not None:
                    return self.send({}, 404)
            return self.forward(school, raw, existing_target=target)
        if self.path in {'/api/school-verify','/api/school-register','/api/school-signup','/api/school-login','/api/school-logout',
                         '/api/apply-challenge','/api/apply-trial','/api/sso-accept'}:
            try:
                body=json.loads(raw or '{}')
                if not isinstance(body,dict):raise ValueError('请求无效')
                if self.path=='/api/sso-accept':return self.sso_accept(body)
                if self.path=='/api/apply-challenge':return self.send(make_challenge())
                if self.path=='/api/apply-trial':
                    try:
                        ip=self.headers.get('X-Real-IP',self.client_address[0])
                        ua=self.headers.get('User-Agent','')
                        with AUTH_LOCK:return self.send(apply_trial(body,ip,ua))
                    except ApplyError as e:return self.send({'error':str(e)},e.status)
                with AUTH_LOCK:return self.auth(body)
            except (ValueError,TypeError):return self.send({'error':'请求格式无效'},400)
        sid,school=registry.session(self.headers.get('Cookie'))
        if not sid:return self.send({'error':'请先登录'},403)
        if not self.path.startswith('/api/') or self.path=='/api/platform':return self.send({'error':'禁止访问'},403)
        return self.forward(school,raw)
    def auth(self,body):
        path=self.path
        if path=='/api/school-logout':
            with registry.connect() as con:
                sid,_=school_auth.school_of(con,self.headers.get('Cookie'))
                if sid:con.execute('DELETE FROM school_sessions WHERE sid=?',(sid,))
            return self.send({'ok':True},cookie='school_session=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0')
        ip=self.headers.get('X-Real-IP',self.client_address[0]);school_auth.AUTH.purge()
        if school_auth.AUTH.blocked(ip):return self.send({'error':'尝试过多，请5分钟后重试'},429)
        try:
            with registry.connect() as con:
                con.execute('BEGIN IMMEDIATE')
                if path=='/api/school-verify':
                    school,name=school_auth.verify_code(con,body.get('code',''))
                    result={'ok':True,'ticket':school_auth.AUTH.issue_ticket(school),'school_name':name,'left':school_auth.card_left(con,school)}
                else:
                    if path=='/api/school-signup':school=school_auth.signup(con,body.get('phone',''),body.get('password',''))
                    elif path=='/api/school-register':school=school_auth.register(con,body.get('ticket',''),body.get('username',''),body.get('password',''))
                    else:school=school_auth.login(con,body.get('username',''),body.get('password',''))
                    sid=school_auth.create_session(con,school);school_auth.activate(con,school)
                    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(school,'configuration',int(time.time()),json.dumps({'action':'手机号注册' if path=='/api/school-signup' else ('注册账号' if path=='/api/school-register' else '登录后台')},ensure_ascii=False)))
                    result={'ok':True,'go':'/'}
        except school_auth.FormError as e:
            # 表单填错不算「尝试过多」：改密码格式改到第 5 次就被锁 5 分钟，
            # 提示却只说「尝试过多」，用户根本不知道自己哪里填错。
            return self.send({'error':str(e)},400)
        except (ValueError,TypeError,sqlite3.IntegrityError) as e:
            school_auth.AUTH.failed(ip)
            return self.send({'error':str(e) if isinstance(e,ValueError) else '账号或卡密状态已变化，请重试'},401 if path.endswith('login') else 400)
        school_auth.AUTH.cleared(ip)
        if path=='/api/school-verify':return self.send(result)
        return self.send(result,cookie='school_session='+sid+'; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age='+str(school_auth.SESSION_TTL))
    def forward(self,school,raw=None,existing_target=None):
        # 记一下这所学校正在处理请求。切代码时要避开，不能把正在用的页面掐断。
        with BUSY_LOCK:BUSY[school]=BUSY.get(school,0)+1
        try:
            target=existing_target or worker(school)
            with POOL_LOCK:
                target['last_used']=time.monotonic()
            conn=http.client.HTTPConnection('127.0.0.1',target['port'],timeout=180)
            headers={'Host':'school.example.invalid','X-Huyou-Worker':target['secret'],'X-Real-IP':self.headers.get('X-Real-IP',self.client_address[0])}
            for n in ['Cookie','Content-Type','X-Api-Key','Origin']:
                if self.headers.get(n):headers[n]=self.headers[n]
            if existing_target is not None:
                for name in ('X-Bot-Appid', 'X-Signature-Ed25519', 'X-Signature-Timestamp',
                             'X-Huyou-Relay-Signature'):
                    if self.headers.get(name):
                        headers[name] = self.headers[name]
            conn.request('POST' if raw is not None else 'GET',self.path,body=raw,headers=headers)
            response=conn.getresponse();data=response.read(8*1024*1024)
            self.send_response(response.status)
            for k,v in response.getheaders():
                if k.lower() not in {'connection','transfer-encoding','content-length','server','date'}:self.send_header(k,v)
            self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);conn.close()
        except (BrokenPipeError, ConnectionResetError):return
        except Exception:return self.send({'error':'学校服务暂不可用，请稍后重试或联系超级管理员'},503)
        finally:
            with BUSY_LOCK:BUSY[school]=max(0,BUSY.get(school,0)-1)

def warmup():
    with registry.connect() as con:schools=[r[0] for r in con.execute('SELECT school FROM tenants WHERE circle IS NOT NULL')]
    for school in schools:
        try:
            if registry.access(school)['active']:worker(school)
        except Exception:errlog.note('学校后台进程没能起来', school)

if __name__=='__main__':
    threading.Thread(target=warmup,daemon=True).start()
    threading.Thread(target=reconcile,daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1',int(os.environ.get('HUYOU_GATEWAY_PORT','18764'))),Handler).serve_forever()
