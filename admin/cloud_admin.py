"""Standalone HTTPS-proxied platform console; no school or publishing endpoints."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json, os, re, sqlite3, threading, hmac, urllib.parse, http.client, time, html as html_lib
from pathlib import Path
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import admin_auth, platform_admin

ROOT = Path(__file__).parent
DATA = Path(os.environ.get('HUYOU_DATA', (_data_home() + '/admin')))
ADMIN_HOSTS = {h.strip() for h in os.environ.get('HUYOU_ADMIN_HOSTS', 'admin.example.invalid,admin.example.invalid').split(',') if h.strip()}
ADMIN_ORIGINS = {o.strip() for o in os.environ.get('HUYOU_ADMIN_ORIGINS', 'https://admin.example.invalid,https://admin.example.invalid').split(',') if o.strip()}
AUTH = admin_auth.AdminAuth(DATA / 'super-admin-auth.json')
CHANNEL_ADMIN_PORT = 18873
BRIDGE_KEY = DATA / 'u-admin-bridge.key'
CHANNEL_PREVIEW = Path(os.environ.get(
    'HUYOU_CHANNEL_PREVIEW', (_data_home() + '/channel-import/preview/local.json')))
LOCK = threading.RLock()

_EVENTS_READY = False

def connect(readonly=False):
    global _EVENTS_READY
    db_path = os.environ.get('HUYOU_REGISTRY', str(DATA / 'platform.sqlite3'))
    if readonly:
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=30)
        con.execute('PRAGMA busy_timeout=30000')
        return con
    con = sqlite3.connect(db_path, timeout=30)
    con.execute('PRAGMA busy_timeout=30000')
    if not _EVENTS_READY:
        con.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,circle TEXT,category TEXT,at INTEGER,detail TEXT)')
        _EVENTS_READY = True
    return con


def _bridge_call(path, payload=None, cookie=None):
    try:
        key = BRIDGE_KEY.read_text(encoding='utf-8').strip()
    except OSError:
        return None
    conn = http.client.HTTPConnection('127.0.0.1', CHANNEL_ADMIN_PORT, timeout=3)
    headers = {'Content-Type': 'application/json', 'X-Internal-Key': key,
               'X-Forwarded-Proto': 'https', 'Host': 'admin.example.invalid'}
    if cookie:
        headers['Cookie'] = cookie
    try:
        conn.request('POST', path, body=json.dumps(payload or {}).encode(), headers=headers)
        response = conn.getresponse()
        raw = response.read(4096)
        if response.status != 200:
            return None
        data = json.loads(raw.decode() or '{}')
        return data if isinstance(data, dict) else None
    except Exception as e:
        print('[admin] channel bridge failed:', type(e).__name__, flush=True)
        return None
    finally:
        conn.close()


def _channel_token(cookie_header):
    try:
        cookies = SimpleCookie()
        cookies.load(cookie_header or '')
    except Exception:
        return '', ''
    for name in ('__Host-pd_operator', 'pd_operator'):
        if name in cookies:
            return name, cookies[name].value
    return '', ''


def _clear_channel_cookies():
    return [
        '__Host-pd_operator=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0',
        'pd_operator=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0',
    ]


def _ensure_channel_cookie(cookie_header, max_age):
    name, token = _channel_token(cookie_header)
    if name and token:
        checked = _bridge_call('/internal/operator/check', cookie=name + '=' + token)
        if checked and checked.get('valid'):
            return None
    created = _bridge_call('/internal/operator/session', {'ttl': int(max_age)})
    if not created or not created.get('token'):
        return None
    cookie_name = created.get('cookie_name') or '__Host-pd_operator'
    cookie_max = max(60, min(int(max_age), int(created.get('max_age') or max_age)))
    return (cookie_name + '=' + created['token'] +
            '; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=' + str(cookie_max))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def send(self, data, status=200, html=False, cookie=None, location=None, cookies=None):
        import secrets as _sec; nonce = _sec.token_urlsafe(16) if html else ''
        if html and isinstance(data, str) and '<script' in data:
            import re as _re
            data = _re.sub(r'<script(?=[\s>])(?![^>]*\bnonce=)', f'<script nonce="{nonce}"', data)
        raw = (data if html else json.dumps(data, ensure_ascii=False)).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8' if html else 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        csp_script = f"'self' 'nonce-{nonce}'" if nonce else "'self'"
        self.send_header('Content-Security-Policy', f"default-src 'self'; script-src {csp_script}; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        for item in ([cookie] if cookie else []) + list(cookies or []):
            self.send_header('Set-Cookie', item)
        if location: self.send_header('Location', location)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers(); self.wfile.write(raw)
    def valid_host(self): return self.headers.get('Host') in ADMIN_HOSTS
    def do_GET(self):
        with LOCK:
            if self.path.startswith('/internal/user-switch'):
                return self._internal_user_switch_get()
            if not self.valid_host(): return self.send({'error':'来源无效'},403)
            if self.path == '/admin-login': return self.send('',303,True,location='/')
            if self.path.startswith('/avatar-incoming/'):
                AUTH.purge()
                _, session = AUTH.session(self.headers.get('Cookie'))
                if not session: return self.send({'error':'请先登录'},401)
                name = self.path[len('/avatar-incoming/'):]
                if not re.fullmatch(r'[0-9a-f]{16}\.jpg', name): return self.send({'error':'不存在'},404)
                try:
                    blob = (Path((_data_home() + '/school/assets/avatars/incoming')) / name).read_bytes()
                except OSError:
                    return self.send({'error':'不存在'},404)
                self.send_response(200)
                self.send_header('Content-Type','image/jpeg')
                self.send_header('Content-Length',str(len(blob)))
                self.send_header('Cache-Control','no-store')
                self.end_headers()
                self.wfile.write(blob)
                return
            if self.path.startswith('/avatar/'):
                AUTH.purge()
                _, session = AUTH.session(self.headers.get('Cookie'))
                if not session: return self.send({'error':'请先登录'},401)
                name = self.path[len('/avatar/'):]
                if not re.fullmatch(r'(?:[0-9]{4}|[0-9a-f]{16})\.jpg', name): return self.send({'error':'不存在'},404)
                try:
                    blob = (Path((_data_home() + '/school/assets/avatars/pool')) / name).read_bytes()
                except OSError:
                    return self.send({'error':'不存在'},404)
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Cache-Control', 'private, max-age=86400')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Length', str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)
                return

            if self.path.startswith('/internal/account'):
                from urllib.parse import urlparse, parse_qs
                query=parse_qs(urlparse(self.path).query)
                school=str((query.get('school') or [''])[0])
                con=connect()
                try:
                    row=con.execute('SELECT username FROM school_accounts WHERE school=?',(school,)).fetchone()
                finally:
                    con.close()
                return self.send({'ok':bool(row),'username':row[0] if row else ''})
            if self.path in ('/channel-preview', '/channel-preview.json'):
                AUTH.purge()
                _, session = AUTH.session(self.headers.get('Cookie'))
                if not session: return self.send({'error':'请先登录'},401)
                if self.path.endswith('.json'):
                    return self.send(self._channel_preview_data())
                return self.send(self._channel_preview_page(), html=True)
            if self.path == '/channel-sources':
                AUTH.purge()
                _, session = AUTH.session(self.headers.get('Cookie'))
                if not session: return self.send(AUTH.page(), html=True)
                return self.send(self._channel_sources_page(session['key']), html=True)
            if self.path != '/': return self.send({'error':'不存在'},404)
            AUTH.purge()
            _, session = AUTH.session(self.headers.get('Cookie'))
            if not session: return self.send(AUTH.page(), html=True)
            page = (ROOT/'platform.html').read_text()
            page = page.replace('__API_TOKEN__',session['key']).replace('__SYSTEM_ROLE__','super_admin').replace('__COMMUNITY_TRACKING_ID__','')
            page = page.replace('__ADMIN_LOGOUT__','<form method="post" action="/admin-logout"><input type="hidden" name="csrf" value="'+session['key']+'"><button class="secondary">退出登录</button></form>')
            expires = max(60, int(session.get('expires', time.time() + 28800) - time.time()))
            channel_cookie = _ensure_channel_cookie(self.headers.get('Cookie'), expires)
            self.send(page, html=True, cookies=[channel_cookie] if channel_cookie else None)
    def _channel_sources_page(self, token):
        page = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>频道素材源</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f6f7f2;color:#252a24;font:14px/1.6 system-ui}
header{display:flex;align-items:center;gap:14px;padding:16px 22px;background:#fff;border-bottom:1px solid #e4e7dc}
header h1{margin:0;font-size:20px}header a{margin-left:auto;color:#4e6b3e;text-decoration:none}
.wrap{padding:18px 22px}.note{padding:10px 14px;border:1px solid #e7d27a;background:#fffbdc;border-radius:10px;margin-bottom:14px;color:#6f5a12}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e4e7dc}th,td{padding:10px 11px;border-bottom:1px solid #eef0e8;text-align:left;vertical-align:top;font-size:13px}th{background:#f1f3ea}
button{padding:6px 10px;border-radius:8px;border:1px solid #d9ddd2;background:#f5f6ef;cursor:pointer}button.danger{color:#9b2d2d;background:#fff3f1;border-color:#e7c1bb}
.muted{color:#7b8375}.tag{display:inline-block;padding:1px 7px;border-radius:999px;background:#eef0e8;font-size:11px}.ok{background:#e3f2d9;color:#2f6b23}.bad{background:#ffe0dc;color:#a33}.off{background:#eee;color:#666}
.empty{padding:30px;text-align:center;color:#7b8375;background:#fff;border:1px solid #e4e7dc;border-radius:10px}
</style><header><h1>频道素材源</h1><a href="/">返回总后台</a></header>
<div class="wrap"><div class="note">查看各校「补充素材」绑定的 QQ 频道；只读采集，不自动发帖。可停用或强制解绑。</div>
<div id="msg" class="muted">读取中…</div><div id="list"></div></div>
<script>
const TOKEN=__TOKEN__;
async function call(action,data){const r=await fetch('/api/platform',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Api-Key':TOKEN},body:JSON.stringify(Object.assign({action:action},data||{}))});const d=await r.json();if(!r.ok||d.error)throw new Error(d.error||'请求失败');return d}
function esc(v){return String(v==null?'':v)}
function label(s){return s==='authorized'?'授权有效':s==='expired'?'授权失效':s==='disabled'?'已停用':'未授权'}
function date(v){return v?new Date(v*1000).toLocaleString():'未同步'}
async function load(){
  const box=document.getElementById('list');box.innerHTML='';const msg=document.getElementById('msg');
  try{
    const d=await call('channel-sources');const items=d.items||[];
    msg.textContent='共 '+items.length+' 个圈子已绑定频道';
    if(!items.length){box.innerHTML='<div class="empty">还没有学校绑定频道素材源</div>';return}
    const table=document.createElement('table');table.innerHTML='<thead><tr><th>学校</th><th>频道</th><th>授权</th><th>最近同步</th><th>操作</th></tr></thead>';const tb=document.createElement('tbody');
    items.forEach(x=>{
      const tr=document.createElement('tr');
      const add=(html,cls)=>{const td=document.createElement('td');td.innerHTML=html;if(cls)td.className=cls;tr.appendChild(td)};
      add('<b>'+esc(x.school_name)+'</b><br><span class="muted">'+esc(x.guild_id)+'</span>');
      add('<b>'+esc(x.name||'—')+'</b>');
      add('<span class="tag '+(x.disabled?'off':x.auth_state==='authorized'?'ok':'bad')+'">'+(x.disabled?'已停用':esc(label(x.auth_state)))+'</span>');
      add(esc(date(x.last_sync))+(x.last_added?'<br><span class="muted">+'+x.last_added+'</span>':'')+(x.last_error?'<br><span class="badge bad">'+esc(x.last_error)+'</span>':''));
      const td=document.createElement('td');
      const toggle=document.createElement('button');toggle.textContent=x.disabled?'启用':'停用';toggle.onclick=async()=>{toggle.disabled=true;try{await call('channel-source-toggle',{school:x.school,disabled:!x.disabled});await load()}catch(e){alert(e.message);toggle.disabled=false}};
      const un=document.createElement('button');un.className='danger';un.textContent='强制解绑';un.style.marginLeft='6px';un.onclick=async()=>{if(!confirm('确定强制解绑 '+x.school_name+' 的频道素材源吗？'))return;un.disabled=true;try{await call('channel-source-unbind',{school:x.school});await load()}catch(e){alert(e.message);un.disabled=false}};
      td.append(toggle,un);tr.appendChild(td);tb.appendChild(tr)
    });table.appendChild(tb);box.appendChild(table)
  }catch(e){msg.textContent='读取失败：'+e.message}
}
load();
</script></html>'''
        return page.replace('__TOKEN__', json.dumps(token))

    def _channel_preview_data(self):
        try:
            return json.loads(CHANNEL_PREVIEW.read_text(encoding='utf-8'))
        except OSError:
            return {'error': '预览报告尚未生成'}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {'error': '预览报告格式无效'}

    def _channel_preview_page(self):
        return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>频道搬运预览</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f6f7f2;color:#252a24;font:14px/1.6 system-ui}
header{display:flex;align-items:center;gap:14px;padding:16px 22px;background:#fff;border-bottom:1px solid #e4e7dc}
header h1{margin:0;font-size:20px}header a{margin-left:auto;color:#4e6b3e;text-decoration:none}
.wrap{padding:18px 22px}.note{padding:10px 14px;border:1px solid #e7d27a;background:#fffbdc;border-radius:10px;margin-bottom:14px}
.cards{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:14px}.card{background:#fff;border:1px solid #e4e7dc;border-radius:10px;padding:10px 14px;min-width:120px}
.card b{display:block;font-size:21px}.card span{color:#6d7568;font-size:12px}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}.toolbar input,.toolbar select{padding:8px 10px;border:1px solid #d9ddd2;border-radius:8px;background:#fff}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e4e7dc}th,td{padding:8px 9px;border-bottom:1px solid #eef0e8;vertical-align:top;text-align:left;font-size:12px}
th{background:#f1f3ea;position:sticky;top:0}.content{max-width:520px;max-height:110px;overflow:auto;white-space:pre-wrap}
.tag{display:inline-block;padding:1px 7px;border-radius:999px;background:#eef0e8;font-size:11px}
.candidate{background:#e3f2d9;color:#2f6b23}.needs_review{background:#fff0c7;color:#7b5a00}.duplicate{background:#ececec;color:#666}
.expired{background:#ffe0dc;color:#a33}.blocked{background:#f6dfdf;color:#8a2b2b}.skipped{background:#eee;color:#777}
.pager{display:flex;gap:8px;align-items:center;margin-top:12px}.pager button{padding:6px 12px}.muted{color:#7b8375}
</style><header><h1>频道搬运预览 · 本地</h1><a href="/">返回总后台</a></header>
<div class="wrap"><div class="note">只读预览；commit 状态见下方提示。</div>
<div id="meta" class="muted">读取中…</div><div id="summary" class="cards"></div>
<div class="toolbar"><input id="q" placeholder="搜索正文或原帖 ID"><select id="status"><option value="">全部状态</option></select><select id="board"><option value="">全部板块</option></select><span id="count" class="muted"></span></div>
<table><thead><tr><th>状态</th><th>板块</th><th>原帖</th><th>正文</th><th>有效期</th><th>原因</th></tr></thead><tbody id="rows"></tbody></table>
<div class="pager"><button id="prev">上一页</button><span id="page"></span><button id="next">下一页</button></div></div>
<script>
const names={candidate:'可入库',needs_review:'待复核',duplicate:'重复',expired:'已过期',blocked:'规则拦截',skipped:'空正文'};
let data=null,page=0,pageSize=100;
const $=id=>document.getElementById(id);
function esc(v){return String(v==null?'':v)}
function render(){
  if(!data||data.error){$('meta').textContent=(data&&data.error)||'读取失败';return}
  const q=$('q').value.trim().toLowerCase(), st=$('status').value, bd=$('board').value;
  const rows=(data.items||[]).filter(x=>{
    if(st&&x.status!==st)return false; if(bd&&x.board_name!==bd)return false;
    if(q&&!(String(x.content||'')+' '+String(x.feed_id||'')).toLowerCase().includes(q))return false;
    return true;
  });
  const max=Math.max(1,Math.ceil(rows.length/pageSize)); if(page>=max)page=max-1;
  $('rows').innerHTML='';
  rows.slice(page*pageSize,page*pageSize+pageSize).forEach(x=>{
    const tr=document.createElement('tr');
    const add=(text,cls)=>{const td=document.createElement('td');td.textContent=text;if(cls)td.className=cls;tr.appendChild(td)};
    add(names[x.status]||x.status,'tag '+(x.status||''));
    add(x.board_name||'');
    add(x.feed_id||'');
    const td=document.createElement('td');td.className='content';td.textContent=x.content||'';tr.appendChild(td);
    add(x.valid_until_text||'—');
    add(x.reason||'');
    $('rows').appendChild(tr);
  });
  $('count').textContent='共 '+rows.length+' 条，第 '+(page+1)+'/'+max+' 页';
  $('page').textContent=(page+1)+' / '+max;
}
fetch('/channel-preview.json',{credentials:'same-origin'}).then(r=>r.json()).then(d=>{
  data=d;
  if(d.error){$('meta').textContent=d.error;return}
  $('meta').textContent='生成时间 '+d.generated_at+' · '+d.mapping.target_school_name+' / '+d.mapping.target_circle_id+' · '+d.source.alias+' '+d.source.guild_id;
  if(d.commit){const n=document.createElement('div');n.className='note';n.textContent='commit 已完成：'+d.commit.added+' 条已写入待审核（'+d.commit.at+'）；本页保留 commit 前预览。';document.querySelector('.note').after(n)}
  const s=$('summary'); s.innerHTML='';
  Object.entries(d.summary||{}).forEach(([k,v])=>{const div=document.createElement('div');div.className='card';div.innerHTML='<b></b><span></span>';div.querySelector('b').textContent=v;div.querySelector('span').textContent=names[k]||k;s.appendChild(div)});
  const st=$('status'); Object.keys(d.summary||{}).forEach(k=>{const o=document.createElement('option');o.value=k;o.textContent=names[k]||k;st.appendChild(o)});
  const bd=$('board'); Object.keys(d.boards||{}).forEach(k=>{const o=document.createElement('option');o.value=k;o.textContent=k;bd.appendChild(o)});
  render();
}).catch(e=>{$('meta').textContent='读取失败：'+e.message});
$('q').oninput=()=>{page=0;render()};$('status').onchange=()=>{page=0;render()};$('board').onchange=()=>{page=0;render()};
$('prev').onclick=()=>{if(page>0){page--;render()}};$('next').onclick=()=>{page++;render()};
</script></html>'''

    def _internal_user_switch(self):
        """本机内部：按用户名开关「打通」。频道总后台调用。"""
        import hmac, json as _json
        try:
            want = open('data/internal.key', encoding='utf-8').read().strip()
        except OSError:
            return self.send({'ok': False, 'error': '内部密钥缺失'}, 500)
        if not hmac.compare_digest(self.headers.get('X-Internal-Key', ''), want):
            return self.send({'ok': False, 'error': '无权访问'}, 403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size < 0 or size > 4096:
                return self.send({'ok': False, 'error': '请求过大'}, 413)
            body = _json.loads(self.rfile.read(size) or b'{}')
        except ValueError:
            return self.send({'ok': False, 'error': '请求无效'}, 400)
        import os as _os, re as _re
        user = str(body.get('username') or '').strip()
        if not user or not _re.fullmatch(r'[A-Za-z0-9._@-]{1,64}', user):
            return self.send({'ok': False, 'error': '用户名格式无效'}, 400)
        path = (_data_home() + '/gateway/switch-allow/') + user + '.json'
        con = sqlite3.connect(os.environ.get('HUYOU_REGISTRY', str(DATA / 'platform.sqlite3')), timeout=30)
        con.execute('PRAGMA busy_timeout=30000')
        try:
            return self.send(platform_admin.handle(con, {'action': 'user_switch',
                                                         'username': user,
                                                         'enabled': bool(body.get('enabled'))}))
        finally:
            con.close()

    def _internal_user_switch_get(self):
        """查询某账号是否已打通（本机内部）。"""
        import hmac, urllib.parse as _up
        try:
            want = open('data/internal.key', encoding='utf-8').read().strip()
        except OSError:
            return self.send({'ok': False}, 500)
        if not hmac.compare_digest(self.headers.get('X-Internal-Key', ''), want):
            return self.send({'ok': False, 'error': '无权访问'}, 403)
        qs = _up.parse_qs(urllib.parse.urlsplit(self.path).query)
        user = (qs.get('username') or [''])[0].strip()
        if not user:
            return self.send({'ok': False, 'error': '缺少用户名'}, 400)
        import pathlib
        return self.send({'ok': True, 'username': user,
                          'enabled': pathlib.Path((_data_home() + '/gateway/switch-allow/') + user + '.json').exists()})

    def _internal_password(self):
        """本机内部改密：U 门户调用，不对外公开。"""
        import hmac, os, json as _json
        try:
            want = open('data/internal.key', encoding='utf-8').read().strip()
        except OSError:
            return self.send({'ok': False, 'error': '内部密钥缺失'}, 500)
        got = self.headers.get('X-Internal-Key', '')
        if not want or not hmac.compare_digest(got, want):
            return self.send({'ok': False, 'error': '无权访问'}, 403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return self.send({'ok': False, 'error': '请求无效'}, 400)
        if not 0 < size <= 16384:
            return self.send({'ok': False, 'error': '请求大小无效'}, 413)
        raw = self.rfile.read(size)
        try:
            body = _json.loads(raw or '{}')
        except ValueError:
            return self.send({'ok': False, 'error': '请求无效'}, 400)
        import password_sync
        return self.send(password_sync.change(body.get('account'), body.get('old'),
                                              body.get('new'), body.get('confirm')))

    def do_POST(self):
        with LOCK:
            if self.path == '/internal/password':
                return self._internal_password()
            if self.path == '/internal/user-switch':
                return self._internal_user_switch()
            origin = self.headers.get('Origin')
            allowed = (origin is None or origin in ADMIN_ORIGINS or
                       (self.path == '/admin-login' and origin == 'null'))
            if not self.valid_host() or not allowed: return self.send({'error':'来源无效，请重新打开登录页'},403)
            try: size = int(self.headers.get('Content-Length','0'))
            except ValueError: return self.send({'error':'请求无效'},400)
            if not 0 < size <= 16384: return self.send({'error':'请求大小无效'},413)
            raw = self.rfile.read(size)
            AUTH.purge()
            if self.path == '/admin-login':
                ip = self.headers.get('X-Real-IP', self.client_address[0])
                if AUTH.blocked(ip): return self.send(AUTH.page('尝试过多，请5分钟后再试'),429,True)
                form=urllib.parse.parse_qs(raw.decode())
                if not AUTH.use_nonce(form.get('nonce',[''])[0]): return self.send(AUTH.page('页面已失效，请重试'),400,True)
                if not AUTH.verify(form.get('password',[''])[0]):
                    AUTH.failed(ip); return self.send(AUTH.page('密码不正确'),401,True)
                AUTH.failures.pop(ip,None); sid,_=AUTH.create_session()
                channel_cookie = _ensure_channel_cookie('', 28800)
                return self.send('',303,True,cookie='super_admin='+sid+'; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=28800',location='/',cookies=[channel_cookie] if channel_cookie else None)
            sid,session=AUTH.session(self.headers.get('Cookie'))
            if not session: return self.send({'error':'请先登录'},401)
            if self.path == '/admin-logout':
                form=urllib.parse.parse_qs(raw.decode())
                if not hmac.compare_digest(form.get('csrf',[''])[0],session['key']): return self.send({'error':'凭据无效'},403)
                AUTH.sessions.pop(sid,None)
                channel_name, channel_token = _channel_token(self.headers.get('Cookie'))
                if channel_name and channel_token:
                    _bridge_call('/internal/operator/logout', cookie=channel_name + '=' + channel_token)
                return self.send('',303,True,cookie='super_admin=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0',location='/',cookies=_clear_channel_cookies())
            if self.path != '/api/platform': return self.send({'error':'不存在'},404)
            if not hmac.compare_digest(self.headers.get('X-Api-Key',''),session['key']): return self.send({'error':'凭据无效'},403)
            try:
                body=json.loads(raw)
            except (UnicodeDecodeError,json.JSONDecodeError):
                return self.send({'error':'请求正文必须是有效的 JSON'},400)
            if not isinstance(body,dict):
                return self.send({'error':'请求正文必须是 JSON 对象'},400)
            try:
                _ro_actions = {'list', 'insights', 'models', 'notice-list', 'events', 'users', 'overview-v2', 'dashboard'}
                _is_ro = str(body.get('action') or '') in _ro_actions
                con=connect(readonly=_is_ro)
                try:
                    if _is_ro:
                        LOCK.release()
                        try:
                            result=platform_admin.handle(con,body)
                        finally:
                            LOCK.acquire()
                    else:
                        with con: result=platform_admin.handle(con,body)
                finally: con.close()
                return self.send(result)
            except (ValueError,TypeError): return self.send({'error':'请求内容无效，请检查后重试'},400)
            except Exception as error:
                import traceback; print('[admin] platform action failed:', type(error).__name__, str(error)[:300], '\n' + traceback.format_exc(), flush=True)
                return self.send({'error':'处理失败，请稍后重试'},500)

if __name__ == '__main__':
    if not AUTH.configured(): raise SystemExit('Missing admin password file')
    import model_broker
    model_broker.start()
    try:
        import trial_roll
        trial_roll.start()
    except Exception as error:
        print('[admin] trial_roll 启动失败:', type(error).__name__, str(error)[:200], flush=True)
    ThreadingHTTPServer(('127.0.0.1',18766),Handler).serve_forever()
