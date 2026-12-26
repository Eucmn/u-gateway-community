"""Local identity sync and persistent personas. No platform profile writes."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import filler_pause as fp
import sys, json, sqlite3, secrets, threading, time, urllib.parse, datetime, socket, os, hmac, hashlib, html, base64
import re
from urllib.error import HTTPError as _upstream_http_error
from zoneinfo import ZoneInfo
from contextlib import contextmanager, closing, nullcontext
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
ROOT=Path(__file__).parent
sys.path.insert(0,str(ROOT.parent/'huyou-login'))
import bridge
import channel_submission
import errlog
import registry
import circle_membership
import circle_enrollment
import risk_governance
import risk_governance_ui_asset
import knowledge
import knowledge_learning
import persona_custom
import knowledge_freshness
import vault
import tasks
import activity,collector,service_access,publisher,platform_admin,admin_auth,reply_policy,model_client,move,school_features,anonymous_whitelist

# busy-timeout-default: 所有 sqlite 连接默认等 30 秒再报「database is locked」
# 各模块自己 connect 时没传 timeout，撞上写锁就立刻失败，后台留痕里全是
# 「OperationalError: database is locked」。这里统一给个默认值，一处生效。
_orig_sqlite_connect = sqlite3.connect


def _sqlite_connect_with_timeout(*args, **kwargs):
    kwargs.setdefault("timeout", 30)
    return _orig_sqlite_connect(*args, **kwargs)


sqlite3.connect = _sqlite_connect_with_timeout

import persona_templates
import persona_lib
import school_auth
import school_profile
import morning_brief
import school_level
import qa_engine
import school_pages
import anonymous_identity
import huyou_403_cooldown as upstream_guard
import move_policy
import hot_topics
import channel_images
import channel_source
import actor_preferences
_POOL_CACHE={'at':0,'items':[]}


def _restore_admin_session():
    if not bridge.SESSION.uid:
        try:
            bridge.SESSION.restore()
        except Exception:
            errlog.note('恢复管理员会话失败，发帖记录按无会话返回')
    return bridge.SESSION.uid


def release_file(school, legacy):
    return ROOT / 'index.html'


READ_COMMENT_ACTIONS={'list','keyword_list','ad_list','stats','pending'}
CONTENT_GENERATION_FROZEN=True  # User paused post generation; settings remain editable.
WORK=Path(os.environ['HUYOU_WORK'])
SCHOOL_ID=os.environ['HUYOU_SCHOOL']
DB=WORK/'personas.sqlite3'
CIRCLE=registry.info(SCHOOL_ID)['circle']
LOCK=threading.Lock()
_LIBRARY_MAINTAINED_AT=0.0
PENDING_AUTH=None
ENROLLMENTS={}
KEY_TTL=12*3600
KEY_KEEP=12
SCHOOL_PORT=18764
ADMIN_PORT=18765
API_KEYS={}
DENY_LOG={}
AUTH=admin_auth.AdminAuth(WORK/'super-admin-auth.json')
CSP=("default-src 'self';base-uri 'none';object-src 'none';frame-ancestors 'none';"
     "form-action 'self';img-src 'self' data: https:;style-src 'self' 'unsafe-inline';"
     "script-src 'self' 'unsafe-inline';connect-src 'self';font-src 'self' data:")
def issue_key(role,school,port,sid=None):
    """按入口签发短期令牌；同端口最多留 KEY_KEEP 枚，供多标签页并存。"""
    key=secrets.token_urlsafe(32);now=time.time()
    API_KEYS[key]={'role':role,'school':school,'port':port,'issued':now,'sid':sid}
    for k in [k for k,v in API_KEYS.items() if now-v['issued']>KEY_TTL]:API_KEYS.pop(k,None)
    mine=sorted([k for k,v in API_KEYS.items() if v['port']==port],key=lambda k:API_KEYS[k]['issued'])
    for k in mine[:-KEY_KEEP]:API_KEYS.pop(k,None)
    return key
def bind_admin_key(key):
    API_KEYS[key]={'role':'super_admin','school':CIRCLE,'port':ADMIN_PORT,'issued':time.time()}
def audit_security(path,port,reason,ip):
    slot=(reason,port);now=time.time()
    if now-DENY_LOG.get(slot,0)<5:return
    DENY_LOG[slot]=now
    try:
        with connect() as con:
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',('__platform__','security',int(now),json.dumps({'reason':reason,'path':path,'port':port,'ip':ip},ensure_ascii=False)))
    except Exception:errlog.note('安全事件没写进记录')

# 改成每个进程每个库只建一次；建失败不记账，下次连接再试。
_SCHEMA_DONE=set()


@contextmanager
def connect():
    con=sqlite3.connect(DB)
    con.execute('PRAGMA busy_timeout=30000')
    # WAL readers do not block another worker thread's short commit.
    if con.execute('PRAGMA journal_mode').fetchone()[0].lower()!='wal':
        con.execute('PRAGMA journal_mode=WAL')
    if DB in _SCHEMA_DONE:
        try:
            with con:yield con
        finally:con.close()
        return
    try:
        con.execute('CREATE TABLE IF NOT EXISTS personas (circle TEXT, identity TEXT, tags TEXT, description TEXT, PRIMARY KEY(circle,identity))')
        con.execute('CREATE TABLE IF NOT EXISTS knowledge (id TEXT PRIMARY KEY,circle TEXT NOT NULL,question TEXT NOT NULL,answer TEXT NOT NULL,source TEXT NOT NULL,updated INTEGER NOT NULL)')
        con.execute('CREATE TABLE IF NOT EXISTS settings (circle TEXT,scope TEXT,value TEXT,PRIMARY KEY(circle,scope))')
        con.execute('CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, circle TEXT,category TEXT,at INTEGER,detail TEXT)')
        con.execute('CREATE TABLE IF NOT EXISTS community_ids (circle TEXT PRIMARY KEY,tracking TEXT NOT NULL UNIQUE,created INTEGER NOT NULL)')
        publisher.schema(con)
        _SCHEMA_DONE.add(DB)
    except Exception:
        # 表其实已经存在时，建表也可能被长事务挡住；不影响读写，下次连接再补一次
        pass
    try:
        with con:yield con
    finally:con.close()
def board_warning(session,circle,users):
    """没有任何板块能发普通帖时返回一句话，正常返回空串。只读，出错就当没有。

    口径必须和 tasks.default_task() 完全一致：非匿名 + 不叫通知 +
    （没勾「保护」，或者勾了但白名单里有当前发帖账号）。
    """
    try:
        import tasks
        options=tasks.boards(session,circle)
        with connect() as con:
            row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='move'",(circle,)).fetchone()
        policy=(json.loads(row[0]).get('boards') or {}) if row else {}
    except Exception:
        return ''
    names={str(u.get('userId')):str(u.get('userName') or '') for u in (users or [])}
    def allowed(b):
        cfg=policy.get(str(b.get('boardId'))) or {}
        if not cfg.get('protected'):return True
        authors=tasks._authors(cfg.get('allowed_authors'))
        if not authors:return False
        return any(uid in authors or (nm and nm in authors) for uid,nm in names.items())
    pool=[b for b in options if not b.get('anonymous') and b.get('boardName')!='通知']
    if any(allowed(b) for b in pool):return ''
    if not pool:
        return '这个圈子没有能发普通帖的板块（只剩匿名板块或「通知」板块），自动发帖不会产出任何内容。'
    empty=[str(b.get('boardName')) for b in pool
           if not str((policy.get(str(b.get('boardId'))) or {}).get('allowed_authors') or '').strip()]
    if empty:
        return ('这些板块勾了「保护」但白名单是空的，所以谁都不能发帖：%s。'
                '到「移帖规则 → 圈子动态板块」填上允许发帖的账号，或取消「保护」。' % '、'.join(empty))
    return ('这些板块勾了「保护」，白名单里没有当前的发帖账号：%s。'
            '把发帖账号的昵称加进白名单，或取消「保护」。'
            % '、'.join(str(b.get('boardName')) for b in pool))


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def send(self,data,status=200,html=False,cookie=None):
        raw=data.encode('utf8') if html else json.dumps(data,ensure_ascii=False).encode('utf8')
        # 页面 1.3MB（含 17 张内嵌图），以前既不打 gzip 又设 no-store，每次刷新都全量重下。
        # 这里对 HTML 做两件事：内容指纹 ETag（没变就回 304）+ gzip（约省 43%）。
        page_etag=''
        if html:
            import hashlib,gzip
            page_etag='"'+hashlib.sha1(raw).hexdigest()[:20]+'"'
            if self.headers.get('If-None-Match')==page_etag:
                self.send_response(304)
                self.send_header('ETag',page_etag)
                self.send_header('Cache-Control','no-cache')
                self.send_header('Content-Length','0')
                self.end_headers()
                return
        self.send_response(status)
        self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json; charset=utf-8')
        if cookie:self.send_header('Set-Cookie',cookie+'; Secure')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','SAMEORIGIN')
        self.send_header('Referrer-Policy','no-referrer');self.send_header('Cross-Origin-Opener-Policy','same-origin')
        self.send_header('Cross-Origin-Resource-Policy','same-origin')
        self.send_header('Permissions-Policy','camera=(), microphone=(), geolocation=(), payment=()')
        self.send_header('Content-Security-Policy',CSP)
        if html:
            self.send_header('ETag',page_etag)
            if 'gzip' in (self.headers.get('Accept-Encoding') or '').lower():
                import gzip
                raw=gzip.compress(raw,6)
                self.send_header('Content-Encoding','gzip')
                self.send_header('Vary','Accept-Encoding')
        self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
    def deny(self,reason,public='请求被拒绝',log=True):
        if log:audit_security(self.path,self.server.server_port,reason,self.client_address[0])
        return self.send({'error':public},403)
    def admin_origin(self):return False
    def host_ok(self):
        # Only the local entry point supplies a host and origin policy.
        return False
    def redirect(self,location,cookie=None):
        self.send_response(303);self.send_header('Location',location);self.send_header('Cache-Control','no-store')
        if cookie:self.send_header('Set-Cookie',cookie+'; Secure')
        self.send_header('Content-Length','0');self.end_headers()
    def origin_ok(self):
        return False
    def do_GET(self):
        if not self.host_ok():return self.send({'error':'host'},403)
        if self.admin_origin():return self.admin_page()
        path, _, query = self.path.partition('?')
        if path in {'/api/comments','/api/config'}:
            try:
                params=urllib.parse.parse_qs(query,keep_blank_values=True,max_num_fields=3)
            except ValueError:
                return self.send({'error':'查询参数无效'},400)
            if any(len(v)!=1 for v in params.values()):
                return self.send({'error':'查询参数无效'},400)
            args={k:v[0] for k,v in params.items()}
            if path=='/api/config':
                allowed=set(args)=={'scope'}
            else:
                action=args.get('action','list')
                allowed=(set(args)<={'action','limit'} and action in READ_COMMENT_ACTIONS
                         and ('limit' not in args or bool(re.fullmatch(r'[1-9][0-9]{0,2}',args['limit']))))
            if not allowed:return self.send({'error':'仅允许读取评论和配置'},400)
            self.path=path
            return self._do_POST_inner(read_body=args)
        return self.school_page()
    def admin_page(self):
        """总后台：只认 super_admin 会话，单校 cookie 在这里没有任何作用。"""
        if self.path=='/admin-login':return self.redirect('/')
        if self.path!='/':return self.send({'error':'not found'},404)
        sid,session=AUTH.session(self.headers.get('Cookie'))
        if not session:return self.send(AUTH.page(),html=True)
        key=session['key'];bind_admin_key(key)
        with connect() as con:
            row=con.execute('SELECT tracking FROM community_ids WHERE circle=?',(CIRCLE,)).fetchone()
            if not row:
                tracking='CM-'+secrets.token_hex(10).upper()
                con.execute('INSERT INTO community_ids VALUES (?,?,?)',(CIRCLE,tracking,int(time.time())))
            else:tracking=row[0]
        page=(ROOT/'platform.html').read_text(encoding='utf8')
        page=page.replace('__API_TOKEN__',key).replace('__COMMUNITY_TRACKING_ID__',tracking)
        page=page.replace('__SYSTEM_ROLE__','super_admin')
        page=page.replace('__ADMIN_LOGOUT__','<form action="/admin-logout" method="post"><input type="hidden" name="csrf" value="'+key+'"><button class="secondary">退出登录</button></form>')
        return self.send(page,html=True)
    def school_page(self):
        if self.path.startswith('/channel-image/'):
            name=self.path.split('?',1)[0][len('/channel-image/'):]
            got=channel_images.serve_file(SCHOOL_ID,name)
            if not got:return self.send({'error':'不存在'},404)
            path,mime=got
            data=path.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type',mime)
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Cache-Control','private, max-age=31536000, immutable')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith('/kw-image/'):
            name=self.path[len('/kw-image/'):]
            if not re.fullmatch(r'[0-9a-f]{16}\.jpg',name):
                return self.send({'error':'不存在'},404)
            p=Path((_data_home() + '/school/assets/keyword'))/str(CIRCLE)/name
            if not p.exists():return self.send({'error':'不存在'},404)
            data=p.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type','image/jpeg')
            self.send_header('Content-Length',str(len(data)))
            self.send_header('Cache-Control','private,max-age=86400')
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith('/avatar/'):
            name=self.path[len('/avatar/'):]
            if len(name)!=8 or not name[:4].isdigit() or not name.endswith('.jpg'):
                return self.send({'error':'不存在'},404)
            p=Path((_data_home() + '/school/assets/avatars/pool'))/name
            if not p.exists():return self.send({'error':'不存在'},404)
            data=p.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type','image/jpeg')
            self.send_header('Content-Length',str(len(data)))
            self.send_header('Cache-Control','public,max-age=86400')
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path not in {'/','/setup'}:return self.send({'error':'不存在'},404)
        sid,school=registry.session(self.headers.get('Cookie'))
        if not sid or school!=SCHOOL_ID:return self.send({'error':'学校会话无效'},403)
        meta=registry.info(school);access=registry.access(school)
        with registry.connect() as con:
            account=school_auth.account_of(con,school) or {}
            try:
                _,_,owner=circle_membership.session_scope(con,self.headers.get('Cookie'))
            except ValueError:
                return self.send({'error':'当前圈子会话无效，请使用所属账号登录后切换圈子'},403)
            forced=school_auth.must_change(con,owner)
            row=con.execute('SELECT tracking FROM community_ids WHERE circle=?',(school,)).fetchone()
        if not access['active']:
            return self.send({'error':'学校已停用'},403)
        try:
            with connect() as _mc:
                _mcfg=activity.cfg(_mc,CIRCLE,'model')
        except Exception:
            errlog.note('后台首页读模型配置失败')
            _mcfg={}
        state={'password':not forced,'qr':bridge.SESSION.authorized,'circle':bool(CIRCLE),'model':model_client.key_ready(WORK/'model-key.dpapi',_mcfg),'must_change':forced}
        if forced or self.path=='/setup':
            
            import setup_multi
            return self.send(setup_multi.page(issue_key('school_admin',school,SCHOOL_PORT,sid),meta['name'],state),html=True)
        key=issue_key('school_admin',school,SCHOOL_PORT,sid)
        page=release_file(school,meta.get('legacy')).read_text(encoding='utf8').replace('id="tenant">__SCHOOL_NAME__', 'id="tenant">'+html.escape(str(meta.get('name') or ''))).replace('__API_TOKEN__',key).replace('__COMMUNITY_TRACKING_ID__',row[0] if row else '').replace('__SYSTEM_ROLE__','school_admin').replace('__ADMIN_LOGOUT__','').replace('__SCHOOL_BETA__','1' if meta.get('beta') else '0').replace('__BUILD_FP__','local').replace('__SCHOOL_NAME__',json.dumps(str(meta.get('name') or ''),ensure_ascii=False)[1:-1].replace('<',chr(92)+'u003c'))
        page=page.replace('__LOCK_STATE__','0').replace('__LOCAL_BOUND__','1' if CIRCLE else '0')
        page=page.replace('__LOCAL_BACKGROUND__','已允许' if CIRCLE and os.environ.get('HUYOU_BACKGROUND')=='1' else '未启动')
        risk_script=risk_governance_ui_asset.SCRIPT.replace('__RISK_TOKEN__',key)
        if morning_brief.available(school):
            page=page.replace('<html ','<html data-brief-pilot ',1)
            brief_script=morning_brief.UI.replace('__BRIEF_TOKEN__',json.dumps(key)).replace(
                '__BRIEF_TITLE__',json.dumps(str(meta.get('name') or '')).replace('<','\\u003c'))
            page+='<script>'+brief_script+'</script>'
        return self.send(page+'<script>'+risk_script+'</script>',html=True)
    def school_api(self):return self.send({'error':'请重新登录'},403)
    def security_report(self):
        sid,session=AUTH.session(self.headers.get('Cookie'))
        now=time.time()
        keys=list(API_KEYS.values())
        denied=[]
        try:
            with connect() as con:
                for at,detail in con.execute("SELECT at,detail FROM events WHERE circle='__platform__' AND category='security' ORDER BY id DESC LIMIT 50"):
                    try:denied.append({'at':at,**json.loads(detail)})
                    except Exception:pass
        except Exception:errlog.note('读取平台安全记录失败')
        return {'session':{'issued':int(session['issued']) if session else 0,'expires':int(session['expires']) if session else 0,'now':int(now)},
                'keys':{'admin':len([k for k in keys if k['port']==ADMIN_PORT]),'school':len([k for k in keys if k['port']==SCHOOL_PORT]),'ttl':KEY_TTL,'keep':KEY_KEEP},
                'denied':denied,
                'facts':{'bind':'127.0.0.1','admin_port':ADMIN_PORT,'school_port':SCHOOL_PORT,
                         'session_ttl':admin_auth.SESSION_TTL,'nonce_ttl':admin_auth.NONCE_TTL,
                         'key_ttl':KEY_TTL,'key_keep':KEY_KEEP}}
    def do_POST(self):
        global PENDING_AUTH,CIRCLE
        # 慢请求留痕：超过 1 秒的接口打到日志里，方便定位页面为什么转圈
        import time as _t
        _slow_mark=_t.time()
        try:
            # Only explicit interactive routes. Never accept a client bypass flag.
            manual=self.path in {'/api/auth','/api/admin','/api/circles','/api/bind-circle','/api/activity','/api/anonymous-whitelist-check'}
            with upstream_guard.interactive() if manual else nullcontext():
                return self._do_POST_inner()
        finally:
            _cost=_t.time()-_slow_mark
            if _cost>1.0:
                print('[slow] %.2fs'%_cost,flush=True)

    def _do_POST_inner(self,read_body=None):
        global PENDING_AUTH,CIRCLE
        if not self.host_ok():return self.deny('来源主机无效:'+str(self.headers.get('Host'))[:60],'请用 127.0.0.1 或 localhost 访问')
        if not self.origin_ok():return self.deny('跨站来源 origin='+str(self.headers.get('Origin'))[:60]+' host='+str(self.headers.get('Host'))[:40],'来源校验未通过，请刷新页面后重试')
        if self.path == '/api/channel-submission':
            try:
                length=int(self.headers.get('Content-Length','0'))
            except ValueError:
                return self.send({'error':'请求无效'},400)
            if not 0<length<=16000:
                return self.send({'error':'请求过大'},413)
            try:
                body=json.loads(self.rfile.read(length) or '{}')
                if not isinstance(body,dict):raise ValueError('请求无效')
                action=str(body.get('action') or '')
                if action=='list':
                    with connect() as con:result=channel_submission.listing(con,CIRCLE,body.get('limit') or 500)
                elif action=='images':
                    result=channel_submission.images(bridge.SESSION,CIRCLE,body.get('feed_ids') or [])
                elif action=='bot_config':
                    with connect() as con:result=channel_submission.bot_config(con,CIRCLE)
                elif action=='huyou_status':
                    result=channel_submission.huyou_billing(SCHOOL_ID)
                else:raise ValueError('未知操作')
            except (ValueError,TypeError) as e:
                return self.send({'error':str(e)},400)
            except Exception as e:
                errlog.note('投稿来源读取失败：'+type(e).__name__)
                return self.send({'error':'投稿来源暂时不可用'},500)
            return self.send(result)
        if self.path.startswith(('/api/qq-pair/', '/api/qq-pair-relay/')):
            import notification_registry
            import notify
            import qq_pair_callback
            parts = self.path.split('/')
            relay = parts[2] == 'qq-pair-relay'
            if len(parts) != (5 if relay else 6) or parts[3] != SCHOOL_ID or not CIRCLE:
                return self.send({}, 404)
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                return self.send({}, 400)
            if not 0 < length <= 16000:
                return self.send({}, 413)
            if not registry.access(SCHOOL_ID)['active']:
                return self.send({}, 403)
            with connect() as con:
                config = notification_registry.load(con, CIRCLE, notify.load(con, CIRCLE))
                bot = config['bots'].get(parts[4])
                if not bot:
                    return self.send({}, 404)
                status, result = qq_pair_callback.handle(
                    con, CIRCLE, parts[4], bot['secret'], bot.get('callback_key'),
                    '' if relay else parts[5], self.headers, self.rfile.read(length),
                    school=SCHOOL_ID, relay_school=SCHOOL_ID if relay else None,
                )
            return self.send(result, status)
        if self.admin_origin() and self.path in {'/admin-login','/admin-logout'}:
            length=int(self.headers.get('Content-Length',0))
            if length>2048:return self.send({'error':'请求过大'},413)
            form=urllib.parse.parse_qs(self.rfile.read(length).decode('utf-8'))
            if self.path=='/admin-logout':
                sid,session=AUTH.session(self.headers.get('Cookie'))
                if not session or form.get('csrf',[''])[0]!=session['key']:return self.send({'error':'会话无效'},403)
                AUTH.drop(sid);API_KEYS.pop(session['key'],None)
                return self.redirect('/','super_admin=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0')
            ip=self.client_address[0]
            if AUTH.blocked(ip):return self.send(AUTH.page('尝试过多，请5分钟后再试'),429,html=True)
            if not AUTH.use_nonce(form.get('nonce',[''])[0]):
                return self.send(AUTH.page('页面已失效，请刷新重试'),400,html=True)
            password=form.get('password',[''])[0]
            if not AUTH.configured():
                return self.send(AUTH.setup_page(),403,html=True)
            if not AUTH.verify(password):
                AUTH.failed(ip);return self.send(AUTH.page('密码不正确'),401,html=True)
            AUTH.failures.pop(ip,None);sid,session=AUTH.create_session();bind_admin_key(session['key'])
            return self.redirect('/','super_admin='+sid+'; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000')
        if not self.admin_origin() and self.path in {'/api/school-verify','/api/school-register','/api/school-signup','/api/school-login','/api/school-logout'}:
            return self.school_api()
        sid,bound_school=registry.session(self.headers.get('Cookie'))
        if not sid or bound_school!=SCHOOL_ID:return self.deny('学校会话无效','请重新登录',log=False)
        key=self.headers.get('X-Api-Key');principal=API_KEYS.get(key)
        if principal and (principal.get('port')!=self.server.server_port or time.time()-principal['issued']>KEY_TTL):
            if key:API_KEYS.pop(key,None)
            return self.deny('凭据来源入口或有效期不符','当前入口不接受该凭据')
        if self.admin_origin():
            sid,session=AUTH.session(self.headers.get('Cookie'))
            if not session or not principal or not hmac.compare_digest(str(key),str(session['key'])) or principal['role']!='super_admin':
                return self.deny('超级管理员会话无效','请登录超级管理员后台',log=bool(principal or session))
        elif not principal:return self.deny('缺少有效凭据','后台已更新，请刷新页面后重试',log=False)
        elif principal['role']!='school_admin':return self.deny('角色与入口不匹配','当前入口不接受该凭据')
        length=int(self.headers.get('Content-Length',0))
        if self.path == '/api/keyword-image':
            max_body = 4 * ((8 * 1024 * 1024 + 2) // 3) + 1024
            if length > max_body:
                return self.send({'error':'图片太大，请控制在 8MB 以内'},413)
        elif length > (8*1024*1024 if self.path=='/api/avatar-upload' else 11_200_000 if self.path=='/api/morning-brief' else 16000):
            return self.send({'error':'too large'},413)
        try:
            body=read_body if read_body is not None else json.loads(self.rfile.read(length) or '{}')
            # Historical records only read the tenant database. Keep existing auth checks.
            ready = DB in _SCHEMA_DONE
            library_read = (self.path == '/api/hot-topics' and body.get('action','list') == 'list'
                            and _LIBRARY_MAINTAINED_AT > 0
                            and time.monotonic()-_LIBRARY_MAINTAINED_AT < 360)
            local_read = library_read or (
                self.path == '/api/logs'
                or self.path == '/api/lock-state'
                or (ready and self.path == '/api/notify' and body.get('action') == 'status')
                or (ready and self.path == '/api/overview' and bridge.SESSION.authorized)
            )
            guard = nullcontext() if local_read else LOCK
            _queue_start=time.monotonic()
            with guard:
                _queue_wait=time.monotonic()-_queue_start
                if _queue_wait>0.5:print('[queue] %s %.2fs'%(self.path,_queue_wait),flush=True)
                principal=API_KEYS.get(self.headers.get('X-Api-Key'))
                if not principal:return self.deny('会话凭据已失效','请重新登录',log=False)
                if self.path=='/api/platform':
                    if principal['role']!='super_admin':return self.deny('非超管调用总后台接口','仅超级管理员可管理总后台')
                    if body.get('action')=='security':return self.send(self.security_report())
                    try:
                        with connect() as con:result=platform_admin.handle(con,body)
                    except ValueError as e:return self.send({'error':str(e)},400)
                    return self.send(result)
                school_id=principal['school']
                with registry.connect() as con:
                    try:
                        sid,bound_school,owner=circle_membership.session_scope(con,self.headers.get('Cookie'))
                    except ValueError:
                        return self.deny('学校会话已失效','请重新登录',log=False)
                if bound_school!=school_id or principal.get('sid')!=sid:
                    return self.deny('页面会话已变更','圈子已切换，请刷新页面',log=False)
                if school_id!=SCHOOL_ID:
                    return self.send({'error':'该学校后台正在开通中，请联系超级管理员'},403)
                access=registry.access(school_id)
                if not access['active']:
                    return self.send({'error':'学校已停用'},403)
                if self.path=='/api/lock-state':
                    return self.send({'locked':False})
                if self.path=='/api/workspaces':
                    return self.send({'error':'仅支持当前学校'},404)
                if not school_features.open_for(registry.info(school_id)['beta'],self.path,body):return self.send({'error':school_features.DENY},403)
                with registry.connect() as reg:forced=school_auth.must_change(reg,owner)
                if forced and self.path!='/api/school-password':return self.send({'error':'请先修改密码'},403)
                if not CIRCLE and self.path=='/api/notify' and body.get('action')=='status':
                    return self.send({'value':{},'recent':[]})
                if not CIRCLE and self.path not in {'/api/overview','/api/notices','/api/school-password','/api/auth','/api/circles','/api/bind-circle','/api/school-state'}:return self.send({'error':'请先选择并绑定圈子'},403)
                if fp.PAUSED:
                    if self.path=='/api/identities' and not body.get('action'):
                        return self.send({'items':[],'synced_at':int(time.time()),'circle_id':CIRCLE})
                    if (self.path in {'/api/identities','/api/avatar-apply','/api/persona','/api/auto-identity','/api/nickname-batch','/api/avatar-batch','/api/identity-switch'}
                        or (self.path=='/api/tasks' and body.get('action','list')!='list')
                        or (self.path=='/api/persona-lib' and str(body.get('action','')).startswith('custom'))):
                        return self.send({'error':fp.MESSAGE},409)
                if self.path=='/api/school-password':
                    try:
                        with registry.connect() as con:
                            school_auth.schema(con)
                            school_auth.change_password(con,owner,str(body.get('old') or ''),str(body.get('new_password') or ''))
                            sid,_=school_auth.school_of(con,self.headers.get('Cookie'))
                            dropped=school_auth.drop_sessions(con,owner,keep=sid)
                            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(school_id,'configuration',int(time.time()),'修改登录密码，其他设备的会话已作废'))
                    except ValueError as e:return self.send({'error':str(e)},400)
                    return self.send({'ok':True,'dropped':dropped})
                if self.path=='/api/notices':
                    # 站内信：总后台写给圈主的话，存在共用登记库里。
                    # 服务过期也允许读，不然「快到期了请联系管理员」这句话永远看不到。
                    import notices
                    act=str(body.get('action') or 'list')
                    with registry.connect() as reg:
                        if act=='read':notices.mark_read(reg,school_id,body.get('id') or None)
                        elif act=='dismiss':notices.dismiss(reg,school_id,body.get('key') or '')
                        data=notices.inbox(reg,school_id)
                        # 到期提醒跟着站内信一起回去，前端不用再请求一次。
                        # 「不再提示」的 key 带上到期日，续期换了日期会自动重新提醒。
                        try:end=int(access.get('expires') or 0)
                        except Exception:end=0
                        dkey=('expiry:%d'%end) if end else ''
                        data['expiry']={'key':dkey,'expires':end,'active':bool(access.get('active')),
                                        'dismissed':notices.dismissed(reg,school_id,dkey)}
                    return self.send(data)
                if self.path=='/api/overview':
                    import time as _t
                    _ov_t0=_t.time()
                    print('[ov] 开始', flush=True)
                    with connect() as con:
                        print('[ov] 连接就绪 %.2fs'%(_t.time()-_ov_t0), flush=True)
                        model=activity.cfg(con,CIRCLE,'model');scan=activity.cfg(con,CIRCLE,'collector')
                        _prof=school_profile.load(con,CIRCLE)
                        with registry.connect() as reg:
                            tracking=reg.execute('SELECT tracking FROM community_ids WHERE circle=?',(school_id,)).fetchone()
                            school=reg.execute('SELECT name FROM schools WHERE id=?',(school_id,)).fetchone()
                        print('[ov] 基础配置读完 %.2fs'%(_t.time()-_ov_t0), flush=True)
                        now=datetime.datetime.now(ZoneInfo('Asia/Shanghai'));midnight=int(now.replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
                        published={};kinds={};pending=0
                        for event_id,detail in con.execute("SELECT id,detail FROM events WHERE circle=? AND category='posting' AND at>=?",(CIRCLE,midnight)):
                            try:
                                d=json.loads(detail)
                                if d.get('result') in {'submitted','verified'}:
                                    key=str(d.get('feed_id') or d.get('job') or event_id)
                                    published[key]=str(d.get('actor_id') or d.get('actor') or 'unknown')
                                    kinds[key]=str(d.get('kind') or 'normal')
                            except Exception:pass
                        if con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone():pending=con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND state='pending_review'",(CIRCLE,)).fetchone()[0]
                        print('[ov] 今日发帖统计完 %.2fs'%(_t.time()-_ov_t0), flush=True)
                        stats={'published_posts':len(published),'posting_accounts':len(set(published.values())),'normal_posts':sum(1 for k in published if kinds.get(k)!='anonymous'),'anonymous_posts':sum(1 for k in published if kinds.get(k)=='anonymous'),'pending_review':pending}
                        total_pub={};total_kinds={};first_at=None
                        for event_id,at,detail in con.execute("SELECT id,at,detail FROM events WHERE circle=? AND category='posting'",(CIRCLE,)):
                            if first_at is None or at<first_at:first_at=at
                            try:
                                d=json.loads(detail)
                                if d.get('result') in {'submitted','verified'}:
                                    key=str(d.get('feed_id') or d.get('job') or event_id)
                                    total_pub[key]=str(d.get('actor_id') or d.get('actor') or 'unknown')
                                    total_kinds[key]=str(d.get('kind') or 'normal')
                            except Exception:pass
                        days=max(1,(midnight-int(first_at))//86400+1) if first_at else 0
                        totals={'posts':len(total_pub),'normal':sum(1 for k in total_pub if total_kinds.get(k)!='anonymous'),'anonymous':sum(1 for k in total_pub if total_kinds.get(k)=='anonymous'),'accounts':len(set(total_pub.values())),'days':days}
                        features=school_features.states(registry.info(SCHOOL_ID)['beta'],access['active'],con,CIRCLE)
                        if not CIRCLE or os.environ.get('HUYOU_BACKGROUND') != '1':
                            features=[dict(item,on=False) for item in features]
                        effective_model=model;effective_key={}
                        resolved_text=None
                        try:
                            resolved_text=model_client.effective(con,CIRCLE,WORK/'model-key.dpapi',cfg=model)
                            effective_model,effective_key=resolved_text
                        except Exception:pass
                        effective_ready=bool(effective_key.get('key'))
                        effective_source='platform' if effective_key.get('source')=='platform' else 'school'
                        split_models=None
                        import school_models
                        try:split_models=school_models.status(con,CIRCLE,WORK/'model-key.dpapi',resolved_text=resolved_text)
                        except Exception:split_models=None
                        setup={'qr':bridge.SESSION.authorized,'model':effective_ready,'circle':bool(CIRCLE)}
                    if not local_read and not bridge.SESSION.authorized:
                        try:bridge.SESSION.restore()
                        except Exception:errlog.note('恢复扫码授权失败')
                    # 页面读后台快照，避免在学校请求锁内等待狐友网络。
                    import publication_queue
                    try:
                        online_file=Path(publication_queue.ONLINE_PATH)/('%s.json'%school_id)
                        login=json.loads(online_file.read_text()) if online_file.exists() else {}
                    except Exception:
                        login={}
                    fresh=bool(login.get('at') and time.time()-int(login['at'])<420)
                    login_state=('online' if login.get('online') else 'offline') if fresh else ('restricted' if upstream_guard.list_restricted() else 'checking')
                    return self.send({'lock':{'locked':False},'login_state':login_state,'login_checked_at':login.get('at'),'stats':stats,'totals':totals,'features':features,'access':access,'lifecycle':access.get('lifecycle'),'background':os.environ.get('HUYOU_BACKGROUND')=='1','system_role':principal['role'],'school_name':school[0] if school else platform_admin.OWN_NAME,'authorized':bridge.SESSION.authorized,'uid':bridge.SESSION.uid,'models':split_models,'model_configured':effective_ready,'model':model_client.model_name(effective_model),'model_source':effective_source,'model_label':('总后台 · ' if effective_source=='platform' else '')+model_client.PROVIDERS[model_client.provider_of(effective_model)]['label'],'collector':scan,'tracking':tracking[0] if tracking else '','setup':setup,'profile_confirmed':bool(_prof.get('confirmed')),'profile_level':_prof.get('level') or ''})
                if self.path=='/api/auth':
                    action=body.get('action','status')
                    if action=='logout':
                        bridge.SESSION.jar.clear()
                        bridge.SESSION.uid=''
                        bridge.SESSION.authorized=False
                        if hasattr(bridge.SESSION,'_joined_list_cache'):bridge.SESSION._joined_list_cache.clear()
                        try:
                            sp=WORK/'huyou-session.dpapi'
                            if sp.exists():sp.unlink()
                        except OSError:pass
                        try:publication_queue.record_online_state(school_id,False,'没有登录管理员账号','session_not_authorized',None)
                        except Exception:pass
                        return self.send({'authorized':False})
                    if action=='create':
                        if not bridge.configured():
                            return self.send({'error':'请先在部署端配置获授权的狐友客户端凭据，再开始扫码。'}, 503)
                        pending=bridge.Session(WORK/'huyou-session.dpapi')
                        pending.save=lambda: None
                        result=pending.create()
                        PENDING_AUTH=(sid,pending)
                        return self.send(result)
                    if action=='poll':
                        if not PENDING_AUTH or PENDING_AUTH[0]!=sid:
                            return self.send({'state':'expired'})
                        _,pending=PENDING_AUTH
                        result=pending.poll()
                        if result.get('state')=='authorized':
                            if CIRCLE:
                                circles=pending.core('/circle/manage/joined/list/v20',{'score':0,'count':100})
                                allowed=circles.get('status')==100000 and any(
                                    str(item.get('circleId'))==str(CIRCLE)
                                    for item in (circles.get('data') or {}).get('list',[])
                                )
                                if not allowed:
                                    PENDING_AUTH=None
                                    return self.send({'state':'incomplete','message':'扫码账号没有已绑定圈子的管理权限'},400)
                            del pending.save
                            pending.save()
                            bridge.SESSION=pending
                            if CIRCLE:
                                import publication_queue
                                publication_queue.authorized_online(pending,SCHOOL_ID)

                            PENDING_AUTH=None
                        elif result.get('state')=='expired':
                            PENDING_AUTH=None
                        return self.send(result)
                    return self.send({'state':'authorized' if bridge.SESSION.authorized else 'auth_required'})
                if self.path=='/api/school-state':
                    # 空学校守卫用：告诉前端这所学校有没有绑定圈子、叫什么名。
                    _nm=''
                    try:
                        with registry.connect() as _c:
                            _r=_c.execute('SELECT name FROM schools WHERE id=?',(SCHOOL_ID,)).fetchone()
                            _nm=(_r[0] if _r else '') or ''
                    except Exception:pass
                    return self.send({'name':_nm,'bound':bool(CIRCLE),'circle':CIRCLE or '',
                                      'empty':not CIRCLE,'local':True,'expires':None})
                if self.path=='/api/circles':
                    if not bridge.SESSION.authorized:return self.send({'error':'请先授权狐友管理员账号'},400)
                    r=bridge.SESSION.core('/circle/manage/joined/list/v20',{'score':0,'count':100})
                    if r.get('status')!=100000:return self.send({'error':'读取管理圈子失败'},400)
                    return self.send({'items':[{'id':str(x['circleId']),'name':str(x.get('circleName',''))} for x in (r.get('data') or {}).get('list',[]) if x.get('circleId')]})
                if self.path=='/api/bind-circle':
                    chosen=str(body.get('circle_id',''))
                    if not chosen.isdigit() or not bridge.SESSION.authorized:return self.send({'error':'请先授权并选择圈子'},400)
                    r=bridge.SESSION.core('/circle/manage/joined/list/v20',{'score':0,'count':100})
                    permitted={str(x.get('circleId')) for x in (r.get('data') or {}).get('list',[])} if r.get('status')==100000 else set()
                    if chosen not in permitted:return self.send({'error':'该账号没有所选圈子的管理权限'},403)
                    try:registry.bind(SCHOOL_ID,chosen)
                    except ValueError as e:return self.send({'error':str(e)},400)
                    CIRCLE=chosen
                    # 空学校转正：把占位名换成真实圈子名，前端和总后台都不用再看到「待绑定圈子」。
                    _nm=''
                    try:
                        _nm=next((str(x.get('circleName') or '') for x in (r.get('data') or {}).get('list',[])
                                  if str(x.get('circleId'))==chosen),'')
                        if _nm:
                            with registry.connect() as _c:
                                _c.execute('UPDATE schools SET name=? WHERE id=? AND (name=? OR name=\'\')',
                                           (_nm,SCHOOL_ID,'待绑定圈子'))
                    except Exception:pass
                    with connect() as con:
                        con.execute('INSERT OR IGNORE INTO settings VALUES(?,?,?)',
                                    (CIRCLE,'move_auto',json.dumps({'enabled':False})))
                    return self.send({'ok':True})
                if self.path=='/api/anonymous-status':
                    with connect() as con:result=anonymous_identity.status(bridge.SESSION,con,CIRCLE)
                    return self.send(result)
                if self.path=='/api/anonymous-whitelist-check':
                    try:
                        with connect() as con:result=anonymous_whitelist.check(bridge.SESSION,con,CIRCLE)
                    except ValueError as e:
                        return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path=='/api/activity':
                    import urllib.error as http_errors
                    try:
                        with connect() as con:admin_only=fp.PAUSED and activity.cfg(con,CIRCLE,'posting').get('anonymous_use_admin')
                        users=anonymous_identity.users(bridge.SESSION,CIRCLE,minimum=0,require_fresh=True,fallback_actor=str(bridge.SESSION.uid) if admin_only else '')
                    except (http_errors.URLError,TimeoutError,ValueError) as exc:
                        print('[activity] local view',type(exc).__name__,getattr(exc,'code',None),flush=True)
                        with connect() as con:
                            cfg=activity.posting_form(con,CIRCLE)
                            result={k:cfg[k] for k in ('enabled','anonymous_enabled','anonymous_use_admin','anonymous_province','normal_daily_limit','anonymous_daily_limit','normal_review','anonymous_review','start_hour','end_hour','anonymous_start_hour','anonymous_end_hour') if k in cfg}
                            result.setdefault('normal_daily_limit',30)
                            result.setdefault('anonymous_daily_limit',activity.anonymous_rotation.DEFAULT_PER_NIGHT)
                        result.update(items=[],slots=[],anonymous_slots=[],degraded=True,
                            anonymous_cap=activity.anonymous_rotation.MAX_PER_NIGHT,
                            board_error='平台账号列表暂不可用，当前仅展示本地配置，未重新生成排期。')
                        with connect() as con:result['anon_pause']=anonymous_whitelist.current_pause(con,CIRCLE)
                        result['anon_check_allowed']=anonymous_whitelist.check_window()
                        return self.send(result)
                    with connect() as con:
                        result=activity.plan(con,CIRCLE,users)
                        result['anon_pause']=anonymous_whitelist.current_pause(con,CIRCLE)
                    result['anon_check_allowed']=anonymous_whitelist.check_window()
                    result['board_error']='' if fp.PAUSED else board_warning(bridge.SESSION,CIRCLE,users)
                    return self.send(result)
                if self.path=='/api/knowledge/learning':
                    try:
                        with connect() as con:result=knowledge_learning.handle(con,CIRCLE,body)
                    except (ValueError,TypeError) as e:
                        return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path=='/api/collector':
                    try:
                        with connect() as con:result=collector.handle(bridge.SESSION,con,CIRCLE,body,WORK/'model-key.dpapi')
                    except ValueError as e:
                        with connect() as audit:audit.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'knowledge',int(time.time()),json.dumps({'action':'资料整理','result':'失败','reason':str(e)},ensure_ascii=False)))
                        return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path=='/api/channel-source':
                    try:
                        return self.send(channel_source.handle(SCHOOL_ID,CIRCLE,body))
                    except ValueError as e:
                        return self.send({'error':str(e)},400)
                if self.path=='/api/hot-topics':
                    if library_read:
                        try:
                            with closing(sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=3)) as con:
                                con.execute('BEGIN')
                                result=hot_topics.handle(bridge.SESSION,con,CIRCLE,body,WORK/'model-key.dpapi',library_read_only=True)
                        except (ValueError,TypeError) as e:return self.send({'error':str(e)},400)
                        return self.send(result)
                    try:
                        with connect() as con:result=hot_topics.handle(bridge.SESSION,con,CIRCLE,body,WORK/'model-key.dpapi',connect=connect)
                    except (ValueError,TypeError) as e:
                        with connect() as audit:audit.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'posting',int(time.time()),json.dumps({'action':'热点处理','result':'已拦截','reason':str(e)},ensure_ascii=False)))
                        return self.send({'error':str(e)},400)
                    return self.send(result,400 if result.get('error') else 200)
                if self.path=='/api/posting-queue':
                    try:
                        with connect() as con:result=publisher.handle(bridge.SESSION,con,CIRCLE,body,WORK/'model-key.dpapi')
                    except ValueError as e:
                        with connect() as audit:audit.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'posting',int(time.time()),json.dumps({'action':'发帖任务处理','result':'已拦截','reason':str(e),'task':str(body.get('task',''))},ensure_ascii=False)))
                        return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path=='/api/tasks':
                    try:
                        with connect() as con:result=tasks.handle(bridge.SESSION,con,CIRCLE,body)
                    except (ValueError,TypeError) as e:return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path == '/api/qq-post-share':
                    import qq_post_share
                    try:
                        with connect() as con:
                            result = qq_post_share.handle(bridge.SESSION, con, CIRCLE, body)
                    except ValueError as exc:
                        return self.send({'error': str(exc)}, 400)
                    return self.send(result)
                if self.path=='/api/comments':
                    import comments
                    try:
                        with connect() as con:result=comments.handle(bridge.SESSION,con,CIRCLE,body)
                    except ValueError as e:return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path=='/api/move':
                    if body.get('action')=='rules_table':
                        import rule_catalog
                        return self.send(rule_catalog.payload())
                    try:
                        with connect() as con:result=move_policy.handle(bridge.SESSION,con,CIRCLE,body,WORK/'model-key.dpapi')
                    except (ValueError,TypeError) as e:
                        return self.send({'error':str(e)},400)
                    except Exception as e:
                        import traceback; traceback.print_exc()
                        return self.send({'error':'移帖操作出错：%s' % e},500)
                    return self.send(result)
                if self.path=='/api/post-retention':
                    import post_retention
                    try:
                        with connect() as con:result=post_retention.handle(con,CIRCLE,body)
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path=='/api/auto-identity':
                    import auto_identity
                    try:
                        with connect() as con:result=auto_identity.handle(con,CIRCLE,body)
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path in {'/api/model-usage','/api/credit'}:
                    return self.send({'error':'此本地实例不提供云端计费服务'},404)
                if self.path=='/api/school-models':
                    import school_models
                    try:
                        with connect() as con:result=school_models.handle(con,CIRCLE,WORK/'model-key.dpapi',body)
                    except ValueError as error:return self.send({'error':str(error)},400)
                    except Exception as error:
                        why=model_client._why_of(error) if hasattr(error,'read') else ''
                        return self.send({'error':'模型配置失败，请检查模型能力、地址和密钥'+('：'+why if why else '')},400)
                    return self.send(result)
                if self.path=='/api/model-list':
                    import school_models
                    try:
                        with connect() as con:
                            result=school_models.handle(con,CIRCLE,WORK/'model-key.dpapi',dict(body,action='list',purpose='text'))
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path=='/api/model-key':
                    import school_models
                    try:
                        with connect() as con:result=school_models.handle(con,CIRCLE,WORK/'model-key.dpapi',dict(body,action='save',purpose='text'))
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path=='/api/morning-brief' and morning_brief.available(school_id):
                    title=str(registry.info(school_id).get('name') or '')
                    try:
                        with connect() as con:
                            action=body.get('action','status')
                            if action=='accounts':
                                return self.send(morning_brief.accounts(bridge.SESSION,con,CIRCLE))
                            if action=='preview':
                                return self.send(morning_brief.preview(con,CIRCLE,title,body))
                            if action=='preview_status':
                                return self.send(morning_brief.preview_status(body))
                            if action=='save':
                                morning_brief.save(bridge.SESSION,con,CIRCLE,body,title)
                                con.commit()
                            elif action=='upload_qr':
                                morning_brief.upload_qr(con,CIRCLE,body.get('qr'))
                                con.commit()
                            elif action!='status':
                                raise ValueError('每日早报操作无效')
                            return self.send(morning_brief.status(con,CIRCLE,title))
                    except ValueError as error:
                        return self.send({'error':str(error)},400)
                if self.path=='/api/config':
                    scope=str(body.get('scope',''))
                    if scope not in {'model','vision','posting','qa','governance','contact','collector','admin_ai','move','comment','school_profile','notify'} and not (scope.startswith('actor:') and scope[6:].isdigit()):return self.send({'error':'配置类别无效'},400)
                    with connect() as con:
                        row=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(CIRCLE,scope)).fetchone()
                        value=json.loads(row[0]) if row else {}
                        if scope=='posting':value=activity.posting_form(con,CIRCLE)
                        _posting_before=value if scope=='posting' else None
                        _posting_deferred=False
                        if scope=='qa':value=reply_policy.qa_config(bridge.SESSION.uid,value)
                        if scope=='school_profile':
                            # 没保存过就把预置值给他，勾选框默认是勾上的；
                            # 层次用实际判出来的，不然专科学校会看到「本科」被选中。
                            _p=school_profile.load(con,CIRCLE)
                            value={'level':school_level.level(con,CIRCLE),'subjects':_p.get('subjects') or [],'baoyan':bool(_p.get('baoyan')),'confirmed':bool(_p.get('confirmed'))}
                        if scope.startswith('actor:') and scope[6:]!=bridge.SESSION.uid:value={**value,'faq':False,'reply_mode':'short_social'}
                        if body.get('save'):
                            value=body.get('value')
                            if not isinstance(value,dict):return self.send({'error':'配置格式错误'},400)
                            try:
                                if scope=='posting':
                                    if fp.PAUSED:
                                        original=activity.posting_form(con,CIRCLE)
                                        for field in ('enabled','normal_daily_limit','normal_review','start_hour','end_hour'):
                                            if field in original:value[field]=original[field]
                                        if value.get('anonymous_enabled') and not value.get('anonymous_use_admin'):raise ValueError(fp.MESSAGE)
                                    value,_posting_deferred=activity.posting_save(con,CIRCLE,value)
                                    if _posting_before.get('anonymous_enabled') and not value.get('anonymous_enabled'):
                                        import publication_queue
                                        activity.cfg(con,CIRCLE,'posting')
                                        publication_queue.trim_anonymous(con,CIRCLE,0)
                                elif scope=='notify':
                                    import notify
                                    value=notify.clean(value,json.loads(row[0]) if row else {})
                                elif scope=='school_profile':
                                    previous=json.loads(row[0]) if row else {
                                        'level':school_level.level(con,CIRCLE),
                                        'subjects':_p.get('subjects') or [],
                                        'baoyan':bool(_p.get('baoyan')),
                                    }
                                    value=school_profile.clean(value,previous)
                                elif scope=='qa':
                                    value=reply_policy.qa_config(bridge.SESSION.uid,value)
                                    value=reply_policy.require_actor(value)
                                elif scope.startswith('actor:'):value=reply_policy.actor_config(scope[6:],bridge.SESSION.uid,value)
                            except ValueError as e:return self.send({'error':str(e)},400)
                            key=value.pop('api_key',None)
                            if key is not None and scope not in {'model','vision'}:return self.send({'error':'密钥只能在模型配置中保存'},400)
                            if scope in ('model','vision'):
                                if key or value.get('key'):
                                    return self.send({'error':'请使用模型配置页保存密钥'},400)
                                previous=activity.cfg(con,CIRCLE,scope)
                                if any(value.get(k) != previous.get(k) for k in ('provider','base_url','model')):
                                    return self.send({'error':'请使用模型配置页更改服务商、请求地址或模型'},400)
                            con.execute('INSERT OR REPLACE INTO settings VALUES (?,?,?)',(CIRCLE,scope,json.dumps(value,ensure_ascii=False)))
                            # 配置留痕要记「改了什么」，不能只记「保存了哪个类别」——
                            # 圈主问「谁把发帖额度改了」时，光有「保存配置：posting」查不出来。
                            try:
                                _old=_posting_before if scope=='posting' else (json.loads(row[0]) if row else {})
                                _logged=activity.posting_form(con,CIRCLE) if scope=='posting' else value
                                _diff=[]
                                for _k in sorted(set(_old)|set(_logged)):
                                    if _k in ('api_key','key'):continue
                                    _a=_old.get(_k);_b=_logged.get(_k)
                                    if _a==_b:continue
                                    _fmt=lambda x:json.dumps(x,ensure_ascii=False)[:30]
                                    _diff.append('%s: %s → %s'%(_k,_fmt(_a),_fmt(_b)))
                                _note=('改动：'+'；'.join(_diff[:12])) if _diff else '（无变化）'
                            except Exception:
                                _note='（无法比对）'
                            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),'保存配置：'+scope+'｜'+_note))
                        # 这段必须留在 with connect() 里面：con 一关就不能再查库了。
                        if scope in {'model','vision'}:
                            if scope=='vision':value['key_saved']=(WORK/'vision-key.dpapi').exists()
                            else:
                                _ks=activity.cfg(con,CIRCLE,'model');_ks.update(value)
                                value['key_saved']=model_client.key_ready(WORK/'model-key.dpapi',_ks)
                            if scope=='model':value['saved_providers']=[k for k in model_client.PROVIDERS if model_client.key_file(WORK/'model-key.dpapi',k).exists()]
                        if scope=='posting':value=activity.posting_form(con,CIRCLE)
                    return self.send({'value':value,'execution_enabled':False,'next_cycle':_posting_deferred})
                if self.path == '/api/content-monitor':
                    import content_monitor
                    import notification_registry
                    import notify
                    import private_binding
                    action = body.get('action')
                    try:
                        with connect() as con:
                            if action in ('save', 'toggle'):
                                con.execute('BEGIN IMMEDIATE')
                            registry_state = notification_registry.load(con, CIRCLE, notify.load(con, CIRCLE))
                            value = content_monitor.load(con, CIRCLE)
                            if action in ('save', 'toggle'):
                                if action == 'toggle':
                                    enabled, rules = body.get('enabled'), value['rules']
                                    destination = value.get('destination')
                                else:
                                    enabled, rules = value['enabled'], body.get('rules')
                                    destination = body.get('destination')
                                    if destination == '':
                                        destination = None
                                if action == 'save' or enabled:
                                    content_monitor.validate_destination(
                                        con, CIRCLE, registry_state, destination, enabled,
                                    )
                                value = content_monitor.save(con, CIRCLE, enabled, rules, destination)
                            elif action != 'status':
                                return self.send({'error': '未知操作'}, 400)
                            public = notification_registry.public(registry_state)
                            for bot in public['bots']:
                                bot['private_bound'] = bool(private_binding.target(con, CIRCLE, bot['id']))
                        return self.send({'value': value, 'groups': public['groups'],
                                          'bots': public['bots']})
                    except ValueError as exc:
                        return self.send({'error': str(exc)}, 400)
                if self.path == '/api/notification-registry':
                    import notification_registry as notifications
                    import private_binding
                    import notify
                    import content_monitor
                    action = body.get('action')
                    try:
                        with connect() as con:
                            if action in ('remove_group', 'remove_bot', 'unpair', 'pair_setup', 'pair_code'):
                                con.execute('BEGIN IMMEDIATE')
                            state = notifications.load(con, CIRCLE, notify.load(con, CIRCLE))
                            if action == 'add_bot':
                                def verify(appid, secret):
                                    ok, raw = notify._post_json(
                                        notify.QQ_BASE + '/app/getAppAccessToken',
                                        {'appId': appid, 'clientSecret': secret},
                                    )
                                    return ok and bool(json.loads(raw).get('access_token'))
                                _bot_name = body.get('name')
                                if not _bot_name:
                                    try:
                                        _got, _ = notify.qq_bot_name(
                                            body.get('appid'), body.get('secret'))
                                        _bot_name = _got or ''
                                    except Exception:
                                        _bot_name = ''
                                notifications.add_bot(
                                    state, body.get('appid'), body.get('secret'),
                                    _bot_name, verify,
                                )
                            elif action == 'add_group':
                                def _verify_group(channel):
                                    ok, err = notify._qq(channel, '本群已绑定')
                                    if not ok:
                                        print(f'[qq-add-group] circle={CIRCLE} bot={channel.get("appid")} err={err}', flush=True)
                                        raise ValueError('群绑定校验失败：' + (err or '未知错误'))
                                    return True
                                notifications.add_group(
                                    state, str(body.get('bot_id') or ''),
                                    body.get('openid'), body.get('name'),
                                    _verify_group,
                                )
                            elif action == 'remove_group':
                                selected = content_monitor.load(con, CIRCLE).get('destination')
                                removed = notifications.remove_group(
                                    state, str(body.get('id') or ''), {selected},
                                )
                                old = notify.load(con, CIRCLE)
                                remaining = [channel for channel in old['channels']
                                             if not (channel.get('type') == 'qq'
                                                     and channel.get('appid') == removed['appid']
                                                     and channel.get('group') == removed['group'])]
                                if len(remaining) != len(old['channels']):
                                    old['channels'] = remaining
                                    old['enabled'] = old['enabled'] and bool(remaining)
                                    notifications.save_legacy(con, CIRCLE, notify.SCOPE, old)
                            elif action == 'remove_bot':
                                bot = str(body.get('id') or '')
                                selected = content_monitor.load(con, CIRCLE).get('destination')
                                in_use = {bot} if selected == content_monitor.PRIVATE_PREFIX + bot else set()
                                notifications.remove_bot(state, bot, in_use)
                                private_binding.clear(con, CIRCLE, bot)
                            elif action in ('pair_setup', 'pair_code'):
                                bot = str(body.get('id') or '')
                                if bot not in state['bots']:
                                    raise ValueError('请选择本校机器人')
                                bot_config = state['bots'][bot]
                                if not bot_config.get('callback_key'):
                                    bot_config['callback_key'] = secrets.token_urlsafe(24)
                                    notifications.save(con, CIRCLE, state)
                                origin=os.environ.get('HUYOU_PUBLIC_ORIGIN','')
                                if not origin:
                                    return self.send({'error':'请配置可接收回调的 HTTPS 地址'},400)
                                callback = (origin+'/api/qq-pair/'
                                            + SCHOOL_ID + '/' + bot + '/' + bot_config['callback_key'])
                                if action == 'pair_setup':
                                    con.commit()
                                    return self.send({'callback': callback})
                                code = private_binding.issue(con, CIRCLE, bot)
                                con.commit()
                                return self.send({'code': code,
                                                  'expires_in': 600, 'callback': callback})
                            elif action == 'pair_status':
                                identity = str(body.get('id') or '')
                                code = str(body.get('code') or '').strip()
                                prefix = SCHOOL_ID + '.'
                                raw_code = code[len(prefix):] if code.startswith(prefix) else code
                                if identity not in state['bots'] or len(raw_code) not in (4, 16):
                                    return self.send({'state': 'invalid'})
                                return self.send({'state': private_binding.status(con, CIRCLE, identity, raw_code)})
                            elif action in {'rename_bot', 'rename_group', 'refresh_bot_name'}:
                                items = state['groups'] if action == 'rename_group' else state['bots']
                                identity = str(body.get('id') or '')
                                if identity not in items:
                                    raise ValueError('本校没有这条配置')
                                item = items[identity]
                                if action == 'refresh_bot_name':
                                    name, _ = notify.qq_bot_name(identity, item['secret'])
                                    if not name:
                                        raise ValueError('QQ 没有返回机器人名称，请手动改名')
                                    name = name.strip()[:60]
                                else:
                                    name = body.get('name')
                                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
                                    raise ValueError('名称须为 1 至 60 个字符')
                                item['name'] = name.strip()
                            elif action == 'set_routes':
                                routes = body.get('routes')
                                if not isinstance(routes, dict) or set(routes) - set(notifications.OPERATIONS):
                                    raise ValueError('通知设置格式错误')
                                state['routes'] = {}
                                for event, route in routes.items():
                                    if not isinstance(route, dict):
                                        raise ValueError('通知接收方格式错误')
                                    notifications.set_route(
                                        state, event, route,
                                        lambda bot: private_binding.target(con, CIRCLE, bot),
                                    )
                                old = notify.load(con, CIRCLE)
                                if old.get('report_period') in routes:
                                    old['report_period'] = 'off'
                                    notifications.save_legacy(con, CIRCLE, notify.SCOPE, old)
                            elif action == 'set_route':
                                route = body.get('route')
                                if route is not None and not isinstance(route, dict):
                                    raise ValueError('通知接收方格式错误')
                                event = str(body.get('event') or '')
                                notifications.set_route(
                                    state, event, route,
                                    lambda bot: private_binding.target(con, CIRCLE, bot),
                                )
                                old = notify.load(con, CIRCLE)
                                if event in {'daily', 'weekly', 'monthly'} and old.get('report_period') == event:
                                    old['report_period'] = 'off'
                                    notifications.save_legacy(con, CIRCLE, notify.SCOPE, old)
                            elif action == 'unpair':
                                bot = str(body.get('id') or '')
                                if bot not in state['bots']:
                                    raise ValueError('请选择本校机器人')
                                selected = content_monitor.load(con, CIRCLE).get('destination')
                                if (selected == content_monitor.PRIVATE_PREFIX + bot
                                        or any(route == {'type': 'private', 'id': bot}
                                               for route in state.get('routes', {}).values())):
                                    raise ValueError('请先关闭或更换该机器人的私信通知')
                                private_binding.clear(con, CIRCLE, bot)
                            elif action != 'status':
                                return self.send({'error': '未知操作'}, 400)
                            if action != 'status':
                                notifications.save(con, CIRCLE, state)
                            result = notifications.public(state)
                            for bot in result['bots']:
                                bot['private_bound'] = bool(private_binding.target(con, CIRCLE, bot['id']))
                                if bot['private_bound']:
                                    bot['verified'] = True
                        return self.send(result)
                    except ValueError as exc:
                        return self.send({'error': str(exc)}, 400)
                if self.path=='/api/notify':
                    import notify
                    action=str(body.get('action') or 'test')
                    with connect() as con:
                        if action=='status':
                            value=notify.load(con,CIRCLE)
                            return self.send({'value':notify.public(value),'recent':notify.recent(con,CIRCLE)})
                        if action=='save':
                            value=body.get('value')
                            if not isinstance(value,dict):return self.send({'error':'配置格式错误'},400)
                            try:value=notify.save(con,CIRCLE,value)
                            except ValueError as e:return self.send({'error':str(e)},400)
                            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),'保存配置：notify'))
                            con.commit()
                            return self.send({'value':notify.public(value)})
                        if action=='qq_save_credentials':
                            try:value=notify.save_credentials(con,CIRCLE,body.get('appid'),body.get('secret'))
                            except ValueError as e:return self.send({'error':str(e)},400)
                            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),'保存 QQ 机器人凭据'))
                            con.commit()
                            return self.send({'value':notify.public(value)})
                        if action=='qq_bind_group':
                            try:value=notify.bind_group(con,CIRCLE,body.get('group'),body.get('enabled') is not False)
                            except ValueError as e:return self.send({'error':str(e)},400)
                            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),'绑定 QQ 通知群'))
                            con.commit()
                            return self.send({'value':notify.public(value)})
                        if action=='test':
                            try:result=notify.test(con,CIRCLE)
                            except ValueError as e:return self.send({'error':str(e)},400)
                            if result.get('ok'):return self.send(result)
                            return self.send({'error':result.get('error') or '没有发送成功，请检查配置','results':result.get('results') or []},400)
                    return self.send({'error':'未知操作'},400)
                if self.path=='/api/qa':
                    action=str(body.get('action') or 'pending')
                    try:
                        if action=='pending':
                            with connect() as con:return self.send({'items':qa_engine.pending(con,CIRCLE)})
                        if action=='approve':
                            with connect() as con:ok,why=qa_engine.approve(bridge.SESSION,con,CIRCLE,bridge.SESSION.uid,body.get('feed',''))
                            return self.send({'ok':ok,'detail':'' if ok else why})
                        if action=='skip':
                            with connect() as con:qa_engine.skip(con,CIRCLE,body.get('feed',''))
                            return self.send({'ok':True})
                        return self.send({'error':'未知操作'},400)
                    except (ValueError,TypeError) as e:
                        return self.send({'error':str(e)},400)
                if self.path=='/api/logs':
                    category=str(body.get('category',''))
                    if category not in {'posting','qa','interaction','governance','configuration','knowledge'}:return self.send({'error':'记录类别错误'},400)
                    offset=body.get('offset',0)
                    if type(offset) is not int or offset<0 or offset>1000000:
                        return self.send({'error':'分页位置无效'},400)
                    view=str(body.get('view') or body.get('scope') or '').strip()
                    if view not in {'','publish_only','move_only','qq_share'}:
                        return self.send({'error':'过滤视图无效'},400)
                    extra_sql=''
                    if view=='publish_only':
                        extra_sql=(
                            " AND json_valid(detail)"
                            " AND COALESCE(json_extract(detail,'$.action'),'') NOT LIKE '%刷新%'"
                            " AND (COALESCE(json_extract(detail,'$.feed_id'),'')!=''"
                            " OR COALESCE(json_extract(detail,'$.feed'),'')!=''"
                            " OR COALESCE(json_extract(detail,'$.url'),'')!=''"
                            " OR json_extract(detail,'$.action') IN ('发布帖子','匿名发布','正常发布','排期发布','发帖准备','发帖未完成'))"
                        )
                    elif view=='move_only':
                        extra_sql=" AND json_valid(detail) AND json_extract(detail,'$.action') IN ('move','unlink')"
                    elif view=='qq_share':
                        extra_sql=" AND json_valid(detail) AND (COALESCE(json_extract(detail,'$.action'),'') LIKE '%转发%' OR COALESCE(json_extract(detail,'$.action'),'') LIKE '%qq_share%')"
                    with closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True, timeout=3)) as con:
                        con.execute('BEGIN')
                        rows=con.execute('SELECT id,at,detail FROM events WHERE circle=? AND category=?'+extra_sql+' ORDER BY id DESC LIMIT 101 OFFSET ?',(CIRCLE,category,offset)).fetchall()
                        has_more=len(rows)>100
                        rows=rows[:100]
                        if category=='posting':
                            import posting_record_delete
                            admin=_restore_admin_session()
                            items=posting_record_delete.records(con,CIRCLE,rows,admin)
                        else:
                            items=[dict(zip(['id','at','detail'],r)) for r in rows]
                    return self.send({'items':items,'hasMore':has_more})
                if self.path=='/api/admin':
                    if not bridge.configured() or not bridge.SESSION.authorized:
                        return self.send({'error':'请重新授权管理员账号'},401)
                    bridge.SESSION.restore()
                    cv=bridge.SESSION.cookies()
                    r=bridge.SESSION.core('/v6/users/show_reduced',{'user_id':cv.get('pchypp',''),'log_user_id':cv.get('pchypp','')},post=True)
                    if r.get('status')!=100000:return self.send({'error':'管理员授权需要更新'},401)
                    u=r.get('data') or {}
                    uid=str(u.get('userId',''))
                    with connect() as con:row=con.execute('SELECT tags,description FROM personas WHERE circle=? AND identity=?',(CIRCLE,uid)).fetchone()
                    return self.send({'id':uid,'name':u.get('userName','管理员'),'avatar':u.get('avatar',''),'admin':True,'tags':row[0] if row else '', 'persona':row[1] if row else ''})
                if self.path=='/api/knowledge/preview':
                    try:
                        with connect() as con:result=knowledge.preview(con,CIRCLE,body.get('question',''))
                    except ValueError as e:return self.send({'error':str(e)},400)
                    return self.send(result)
                if self.path=='/api/knowledge/delete':
                    uid=str(body.get('id',''))
                    with connect() as con:
                        old=con.execute('SELECT question FROM knowledge WHERE id=? AND circle=?',(uid,CIRCLE)).fetchone()
                        if not old:return self.send({'error':'资料不存在'},404)
                        con.execute('DELETE FROM knowledge WHERE id=? AND circle=?',(uid,CIRCLE))
                        collector.schema(con);con.execute('DELETE FROM knowledge_meta WHERE id=? AND circle=?',(uid,CIRCLE))
                        knowledge_freshness.schema(con)
                        con.execute('DELETE FROM knowledge_validity WHERE id=? AND circle=?',(uid,CIRCLE))
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'knowledge',int(time.time()),json.dumps({'action':'删除资料','question':old[0],'result':'完成'},ensure_ascii=False)))
                    return self.send({'saved':True})
                if self.path=='/api/knowledge/list':
                    with connect() as con:
                        rows=con.execute('SELECT id,question,answer,source,updated FROM knowledge WHERE circle=? ORDER BY updated DESC',(CIRCLE,)).fetchall()
                        validity=knowledge_freshness.load(con,CIRCLE)
                    items=[dict(zip(['id','q','a','source','updated'],r)) for r in rows]
                    if validity is not None:
                        for item in items:
                            item.update(knowledge_freshness.describe(validity.get(item['id']),item['q'],item['a']))
                    return self.send({'items':items})
                if self.path=='/api/knowledge/save':
                    q=str(body.get('q','')).strip();a=str(body.get('a','')).strip();source=str(body.get('source','')).strip()
                    if not q or not a or not source or len(q)>500 or len(a)>10000 or len(source)>2000:return self.send({'error':'请填写问题、答案及依据；内容超过长度限制'},400)
                    uid=str(body.get('id') or secrets.token_hex(16))
                    validity=None
                    try:validity=knowledge_freshness.normalize(body,q,a)
                    except ValueError as e:return self.send({'error':str(e)},400)
                    with connect() as con:
                        if body.get('id') and not con.execute('SELECT 1 FROM knowledge WHERE id=? AND circle=?',(uid,CIRCLE)).fetchone():return self.send({'error':'资料不存在'},404)
                        con.execute('INSERT INTO knowledge VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET question=excluded.question,answer=excluded.answer,source=excluded.source,updated=excluded.updated',(uid,CIRCLE,q,a,source,int(time.time())))
                        if validity is not None:knowledge_freshness.write(con,CIRCLE,uid,validity)
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'knowledge',int(time.time()),json.dumps({'action':'修改资料' if body.get('id') else '新增资料','question':q,'source':source,'result':'完成'},ensure_ascii=False)))
                    return self.send({'saved':True,'id':uid})
                if self.path=='/api/identity-switch':
                    import identity_switch
                    action=body.get('action','status')
                    def switch_access():
                        return registry.access(SCHOOL_ID)['active']
                    try:
                        with connect() as con:
                            if action=='preview':result=identity_switch.preview(bridge.SESSION,con,CIRCLE)
                            elif action=='retry_preview':result=identity_switch.retry_preview(bridge.SESSION,con,CIRCLE,str(body.get('actor') or ''),str(body.get('field') or ''),str(body.get('plan') or ''))
                            elif action=='start':result=identity_switch.start(bridge.SESSION,con,CIRCLE,str(body.get('id') or ''),connect,switch_access)
                            elif action=='status':result=identity_switch.status(con,CIRCLE)
                            elif action=='records':result=identity_switch.records(con,CIRCLE)
                            else:raise ValueError('操作无效')
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path=='/api/nickname-batch':
                    import nickname_batch
                    action=body.get('action','status')
                    def nickname_access():
                        return registry.access(SCHOOL_ID)['active']
                    try:
                        with connect() as con:
                            if action=='preview':result=nickname_batch.preview(bridge.SESSION,con,CIRCLE)
                            elif action=='start':result=nickname_batch.start(bridge.SESSION,con,CIRCLE,str(body.get('id') or ''),connect,nickname_access)
                            elif action=='status':result=nickname_batch.status(con,CIRCLE)
                            else:raise ValueError('操作无效')
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path=='/api/avatar-batch':
                    import avatar_batch
                    action=body.get('action','status')
                    def batch_access():
                        return registry.access(SCHOOL_ID)['active']
                    try:
                        with connect() as con:
                            if action=='preview':result=avatar_batch.preview(bridge.SESSION,con,CIRCLE)
                            elif action=='start':result=avatar_batch.start(bridge.SESSION,con,CIRCLE,str(body.get('id') or ''),connect,batch_access)
                            elif action=='status':result=avatar_batch.status(con,CIRCLE)
                            else:raise ValueError('操作无效')
                    except ValueError as error:return self.send({'error':str(error)},400)
                    return self.send(result)
                if self.path=='/api/keyword-image':
                    import io as _kio
                    from PIL import Image as _KImg
                    data=body.get('data')
                    if not isinstance(data,str) or not data:return self.send({'error':'没有收到图片'},400)
                    try:raw=base64.b64decode(data)
                    except Exception:return self.send({'error':'图片读取失败'},400)
                    if len(raw)>8*1024*1024:return self.send({'error':'图片太大，请控制在 8MB 以内'},413)
                    try:
                        im=_KImg.open(_kio.BytesIO(raw)).convert('RGB')
                    except Exception:return self.send({'error':'不是可用的图片'},400)
                    if im.width>2400 or im.height>2400:im.thumbnail((2400,2400),_KImg.LANCZOS)
                    folder=Path((_data_home() + '/school/assets/keyword'))/str(CIRCLE)
                    folder.mkdir(parents=True,exist_ok=True)
                    name=secrets.token_hex(8)+'.jpg'
                    out=folder/name;q=88
                    while q>=50:
                        im.save(out,'JPEG',quality=q,optimize=True)
                        if out.stat().st_size<=800*1024:break
                        q-=8
                    return self.send({'name':name,'url':'/kw-image/'+name,'width':im.width,'height':im.height,'bytes':out.stat().st_size})
                if self.path=='/api/avatar-upload':
                    import io as _io, zipfile as _zip
                    from PIL import Image as _Img
                    blobs=[]
                    zdata=body.get('zip');items=body.get('items')
                    if isinstance(zdata,str) and zdata:
                        try:
                            zraw=base64.b64decode(zdata)
                        except Exception:
                            return self.send({'error':'压缩包读取失败'},400)
                        if len(zraw)>8*1024*1024:return self.send({'error':'压缩包太大，请控制在 8MB 以内'},413)
                        try:
                            with _zip.ZipFile(_io.BytesIO(zraw)) as z:
                                names=[n for n in z.namelist() if not n.endswith('/')]
                                if len(names)>50:return self.send({'error':'压缩包内最多 50 张'},400)
                                total=0
                                for n in names:
                                    d=z.read(n);total+=len(d)
                                    if total>20*1024*1024:return self.send({'error':'压缩包内容太大'},413)
                                    blobs.append(d)
                        except Exception:
                            return self.send({'error':'压缩包解析失败，请确认是 zip 文件'},400)
                    elif isinstance(items,list):
                        for it in items[:20]:
                            try:
                                blobs.append(base64.b64decode(str((it or {}).get('data') or '')))
                            except Exception:
                                continue
                    else:
                        return self.send({'error':'没有收到图片'},400)
                    if not blobs:return self.send({'error':'没有可用图片'},400)
                    if len(blobs)>20:return self.send({'error':'一次最多 20 张'},400)
                    inc=Path((_data_home() + '/school/assets/avatars/incoming'))
                    inc.mkdir(parents=True,exist_ok=True)
                    ok=0;fail=0
                    with connect() as con:
                        con.execute('CREATE TABLE IF NOT EXISTS avatar_uploads(id TEXT PRIMARY KEY,school TEXT,file TEXT,bytes INTEGER,created INTEGER,state TEXT,note TEXT DEFAULT "",reviewed INTEGER DEFAULT 0,code TEXT DEFAULT "")')
                        for raw in blobs:
                            try:
                                im=_Img.open(_io.BytesIO(raw)).convert('RGB')
                                w,h=im.size;side=min(w,h)
                                im=im.crop(((w-side)//2,(h-side)//2,(w+side)//2,(h+side)//2)).resize((200,200),_Img.LANCZOS)
                                uid=secrets.token_hex(8)
                                out=inc/(uid+'.jpg');q=82
                                while q>=40:
                                    im.save(out,'JPEG',quality=q,optimize=True)
                                    if out.stat().st_size<=8000:break
                                    q-=8
                                con.execute('INSERT OR REPLACE INTO avatar_uploads(id,school,file,bytes,created,state) VALUES(?,?,?,?,?,?)',(uid,SCHOOL_ID,uid+'.jpg',out.stat().st_size,int(time.time()),'pending'))
                                ok+=1
                            except Exception:
                                fail+=1
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),json.dumps({'action':'上传头像','count':ok,'failed':fail,'result':'待审核'},ensure_ascii=False)))
                    return self.send({'saved':ok,'failed':fail,'total':len(blobs)})
                if self.path=='/api/avatar-link':
                    import avatar_link
                    try:
                        got=avatar_link.fetch(body.get('url'))
                    except ValueError as _e:
                        return self.send({'error':str(_e)},400)
                    with connect() as con:
                        saved,failed=avatar_link.save(got['blobs'],con,SCHOOL_ID,CIRCLE,int(time.time()))
                    return self.send({'saved':saved,'failed':failed+got.get('failed',0),'total':got['total'],'note':('图片太多，只取了前 %d 张'%len(got['blobs'])) if got.get('truncated') else ''})
                if self.path=='/api/avatar-pool':
                    now=int(time.time())
                    if _POOL_CACHE['items'] and now-_POOL_CACHE['at']<60:
                        return self.send({'items':_POOL_CACHE['items'],'total':len(_POOL_CACHE['items'])})
                    items=[]
                    try:
                        rows=sqlite3.connect(('file:' + _data_home() + '/registry/registry.sqlite3?mode=ro'),uri=True,timeout=3).execute("SELECT code,file FROM avatar_pool WHERE state='ok' ORDER BY code").fetchall()
                    except Exception:
                        rows=[]
                    for code,f in rows:
                        raw=None
                        for d in ('thumb','pool'):
                            try:
                                raw=(Path((_data_home() + '/school/assets/avatars'))/d/str(f)).read_bytes()
                                break
                            except Exception:
                                continue
                        if raw is None:
                            continue
                        items.append({'code':str(code),'url':'/avatar/'+str(f),'data':'data:image/jpeg;base64,'+base64.b64encode(raw).decode()})
                    _POOL_CACHE.update(at=now,items=items)
                    return self.send({'items':items,'total':len(items)})
                if self.path=='/api/avatar-apply':
                    code=str(body.get('code') or '');uid=str(body.get('id') or '')
                    if not code.isdigit() or not uid.isdigit():return self.send({'error':'参数无效'},400)
                    p=Path((_data_home() + '/school/assets/avatars/pool'))/(code+'.jpg')
                    if not p.exists():return self.send({'error':'这张头像不存在'},404)
                    users=anonymous_identity.users(bridge.SESSION,CIRCLE)
                    if uid not in {str(user.get('userId')) for user in users}:
                        return self.send({'error':'账号不属于本圈填充身份'},403)
                    import avatar_batch
                    if uid==str(bridge.SESSION.uid):return self.send({'error':'不允许修改管理员头像'},403)
                    if avatar_batch.RUN.locked():return self.send({'error':'批量更换头像处理中，请完成后再操作'},409)
                    with connect() as con:
                        if avatar_batch.used_today(con,CIRCLE,uid):return self.send({'error':'该填充账号今日已修改或尝试修改头像，请明日再试'},400)
                    try:
                        r=persona_custom.avatar_upload(bridge.SESSION,CIRCLE,uid,p.read_bytes())
                    except Exception as error:
                        return self.send({'error':'上传失败：'+str(error)[:80]},502)
                    if r.get('status')!=100000:
                        return self.send({'error':'平台拒绝：'+str(r.get('desc') or r.get('status'))},502)
                    with connect() as con:
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),json.dumps({'action':'更换头像','actor':uid,'code':code,'result':'完成'},ensure_ascii=False)))
                    return self.send({'saved':True,'code':code,'id':uid})
                if self.path=='/api/identities' and body.get('action') in {'mute','comment_mute','interact','long_term','active','cap'}:
                    action=body['action']
                    if action in {'active','cap'}:return self.send({'error':'活跃账号功能已下线'},410)
                    uid=str(body.get('id') or '')
                    on=body.get('muted')
                    if not uid.isdigit() or not isinstance(on,bool):return self.send({'error':'账号或开关无效'},400)
                    users=anonymous_identity.users(bridge.SESSION,CIRCLE)
                    if uid not in {str(user.get('userId')) for user in users}:
                        return self.send({'error':'账号不属于本圈填充身份'},403)
                    with connect() as con:
                        if action in {'mute','interact'}:
                            tasks.set_muted(con,CIRCLE,uid,on)
                            if on:
                                for job, in con.execute("SELECT id FROM posting_queue WHERE circle=? AND actor=? AND kind='normal' AND state IN ('scheduled','pending_review')",(CIRCLE,uid)).fetchall():
                                    con.execute("UPDATE posting_queue SET state='cancelled',value=json_set(value,'$.cancel_reason',?,'$.cancelled_at',?) "
                                                "WHERE circle=? AND id=? AND state IN ('scheduled','pending_review')",
                                                ('圈主设为不参与自动发帖，账号 '+uid,int(time.time()),CIRCLE,job))
                                    if con.execute("SELECT 1 FROM sqlite_master WHERE name='content_fingerprints'").fetchone():
                                        con.execute('DELETE FROM content_fingerprints WHERE id=?',(str(job),))
                                    con.execute("UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL WHERE circle=? AND state='drafted' AND job=?",(CIRCLE,job))
                        if action in {'comment_mute','interact'}:
                            actor_preferences.set_comment_mute(con,CIRCLE,uid,on)
                        if action=='long_term':
                            actor_preferences.set_long_term(con,CIRCLE,uid,on)
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),json.dumps({'action':{'mute':'自动发帖排除','comment_mute':'普通评论排除','interact':'不参与互动','long_term':'长期人设'}[action],'actor':uid,'muted':on},ensure_ascii=False)))
                    return self.send({'saved':True,'id':uid,'muted':on})
                if self.path=='/api/identities':
                    try:
                        with upstream_guard.interactive():
                            users=anonymous_identity.users(bridge.SESSION,CIRCLE,minimum=0,require_fresh=True)
                    except _upstream_http_error:
                        raise
                    except Exception as error:
                        return self.send({'error':'暂时无法读取账号：%s'%type(error).__name__},502)
                    with connect() as con:
                        persona_templates.seed(con,CIRCLE,users)
                        saved={row[0]:row[1:] for row in con.execute('SELECT identity,tags,description FROM personas WHERE circle=?',(CIRCLE,))}
                        muted=tasks.muted_actors(con,CIRCLE)
                        comment_muted=actor_preferences.comment_mutes(con,CIRCLE)
                        long_term=actor_preferences.long_term(con,CIRCLE)
                        genders=actor_preferences.genders(con,CIRCLE,[u['userId'] for u in users if u.get('userId')])
                    items=[]
                    for u in users:
                        uid=str(u.get('userId',''));p=saved.get(uid,('',''))
                        avatar=str(u.get('avatar') or '')
                        if avatar.startswith('http://'):avatar='https://'+avatar[7:]
                        if not avatar.startswith('https://'):avatar=''
                        items.append({'id':uid,'name':u.get('userName',''),'avatar':avatar,'tags':p[0],'persona':p[1],'synced':True,'mute':uid in muted,'comment_mute':uid in comment_muted,'long_term':uid in long_term,'gender':genders.get(uid,'')})
                    return self.send({'items':items,'synced_at':int(time.time()),'circle_id':CIRCLE})
                if self.path=='/api/persona-templates':return self.send(persona_templates.catalog())
                if self.path=='/api/persona-lib' and body.get('action') in {'custom_once','custom_preview','custom_apply','custom_image_key'}:
                    if not persona_custom.ENABLED:
                        return self.send({'error':'账号定制暂未开放'},403)
                    try:
                        with connect() as con:
                            result=persona_custom.handle(con,bridge.SESSION,CIRCLE,WORK/'model-key.dpapi',body)
                    except ValueError as error:
                        return self.send({'error':str(error)},400)
                    except Exception:
                        errlog.note('账号定制请求失败')
                        return self.send({'error':'定制请求未完成，请同步账号资料后核对'},502)
                    return self.send(result)
                if self.path=='/api/persona-lib':
                    try:
                        with connect() as con:result=persona_lib.handle(con,CIRCLE,body,WORK/'model-key.dpapi',connect=connect,school=registry.info(SCHOOL_ID)['name'])
                    except (ValueError,TypeError) as e:return self.send({'error':str(e)},400)
                    act=str(body.get('action') or 'list')
                    if act in {'save','delete','apply'}:
                        anonymous_identity.invalidate_users(CIRCLE)
                        try:
                            with connect() as audit:audit.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'configuration',int(time.time()),json.dumps({'action':'人物设定库·'+act,'id':str(body.get('id') or ''),'ids':body.get('ids') or [],'result':'完成'},ensure_ascii=False)))
                        except Exception:errlog.note('配置变更没写进审计记录')
                    return self.send(result)
                if self.path=='/api/persona':
                    uid=str(body.get('id',''));tags=str(body.get('tags','')).strip();desc=str(body.get('persona','')).strip()
                    gender=body.get('gender')
                    if gender is not None and gender not in ('男','女'):return self.send({'error':'请选择男或女'},400)
                    if not uid.isdigit() or len(tags)>200 or (not desc and gender is None) or len(desc)>5000:return self.send({'error':'人设需要1–5000字，标签不超过200字'},400)
                    try:
                        users=anonymous_identity.users(bridge.SESSION,CIRCLE,minimum=0)
                    except Exception as error:
                        return self.send({'error':'暂时无法读取账号：%s'%str(error)[:100]},502)
                    ids={str(u.get('userId')) for u in users if u.get('userId')}
                    if uid!=bridge.SESSION.uid and uid not in ids:return self.send({'error':'账号不属于当前圈子或授权失效'},403)
                    if gender is not None and uid not in ids:
                        return self.send({'error':'只能设置本圈填充账号的性别'},403)
                    with connect() as con:
                        con.execute('INSERT OR REPLACE INTO personas VALUES (?,?,?,?)',(CIRCLE,uid,tags,desc))
                        if gender is not None:
                            actor_preferences.schema(con)
                            con.execute('INSERT INTO actor_genders VALUES (?,?,?) ON CONFLICT(circle,identity) DO UPDATE SET gender=excluded.gender',(CIRCLE,uid,gender))
                    anonymous_identity.invalidate_users(CIRCLE)
                    return self.send({'saved':True})
                return self.send({'error':'not found'},404)
        except _upstream_http_error as exc:
            if exc.code==403:
                return self.send({'error':'狐友平台拒绝本次请求（HTTP 403），无法确认登录状态或操作结果。'},502)
            return self.send({'error':'上游服务响应异常（HTTP %d）'%exc.code},502)
        except Exception as e:
            import traceback
            errlog.note('连接或保存失败：'+type(e).__name__)
            return self.send({'error':'连接或保存失败，请检查本地配置及服务授权'},502)


def background_collect():
    global _LIBRARY_MAINTAINED_AT
    upstream_guard.startup_wait(SCHOOL_ID)
    while True:
        access=registry.access(SCHOOL_ID) if CIRCLE else {}
        if not (CIRCLE and access.get('active') and bridge.SESSION.authorized):
            time.sleep(30)
            continue
        if CIRCLE and access.get('active') and time.monotonic()-_LIBRARY_MAINTAINED_AT>=60 and LOCK.acquire(blocking=False):
            try:
                import material_store
                with connect() as con:
                    hot_topics.schema(con)
                    material_store.maintain_library(con,CIRCLE)
                _LIBRARY_MAINTAINED_AT=time.monotonic()
            except Exception:
                errlog.note('素材库后台整理失败')
            finally:
                LOCK.release()
        try:
            import publication_queue
            with connect() as con:
                publication_queue.recover_stale_submissions(con,CIRCLE)
        except Exception:
            errlog.note('超时提交核对失败')
        online_ok=False
        try:
            import publication_queue
            # 抢不到锁就跳过这一轮：不能干等，等就是整站卡住。
            if LOCK.acquire(blocking=False):
                try:
                    online_ok=publication_queue.online_probe(bridge.SESSION,CIRCLE,SCHOOL_ID)
                finally:
                    LOCK.release()
        except Exception:
            errlog.note('在线状态没记上')
        if not CIRCLE or not bridge.SESSION.authorized or online_ok is not True:
            time.sleep(30);continue

        # 主循环里采集/巡检/素材补货/资料学习都是分钟级，生成原来在末尾，

        # 这里先跑一遍，末尾那次保留（已经有排期的槽位会直接跳过，不会重复生成）。
        try:
            if registry.access(SCHOOL_ID)['active']:
                import publisher as _pub
                with connect() as con:
                    _pub.default_draft_tick(bridge.SESSION, con, CIRCLE, WORK/'model-key.dpapi')
        except Exception as _e:
            print('[draft-early] %s: %s' % (type(_e).__name__, str(_e)[:160]), flush=True)

        try:
            if registry.access(SCHOOL_ID)['active']:
                with connect() as con:
                    anonymous_identity.maintain(bridge.SESSION,con,CIRCLE)
        except Exception:
            errlog.note('匿名身份维护失败')
        try:
            _run_collect = False
            with LOCK:
                with connect() as con:
                    cfg=activity.cfg(con,CIRCLE,'collector');access=registry.access(SCHOOL_ID)
                    last=int(cfg.get('last_scan',0))
                    knowledge_learning.schema(con)
                    pilot_configured = bool(knowledge_learning.state(con,CIRCLE).get('start'))
                    if access['active'] and cfg.get('enabled') and not pilot_configured and time.time()-last>=86400:
                        cfg['last_scan']=int(time.time())
                        con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(CIRCLE,'collector',json.dumps(cfg)))
                        con.commit()
                        _run_collect = True
            if _run_collect:
                with connect() as con:
                    try:collector.handle(bridge.SESSION,con,CIRCLE,{'action':'scan'},WORK/'model-key.dpapi')
                    except Exception:
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'knowledge',int(time.time()),json.dumps({'action':'定时资料采集','result':'失败','reason':'请检查账号授权、模型配置或网络'},ensure_ascii=False)))
        except Exception:errlog.note('圈子采集扫描失败')
        # Accepted source-only default path; the old persona-story generator stays frozen.
        try:
            if registry.access(SCHOOL_ID)['active']:
                with connect() as con:
                    publisher.default_draft_tick(bridge.SESSION,con,CIRCLE,WORK/'model-key.dpapi')
        except Exception as e:
            # 不再静默吞掉：同一个错误 30 分钟内只记一次，避免刷屏
            msg='%s: %s'%(type(e).__name__,str(e)[:200])
            print('[draft] 自动生成失败 %s'%msg,flush=True)
            try:
                import traceback as _tb
                _fr=_tb.extract_tb(e.__traceback__)
                print('[draft] 出错位置: '+' < '.join('%s:%s'%(os.path.basename(f.filename),f.lineno) for f in _fr)[-400:],flush=True)
            except Exception:pass
            try:
                with connect() as con:
                    seen=con.execute("SELECT 1 FROM events WHERE circle=? AND category='posting' AND json_extract(detail,'$.action')='自动生成草稿' AND json_extract(detail,'$.result')='失败' AND at>? LIMIT 1",(CIRCLE,int(time.time())-1800)).fetchone()
                    if not seen:
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'posting',int(time.time()),json.dumps({'action':'自动生成草稿','result':'失败','reason':msg},ensure_ascii=False)));con.commit()
            except Exception:errlog.note('自动生成草稿没写进记录')
        if morning_brief.available(SCHOOL_ID) and CIRCLE and bridge.SESSION.authorized:
            try:
                if registry.access(SCHOOL_ID)['active']:
                    with connect() as con:
                        morning_brief.tick(bridge.SESSION,con,CIRCLE,str(registry.info(SCHOOL_ID).get('name') or ''))
            except Exception:
                errlog.note('每日早报任务失败')
        # 自动评论：到点的任务跑一条就收工。用自己的连接、不持 LOCK，
        # 跟自动巡检一样，避免发评论时把页面请求堵住。
        try:
            if CIRCLE and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                with connect() as con:
                    import comments
                    res=comments.tick(bridge.SESSION,con,CIRCLE)
                if res.get('sent'):
                    print('[comment] %s' % json.dumps(res,ensure_ascii=False),flush=True)
        except Exception:
            errlog.note('自动评论线程出错')
        # 内容巡查：每 8 小时全量扫素材库、已发帖子、已发评论。
        # 用自己的连接、不持 LOCK；按阶段断点续跑，不会一次卡住整个 worker。
        try:
            if CIRCLE and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                with connect() as con:
                    import patrol
                    res=patrol.tick(bridge.SESSION,con,CIRCLE,WORK/'model-key.dpapi')
                if res.get('state') not in ('idle',None) or res.get('deleted_posts') or res.get('deleted_comments'):
                    print('[patrol] %s'%json.dumps(res,ensure_ascii=False),flush=True)
        except Exception as e:
            errlog.note('内容巡查失败 %s'%type(e).__name__)
        # 自动巡检：按设定间隔扫描圈子近期动态，自动判断并移帖（不删帖）。
        # 用自己的连接、不持 LOCK，避免巡检时阻塞页面请求。
        try:
            with connect() as con:
                cfg=move_policy.auto_cfg(con, CIRCLE)
                cfg['interval']=300   # 间隔固定 5 分钟；开不开由「移帖」开关决定
            if CIRCLE and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active'] and cfg.get('enabled',True) and time.time()-int(cfg.get('last',0))>=cfg.get('interval',300):
                with connect() as con:
                    now=int(time.time());cfg['last']=now
                    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(CIRCLE,'move_auto',json.dumps(cfg,ensure_ascii=False)));con.commit()
                try:
                    with connect() as con:
                        res=move_policy.scan_once(bridge.SESSION,con,CIRCLE,WORK/'model-key.dpapi')
                    with connect() as con:
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'governance',int(time.time()),json.dumps({'action':'自动巡检','scanned':res['scanned'],'judged':res['judged'],'moved':res['moved'],'kept':res['kept'],'review':res['review'],'errors':res['errors']},ensure_ascii=False)));con.commit()
                    print('[move] 自动巡检完成 %s' % json.dumps(res,ensure_ascii=False), flush=True)
                except Exception as e:
                    with connect() as con:
                        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(CIRCLE,'governance',int(time.time()),json.dumps({'action':'自动巡检','result':'失败','reason':str(e)[:200]},ensure_ascii=False)));con.commit()
                    print('[move] 自动巡检失败: %s' % e, flush=True)
        except Exception:
            errlog.note('自动巡检线程出错')

        time.sleep(30)

def content_monitor_worker():
    import content_monitor
    import model_client
    import monitor_classifier
    import monitor_feed
    import notification_registry
    import notify
    import operations_delivery
    import publication_queue

    upstream_guard.startup_wait(SCHOOL_ID)
    while True:
        try:
            if CIRCLE and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                with connect() as con:
                    state = notification_registry.load(con, CIRCLE, notify.load(con, CIRCLE))
                    online_file = Path(publication_queue.ONLINE_PATH) / f'{SCHOOL_ID}.json'
                    online = json.loads(online_file.read_text()) if online_file.is_file() else None
                    operations_delivery.tick(con, CIRCLE, state, notify, online, now=time.time())
        except Exception as exc:
            errlog.note('运营通知失败：' + type(exc).__name__)
        try:
            if CIRCLE and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                with connect() as con:
                    config = content_monitor.load(con, CIRCLE)
                    if config['enabled']:
                        accounts = anonymous_identity.users(bridge.SESSION, CIRCLE,minimum=0 if fp.PAUSED else 3)
                        filler_ids = {str(account['userId']) for account in accounts
                                      if account.get('userId')}

                        def deliver(destination, event):
                            state = notification_registry.load(con, CIRCLE, notify.load(con, CIRCLE))
                            route = content_monitor.destination_route(destination)
                            message = (
                                f"【内容监测】{event['author_kind']}\n"
                                f"规则：{event['keyword']}\n"
                                f"判断：{event['reason']}\n"
                                f"原帖：{event['url']}"
                            )
                            return operations_delivery.send_route(con, CIRCLE, state, route, message, notify)

                        content_monitor.scan(
                            con, CIRCLE,
                            monitor_feed.posts_since(bridge.SESSION, CIRCLE, config['since_ms']),
                            monitor_classifier.school_classifier(
                                model_client.call, con, CIRCLE, WORK / 'model-key.dpapi'
                            ),
                            deliver=deliver, filler_ids=filler_ids,
                        )
        except Exception as exc:
            errlog.note('内容监测失败：' + type(exc).__name__)
        try:
            if CIRCLE and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                import qq_post_share
                with connect() as con:
                    qq_post_share.tick(bridge.SESSION, con, CIRCLE)
        except Exception as exc:
            errlog.note('QQ帖子转发失败：' + type(exc).__name__)
        time.sleep(120)


class ExclusiveHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

def start_workers():
    """Manual actions stay available even with the optional scheduler off."""
    if os.environ.get('HUYOU_BACKGROUND') != '1':
        return
    def security_purge():
        while True:
            try:AUTH.purge()
            except Exception:errlog.note('清理过期登录会话失败')
            try:school_auth.AUTH.purge()
            except Exception:errlog.note('清理过期学校会话失败')
            time.sleep(60)
    threading.Thread(target=security_purge,daemon=True).start()
    if os.environ.get('HUYOU_BACKGROUND','0')=='1':threading.Thread(target=background_collect,daemon=True).start()
    if os.environ.get('HUYOU_BACKGROUND', '0') == '1':
        threading.Thread(target=content_monitor_worker, daemon=True).start()
    if os.environ.get('HUYOU_BACKGROUND','0')=='1':
        def learning_worker():
            upstream_guard.startup_wait(SCHOOL_ID)
            while True:
                try:
                    circle=CIRCLE
                    if circle and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                        with connect() as con:
                            knowledge_learning.tick(bridge.SESSION,con,circle,WORK/'model-key.dpapi')
                except Exception:
                    errlog.note('本校资料学习任务暂缓')
                time.sleep(300)
        threading.Thread(target=learning_worker,daemon=True).start()
    if os.environ.get('HUYOU_BACKGROUND','0')=='1':
        def qa_worker():
            upstream_guard.startup_wait(SCHOOL_ID)
            while True:
                try:
                    circle=CIRCLE
                    if circle and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active'] and \
                            school_features.open_for(registry.info(SCHOOL_ID)['beta'],'/api/config',{'scope':'qa'}):
                        with connect() as con:
                            qa_engine.run(bridge.SESSION,con,circle,bridge.SESSION.uid,WORK/'model-key.dpapi')
                except Exception:
                    errlog.note('AI 问答任务暂缓')
                time.sleep(90)
        threading.Thread(target=qa_worker,daemon=True).start()
    if os.environ.get('HUYOU_BACKGROUND','0')=='1':
        def identity_worker():
            # 自动切换人设不能挂在草稿生成轮次里：草稿一旦被锁或模型请求卡住，
            # 整晚都轮不到切换。独立线程只做这一件事。
            upstream_guard.startup_wait(SCHOOL_ID)
            while True:
                try:
                    circle=CIRCLE
                    if circle and bridge.SESSION.authorized and registry.access(SCHOOL_ID)['active']:
                        import auto_identity
                        with connect() as con:
                            auto_identity.tick(bridge.SESSION,con,circle,time.time(),
                                lambda: registry.access(SCHOOL_ID)['active']
                               )
                except Exception:
                    errlog.note('自动切换人设任务暂缓')
                time.sleep(60)
        threading.Thread(target=identity_worker,daemon=True).start()


if __name__=='__main__':
    raise SystemExit('请从项目根目录运行 python run.py')

