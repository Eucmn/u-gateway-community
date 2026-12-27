#!/usr/bin/env python3
"""启动独立单校服务。运行 python run.py --help 查看配置。"""
import argparse
from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
AUTH_LOCK = threading.Lock()
SETUP_PATH = '/api/local-setup'
LOGIN_PATH = '/api/school-login'
LOGOUT_PATH = '/api/school-logout'


def arguments(argv=None):
    env = os.environ
    ap = argparse.ArgumentParser(description='狐友单校本地服务')
    ap.add_argument('--data-dir', type=Path, default=env.get('HUYOU_DATA_DIR', ROOT / 'data'))
    ap.add_argument('--host', default=env.get('HUYOU_HOST', '127.0.0.1'))
    ap.add_argument('--port', type=int, default=env.get('HUYOU_PORT', '8765'))
    ap.add_argument('--public-origin', default=env.get('HUYOU_PUBLIC_ORIGIN', ''),
                    help='反向代理提供的 HTTPS 外部地址，需保留 Host')
    ap.add_argument('--background', action=argparse.BooleanOptionalAction,
                    default=env.get('HUYOU_BACKGROUND') == '1',
                    help='允许按业务配置执行自动任务，可能实际发出请求或修改帖子')
    ap.add_argument('--init-only', action='store_true', help='只初始化本地目录与库，不启动监听')
    args = ap.parse_args(argv)
    if not 1 <= args.port <= 65535:
        ap.error('端口必须在 1 至 65535 之间')
    args.data_dir = args.data_dir.expanduser().resolve()
    args.public_origin = args.public_origin.rstrip('/')
    if args.public_origin:
        url = urlsplit(args.public_origin)
        if (url.scheme != 'https' or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment or not url.netloc.isascii()
                or '\\' in url.netloc or any(ch.isspace() for ch in url.netloc)):
            ap.error('外部地址需为单个 HTTPS 来源，不含路径、参数或用户信息')
        try:
            if url.port == 443:
                args.public_origin = 'https://' + url.netloc.lower().removesuffix(':443')
            else:
                args.public_origin = 'https://' + url.netloc.lower()
        except ValueError:
            ap.error('外部地址端口无效')
    return args


@contextmanager
def instance_lock(data):
    """防止复用同一个数据库启动两份调度线程。"""
    with (data / 'instance.lock').open('a+b') as stream:
        try:
            if os.name == 'nt':
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit('无法独占数据目录，请检查是否已有实例运行以及目录权限。') from exc
        yield


def write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def create_account(con, school, name, password):
    import school_auth
    if not school_auth.USERNAME_RE.fullmatch(name):
        raise ValueError('账号请用 4 至 20 位字母、数字或下划线。')
    school_auth.check_password(password, name)
    now = int(time.time())
    con.execute("""INSERT INTO school_accounts
        (school, username, digest, salt, iterations, created, updated)
        VALUES (?, ?, '', '', 0, ?, ?)""", (school, name, now, now))
    school_auth._set_password(con, school, password, 0)


