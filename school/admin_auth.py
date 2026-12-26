"""Password-gated local super-admin origin. School API keys grant no admin access.

安全约定（2026-11-01 加固）：
- 首次设置密码**不通过网页**，只能在本机命令行跑 `python admin_auth.py --init`，
  防止服务起来后谁先访问谁当超级管理员。
- 登录页 nonce 每次渲染轮换、5 分钟过期，不再是进程内固定值。
- 会话 30 天过期，并且落盘到同目录的 super-admin-sessions.json，重启不用重新登录；
`purge()` 由服务端定时调用，过期会话与失败计数一起清掉。
"""
import getpass, hashlib, hmac, json, secrets, sys, time

import brand
from http.cookies import SimpleCookie
from pathlib import Path

SESSION_TTL = 30 * 24 * 3600
NONCE_TTL = 300
MAX_FAILURES = 5
LOCK_WINDOW = 300


class AdminAuth:
    def __init__(self, path):
        self.path = Path(path)
        self.sessions = {}
        self.failures = {}
        self.nonces = {}
        self.sessions_path = self.path.with_name('super-admin-sessions.json')
        self._load_sessions()

    def _load_sessions(self):
        """会话落盘：服务重启后不用重新登录。文件坏了就当没有，不能因此起不来。"""
        try:
            data = json.loads(self.sessions_path.read_text(encoding='utf-8'))
            now = time.time()
            self.sessions = {k: v for k, v in data.items()
                             if isinstance(v, dict) and float(v.get('expires') or 0) > now}
        except Exception:
            self.sessions = {}

    def _save_sessions(self):
        try:
            self.sessions_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.sessions_path.with_suffix('.tmp')
            temp.write_text(json.dumps(self.sessions), encoding='utf-8')
            temp.replace(self.sessions_path)
        except Exception:
            pass

    def drop(self, sid):
        """退出登录：内存和磁盘一起清。"""
        self.sessions.pop(sid, None)
        self._save_sessions()

    def configured(self):
        return self.path.exists()

    def configure(self, password):
        if self.configured():
            raise ValueError('超级管理员密码已经设置')
        if not isinstance(password, str) or not 10 <= len(password) <= 128:
            raise ValueError('请设置10至128位密码')
        salt = secrets.token_bytes(32)
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 400000)
        value = {'salt': salt.hex(), 'digest': digest.hex(), 'iterations': 400000}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(value), encoding='utf-8')
        temp.replace(self.path)

    def verify(self, password):
        try:
            r = json.loads(self.path.read_text(encoding='utf-8'))
            digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(r['salt']), r['iterations'])
            return hmac.compare_digest(digest.hex(), r['digest'])
        except Exception:
            return False

    def blocked(self, ip):
        values = [t for t in self.failures.get(ip, []) if time.time() - t < LOCK_WINDOW]
        self.failures[ip] = values
        return len(values) >= MAX_FAILURES

    def failed(self, ip):
        self.failures.setdefault(ip, []).append(time.time())

    def issue_nonce(self):
        now = time.time()
        self.nonces = {k: v for k, v in self.nonces.items() if v > now}
        n = secrets.token_urlsafe(24)
        self.nonces[n] = now + NONCE_TTL
        return n

    def use_nonce(self, value):
        """一次性使用：校验通过即作废，防重放。"""
        exp = self.nonces.pop(value or '', None)
        return bool(exp and exp > time.time())

    def create_session(self):
        sid = secrets.token_urlsafe(32)
        data = {'key': secrets.token_urlsafe(32), 'issued': time.time(), 'expires': time.time() + SESSION_TTL}
        self.sessions[sid] = data
        self._save_sessions()
        return sid, data

    def session(self, cookie):
        try:
            c = SimpleCookie()
            c.load(cookie or '')
            sid = c['super_admin'].value
            r = self.sessions.get(sid)
            if not r or r['expires'] <= time.time():
                self.sessions.pop(sid, None)
                self._save_sessions()
                return None, None
            return sid, r
        except Exception:
            return None, None

    def purge(self):
        now = time.time()
        dead = [s for s, r in self.sessions.items() if r['expires'] <= now]
        for sid in dead:
            self.sessions.pop(sid, None)
        if dead:
            self._save_sessions()
        self.nonces = {k: v for k, v in self.nonces.items() if v > now}
        cleaned = {}
        for ip, stamps in self.failures.items():
            keep = [t for t in stamps if now - t < LOCK_WINDOW]
            if keep:
                cleaned[ip] = keep
        self.failures = cleaned
        return len(dead)

    _SHELL = ('*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;'
              'background:#f6f7f1;font:15px/1.6 system-ui;color:#292d28}'
              '.card{background:white;border:1px solid #e4e7dc;border-radius:20px;padding:30px;'
              'width:430px;max-width:92vw}h1{font-size:22px;margin:0 0 16px}'
              'input{width:100%;padding:12px;border:1px solid #dce0d5;border-radius:10px;margin:8px 0 18px;font:inherit}'
              'button{width:100%;border:0;background:#ffdf59;padding:12px;border-radius:10px;'
              'font:inherit;cursor:pointer}.muted{color:#87917e;font-size:13px}'
              '.error{color:#b74d3b}code{background:#f3f4ec;padding:2px 6px;border-radius:5px;font-size:13px}')

    def setup_page(self):
        return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>' + brand.NAME + '</title>' + brand.FAVICON + '<style>' + self._SHELL + '</style>'
                '<div class="card"><h1>需要先设置密码</h1>'
                '<p class="muted">为防他人抢先设置，网页上不提供设置入口。请在运行后台的这台电脑上打开命令行，执行：</p>'
                '<p><code>python outputs/狐友后台原型/admin_auth.py --init</code></p>'
                '<p class="muted">按提示输入 10 至 128 位密码，然后刷新本页。密码只保存在本机 '
                '<code>work/super-admin-auth.json</code>，不会上传。</p></div></html>')

    def page(self, error=''):
        if not self.configured():
            return self.setup_page()
        n = self.issue_nonce()
        return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>' + brand.NAME + '</title>' + brand.FAVICON + '<style>' + self._SHELL + '</style>'
                '<form class="card" method="post" action="/admin-login"><h1>超级管理员登录</h1>'
                '<p class="muted">单校后台的任何凭据都无法进入这里。</p>'
                '<label>密码<input type="password" name="password" required '
                'autocomplete="current-password" minlength="1" maxlength="128"></label>'
                '<input type="hidden" name="nonce" value="' + n + '">'
                '<p class="error">' + error + '</p>'
                '<button>登录</button></form></html>')


if __name__ == '__main__':
    target = Path(__file__).parent.parent.parent / 'work' / 'super-admin-auth.json'
    auth = AdminAuth(target)
    if '--init' not in sys.argv:
        print('用法：python admin_auth.py --init')
        sys.exit(0)
    if auth.configured():
        print('已存在超级管理员密码，未改动：', target)
        sys.exit(1)
    first = getpass.getpass('设置超级管理员密码（10-128位）：')
    second = getpass.getpass('再输一次：')
    if first != second:
        print('两次输入不一致，未写入。')
        sys.exit(1)
    try:
        auth.configure(first)
    except ValueError as exc:
        print(exc)
        sys.exit(1)
    print('已写入', target)
