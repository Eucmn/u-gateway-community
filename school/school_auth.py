"""Password handling and login sessions for one local administrator."""
import hashlib, hmac, json, os, re, secrets, sqlite3, time
from http.cookies import SimpleCookie


SESSION_TTL = 30 * 86400
MAX_FAILURES = 5
LOCK_WINDOW = 300
DEFAULT_PASSWORD = None
COOKIE = 'school_session'
ITERATIONS = 400000
USERNAME_RE = re.compile(r'^[A-Za-z0-9_]{4,20}$')


class FormError(ValueError):
    pass


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS school_accounts(school TEXT PRIMARY KEY,'
                'username TEXT NOT NULL,digest TEXT NOT NULL,salt TEXT NOT NULL,'
                'iterations INTEGER NOT NULL,must_change INTEGER NOT NULL DEFAULT 0,'
                'created INTEGER NOT NULL,updated INTEGER NOT NULL,last_login INTEGER)')
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS school_accounts_username '
                'ON school_accounts(username COLLATE NOCASE)')
    con.execute('CREATE TABLE IF NOT EXISTS school_sessions(sid TEXT PRIMARY KEY,'
                'school TEXT NOT NULL,issued INTEGER NOT NULL,expires INTEGER NOT NULL)')


def _derive(password, salt, iterations=ITERATIONS):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations).hex()


def _verify(password, salt_hex, digest_hex, iterations):
    try:
        return hmac.compare_digest(_derive(password, bytes.fromhex(salt_hex), int(iterations)), digest_hex)
    except Exception:
        return False


def check_password(value, username=''):
    if not isinstance(value, str):
        raise FormError('密码格式无效')
    if not 8 <= len(value) <= 64:
        raise FormError('密码请设 8 至 64 位')
    if value == DEFAULT_PASSWORD:
        raise FormError('不能使用默认密码，请换一个')
    if username and value.lower() == username.lower():
        raise FormError('密码不能和账号相同')
    return value


def _set_password(con, school, password, must_change):
    salt = secrets.token_bytes(32)
    now = int(time.time())
    con.execute('UPDATE school_accounts SET digest=?,salt=?,iterations=?,must_change=?,updated=? '
                'WHERE school=?', (_derive(password, salt), salt.hex(), ITERATIONS,
                                   must_change, now, school))


def school_of(con, sid_cookie):
    """从 Cookie 解析出学校 id；配合登录态用。"""
    try:
        store = SimpleCookie()
        store.load(sid_cookie or '')
        sid = store[COOKIE].value
    except Exception:
        return None, None
    row = con.execute('SELECT school,expires FROM school_sessions WHERE sid=?', (sid,)).fetchone()
    if not row or row[1] <= time.time():
        return None, None
    return sid, row[0]


def create_session(con, school):
    sid = secrets.token_urlsafe(32)
    now = int(time.time())
    con.execute('DELETE FROM school_sessions WHERE expires<=?', (now,))
    con.execute('INSERT INTO school_sessions VALUES(?,?,?,?)',
                (sid, school, now, now + SESSION_TTL))
    return sid


def drop_sessions(con, school, keep=None):
    """作废该学校全部会话（重置密码、改密码时用），keep 为要保留的 sid。"""
    where = 'school=?'
    args = [school]
    if keep:
        where += ' AND sid<>?'
        args.append(keep)
    cur = con.execute('DELETE FROM school_sessions WHERE '+where, args)
    return cur.rowcount


def account_of(con, school):
    row = con.execute('SELECT username,must_change,created,last_login FROM school_accounts '
                      'WHERE school=?', (school,)).fetchone()
    if not row:
        return None
    return {'username': row[0], 'must_change': bool(row[1]),
            'created': row[2], 'last_login': row[3]}


class SchoolAuth:

    def __init__(self):
        self.failures = {}

    def blocked(self, ip):
        stamps = [t for t in self.failures.get(ip, []) if time.time() - t < LOCK_WINDOW]
        self.failures[ip] = stamps
        return len(stamps) >= MAX_FAILURES

    def failed(self, ip):
        self.failures.setdefault(ip, []).append(time.time())

    def cleared(self, ip):
        self.failures.pop(ip, None)

    def purge(self):
        now = time.time()
        kept = {}
        for ip, stamps in self.failures.items():
            alive = [t for t in stamps if now - t < LOCK_WINDOW]
            if alive:
                kept[ip] = alive
        self.failures = kept


AUTH = SchoolAuth()
def login(con, username, password):
    username = (username or '').strip()
    if not username or not password:
        raise ValueError('请输入账号和密码')
    row = con.execute('SELECT school,digest,salt,iterations FROM school_accounts '
                      'WHERE username=? COLLATE NOCASE', (username,)).fetchone()
    if not row or not _verify(password, row[2], row[1], row[3]):
        raise ValueError('账号或密码不正确')
    con.execute('UPDATE school_accounts SET last_login=? WHERE school=?',
                (int(time.time()), row[0]))
    return row[0]


def change_password(con, school, old, new):
    row = con.execute('SELECT username,digest,salt,iterations FROM school_accounts '
                      'WHERE school=?', (school,)).fetchone()
    if not row:
        raise ValueError('该学校还没有注册账号')
    if not _verify(old, row[2], row[1], row[3]):
        raise ValueError('原密码不正确')
    check_password(new, row[0])
    if _verify(new, row[2], row[1], row[3]):
        raise ValueError('新密码不能与原密码相同')
    _set_password(con, school, new, 0)
    return True


def must_change(con, school):
    row = con.execute('SELECT must_change FROM school_accounts WHERE school=?', (school,)).fetchone()
    return bool(row and row[0])