def initialize(args):
    """先建立本机登记库与校级密钥，再导入读取环境变量的业务模块。"""
    from cryptography.fernet import Fernet
    base = args.data_dir
    central = base / 'registry'
    tenants = base / 'school'
    for folder in (central, tenants):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = central / 'registry.sqlite3'
    os.environ.update(HUYOU_DATA_DIR=str(base), HUYOU_REGISTRY=str(db),
                      HUYOU_TENANTS=str(tenants), HUYOU_TICKET_DB=str(central / 'tickets.sqlite3'),
                      HUYOU_BACKGROUND='1' if args.background else '0', HUYOU_WORKER_PORT=str(args.port),
                      HUYOU_PUBLIC_ORIGIN=args.public_origin)
    sys.path[:0] = [str(ROOT / 'huyou-login'), str(ROOT / 'school')]
    import registry
    import school_auth
    import circle_membership
    code_path = base / 'setup-code.txt'
    with registry.connect() as con:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and 'local_instance' not in tables:
            raise SystemExit('该目录含其他登记库，请使用独立的本地数据目录。')
        con.execute('CREATE TABLE IF NOT EXISTS local_instance (id INTEGER PRIMARY KEY CHECK(id=1), school TEXT UNIQUE NOT NULL)')
        con.execute("""CREATE TABLE IF NOT EXISTS schools(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
            own INTEGER NOT NULL DEFAULT 0, suspended INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL,
            days INTEGER NOT NULL DEFAULT 0, beta INTEGER NOT NULL DEFAULT 0)""")
        con.execute('CREATE TABLE IF NOT EXISTS community_ids(circle TEXT PRIMARY KEY,tracking TEXT NOT NULL UNIQUE,created INTEGER NOT NULL)')
        con.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,circle TEXT,category TEXT,at INTEGER,detail TEXT)')
        registry.schema(con)
        school_auth.schema(con)
        record = con.execute('SELECT school FROM local_instance WHERE id=1').fetchone()
        if record:
            school = record[0]
            if not con.execute('SELECT 1 FROM schools WHERE id=?', (school,)).fetchone():
                raise SystemExit('本地登记库不完整，请从备份恢复。')
        else:
            school = secrets.token_hex(12)
            now = int(time.time())
            con.execute('INSERT INTO local_instance VALUES(1,?)', (school,))
            con.execute('INSERT INTO schools(id,name,created) VALUES(?,?,?)', (school,'待绑定圈子',now))
            con.execute('INSERT INTO tenants(school,legacy) VALUES(?,0)', (school,))
            con.execute('INSERT INTO community_ids VALUES(?,?,?)', (school, 'CM-' + secrets.token_hex(10).upper(), now))
        if not (16 <= len(school) <= 40 and all(ch in '0123456789abcdef' for ch in school)):
            raise SystemExit('本地学校编号无效。')
        work = tenants / 'tenants' / school
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = work / 'vault.key'
        if not key.exists():
            if record:
                raise SystemExit('本地加密密钥缺失，请从同一份备份恢复。')
            write_private(key, Fernet.generate_key())
        Fernet(key.read_bytes())
        os.environ.update(HUYOU_SCHOOL=school, HUYOU_WORK=str(work),
                          HUYOU_VAULT=str(work / 'huyou-session.dpapi'), HUYOU_VAULT_KEY=str(key))
        configured = school_auth.account_of(con, school) is not None
        if not configured:
            user = os.getenv('HUYOU_USERNAME', '').strip()
            pwd_file = os.getenv('HUYOU_PASSWORD_FILE')
            if user or pwd_file:
                if not (user and pwd_file):
                    raise SystemExit('预设账号须同时配置 HUYOU_USERNAME 和 HUYOU_PASSWORD_FILE。')
                password = Path(pwd_file).read_text(encoding='utf-8-sig').rstrip('\r\n')
                try:
                    create_account(con, school, user, password)
                except ValueError as exc:
                    raise SystemExit(str(exc)) from exc
                configured = True
            elif not code_path.exists():
                write_private(code_path, (secrets.token_urlsafe(24) + '\n').encode('ascii'))
    if configured:
        code_path.unlink(missing_ok=True)
    else:
        if len(code_path.read_bytes().strip()) != 32:
            raise SystemExit('设置码文件不完整，请将其移出数据目录后重启。')
        print(f'首次配置请在本机读取一次性设置码文件 {code_path}', flush=True)
    return school, code_path


def make_handler(app, args, code_path):
    import registry
    import school_auth
    import circle_membership
    import channel_submission
    school = app.SCHOOL_ID
    page = (ROOT / 'school' / 'local-login.html').read_text(encoding='utf-8')
    origins = {f'{host}:{args.port}': f'http://{host}:{args.port}' for host in ['localhost', '127.0.0.1']}
    if args.public_origin:
        origins = {urlsplit(args.public_origin).netloc.lower(): args.public_origin}
    callback_path = re.compile(r'/api/qq-pair/' + re.escape(school) + r'/([A-Za-z0-9_-]{4,64})/[A-Za-z0-9_-]{32}')

    class LocalHandler(app.Handler):
        timeout = 40

        def host_ok(self):
            return len(self.headers.get_all('Host', [])) == 1 and self.headers.get('Host','').lower() in origins

        def direct_callback(self):
            # This is a server-to-server route. The worker checks the stored callback
            # key and the QQ event signature before accepting a message.
            if (not args.public_origin or self.command != 'POST'
                    or self.headers.get('Origin') is not None or 'Cookie' in self.headers):
                return False
            match = callback_path.fullmatch(self.path)
            return bool(match and self.headers.get_all('X-Bot-Appid', []) == [match[1]])

        def origin_ok(self):
            origin = self.headers.get('Origin')
            if len(self.headers.get_all('Origin', [])) > 1:
                return False
            if not origin and self.command == 'GET':
                return True
            if self.direct_callback() or channel_submission.receiver_allowed(self, args.public_origin):
                return True
            return bool(origin and origin == origins.get(self.headers.get('Host', '').lower()))

        def current(self):
            with registry.connect() as con:
                try:
                    sid, selected, owner = circle_membership.session_scope(con, self.headers.get('Cookie'))
                except ValueError:
                    return None
                if selected == owner == school and registry.local_access(con,school)['active']:
                    return sid
            return None

        def do_GET(self):
            if not self.host_ok() or not self.origin_ok():
                return self.send({'error':'请求来源无效'},403)
            path = self.path.partition('?')[0]
            if path == '/healthz':
                return self.send({'ok': True})
            if not self.current():
                if path not in ('/', '/setup', '/login'):
                    return self.send({'error':'请先登录'},401)
                with registry.connect() as con:
                    setup = not school_auth.account_of(con, school)
                return self.send(page.replace('__FIRST_RUN__', 'true' if setup else 'false'), html=True)
            if path in ('/', '/setup', '/login'):
                self.path = '/setup' if path == '/setup' else '/'
            return super().do_GET()

        def do_POST(self):
            if not self.host_ok() or not self.origin_ok():
                return self.send({'error':'请求来源无效'},403)
            sizes = self.headers.get_all('Content-Length', [])
            if (self.headers.get('Transfer-Encoding') or len(sizes) != 1 or not sizes[0].isascii()
                    or not sizes[0].isdigit() or len(sizes[0]) > 9):
                return self.send({'error':'请求长度无效'},400)
            if self.direct_callback():
                return super().do_POST()
            if self.path == channel_submission.PATH:
                if not channel_submission.receiver_allowed(self, args.public_origin):
                    return self.send({'error':'未配置或无权接稿'},403)
                if not 0 < int(sizes[0]) <= 4096 or self.headers.get_content_type() != 'application/json':
                    return self.send({'error':'接稿请求格式无效'},400)
                if not app.CIRCLE or not registry.access(school)['active']:
                    return self.send({'error':'当前圈子不可用'},403)
                try:
                    payload = json.loads(self.rfile.read(int(sizes[0])))
                    if not isinstance(payload,dict):
                        raise ValueError()
                    with app.connect() as con:
                        result = channel_submission.export(con,app.CIRCLE,school,payload)
                except (ValueError,TypeError,OverflowError,RecursionError):
                    return self.send({'error':'接稿请求无效'},400)
                return self.send(result)
            if self.path in (LOGIN_PATH, LOGOUT_PATH, SETUP_PATH):
                if int(sizes[0]) > 4096 or self.headers.get_content_type() != 'application/json':
                    return self.send({'error':'登录请求格式无效'},400)
                try:
                    body = json.loads(self.rfile.read(int(sizes[0])) or '{}')
                    if not isinstance(body, dict):
                        raise ValueError()
                except (ValueError, RecursionError):
                    return self.send({'error':'请求内容无效'},400)
                with AUTH_LOCK:
                    return self.auth_action(body)
            if not self.current():
                return self.send({'error':'请先登录'},401)
            if (not self.path.startswith('/api/') or self.path.startswith('/api/qq-pair/')
                    or self.path in ('/api/workspaces','/api/platform',
                                     '/api/school-signup','/api/school-register','/api/school-verify')):
                return self.send({'error':'独立单校实例不提供该入口'},404)
            return super().do_POST()

        def auth_action(self, body):
            ip = self.client_address[0]
            auth = school_auth.AUTH
            auth.purge()
            if self.path == LOGOUT_PATH:
                with registry.connect() as con:
                    sid, selected = school_auth.school_of(con,self.headers.get('Cookie'))
                    if sid and selected == school:
                        con.execute('DELETE FROM school_sessions WHERE sid=?',(sid,))
                # A logged-out browser cannot complete its scan. Leave other browsers alone.
                if sid and selected == school:
                    with app.LOCK:
                        if app.PENDING_AUTH and app.PENDING_AUTH.sid == sid:
                            app.PENDING_AUTH = None
                return self.auth_reply('',0)
            if auth.blocked(ip):
                return self.send({'error':'尝试过多，5 分钟后请重试。'},429)
            user, password = body.get('username'), body.get('password')
            if not isinstance(user, str) or not isinstance(password, str) or not password:
                return self.send({'error':'请填写账号和密码。'},400)
            try:
                with registry.connect() as con:
                    con.execute('BEGIN IMMEDIATE')
                    if self.path == SETUP_PATH:
                        if school_auth.account_of(con,school) or not code_path.is_file():
                            return self.send({'error':'初始化已完成，请重新登录。'},409)
                        supplied = body.get('code')
                        expect = code_path.read_bytes().strip()
                        if (not isinstance(supplied, str) or len(expect) != 32 or
                                not hmac.compare_digest(expect, supplied.strip().encode())):
                            raise ValueError('设置码无效，请从本机读取。')
                        create_account(con,school,user.strip(),password)
                    selected = school_auth.login(con,user,password)
                    if selected != school or not registry.local_access(con,school)['active']:
                        raise ValueError('该本地账号不可用。')
                    sid = school_auth.create_session(con,school)
            except (ValueError, sqlite3.IntegrityError) as exc:
                auth.failed(ip)
                reason = str(exc) if self.path == SETUP_PATH and isinstance(exc,ValueError) else '账号或密码不正确。'
                return self.send({'error':reason},401)
            if self.path == SETUP_PATH:
                code_path.unlink(missing_ok=True)
            auth.cleared(ip)
            return self.auth_reply(sid,school_auth.SESSION_TTL)

        def auth_reply(self,sid,ttl):
            cookie = f'{school_auth.COOKIE}={sid}; Path=/; Max-Age={ttl}; HttpOnly; SameSite=Strict'
            if args.public_origin:
                cookie += '; Secure'
            show_setup = self.path == SETUP_PATH and sid and not app.CIRCLE
            raw = json.dumps({'ok': True, 'go': '/setup' if show_setup else '/'}).encode('utf-8')
            self.send_response(200)
            self.send_header('Set-Cookie',cookie)
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Type','application/json; charset=utf-8')
            self.send_header('Content-Length',str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return LocalHandler


def main(argv=None):
    args = arguments(argv)
    os.umask(0o077)
    args.data_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
    with instance_lock(args.data_dir):
        _, code_path = initialize(args)
        import server
        with server.connect() as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
                raise SystemExit('本地业务库初始化失败，请检查目录权限。')
        if args.init_only:
            print('本地数据库已就绪。')
            return
        handler = make_handler(server,args,code_path)
        with server.ExclusiveHTTPServer((args.host,args.port),handler) as httpd:
            server.SCHOOL_PORT = httpd.server_port
            origin = args.public_origin or f'http://127.0.0.1:{args.port}'
            print('单校服务已启动 ' + origin, flush=True)
            print('自动任务已允许，请核对各项开关。' if args.background else '自动任务默认关闭。',flush=True)
            server.start_workers()
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
