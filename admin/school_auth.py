"""单校账号体系：卡密开通、注册、登录、改密、重置。

Card lifecycle: generated (12 hours) -> bound (account created) -> used
(first successful entry into the backend). The service period only starts at
`used`, so nobody burns subscription days while still setting things up.

与超级管理员（admin_auth.py）**完全独立**：
- Cookie 名不同（school_session / super_admin），互不识别。
- 会话表不同（school_sessions / 内存 sessions）。
- 密码哈希互不复用，重置密码不会影响超管密码。

安全约定：
- 卡密「验证」只发 45 分钟一次性凭证，不消耗卡密；注册成功才绑定。
- 密码 PBKDF2-HMAC-SHA256 40 万轮 + 32 字节盐；接口永不返回 salt/digest。
- 登录与卡密尝试均按 IP 限速，5 次锁 5 分钟。
- 重置密码 / 改密码会作废该学校全部既有会话。
"""
import hashlib, hmac, re, secrets, sqlite3, time
from http.cookies import SimpleCookie

import school_cards
import service_access

SESSION_TTL = 30 * 86400
TICKET_TTL = 2700
MAX_FAILURES = 5
LOCK_WINDOW = 300
DEFAULT_PASSWORD = None
COOKIE = 'school_session'
ITERATIONS = 400000
USERNAME_RE = re.compile(r'^[A-Za-z0-9_]{4,20}$')


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS school_accounts(school TEXT PRIMARY KEY,'
                'username TEXT NOT NULL,digest TEXT NOT NULL,salt TEXT NOT NULL,'
                'iterations INTEGER NOT NULL,must_change INTEGER NOT NULL DEFAULT 0,'
                'created INTEGER NOT NULL,updated INTEGER NOT NULL,last_login INTEGER)')
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS school_accounts_username '
                'ON school_accounts(username COLLATE NOCASE)')
    con.execute('CREATE TABLE IF NOT EXISTS school_sessions(sid TEXT PRIMARY KEY,'
                'school TEXT NOT NULL,issued INTEGER NOT NULL,expires INTEGER NOT NULL)')
    school_cards.schema(con)


def _derive(password, salt, iterations=ITERATIONS):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations).hex()


def _verify(password, salt_hex, digest_hex, iterations):
    try:
        return hmac.compare_digest(_derive(password, bytes.fromhex(salt_hex), int(iterations)), digest_hex)
    except Exception:
        return False


def check_password(value, username=''):
    if not isinstance(value, str):
        raise ValueError('密码格式无效')
    if not 8 <= len(value) <= 64:
        raise ValueError('密码请设 8 至 64 位')
    if value == DEFAULT_PASSWORD:
        raise ValueError('不能使用默认密码，请换一个')
    if username and value.lower() == username.lower():
        raise ValueError('密码不能和账号相同')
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
        if row:
            con.execute('DELETE FROM school_sessions WHERE sid=?', (sid,))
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
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='school_session_owners'").fetchone():
        where = '(school=? OR sid IN (SELECT sid FROM school_session_owners WHERE owner_school=?))'
        args.append(school)
    if keep:
        where += ' AND sid<>?'
        args.append(keep)
    cur = con.execute('DELETE FROM school_sessions WHERE '+where, args)
    return cur.rowcount


def account_of(con, school):
    """给总后台看的信息，**不含 salt/digest**。"""
    row = con.execute('SELECT username,must_change,created,last_login FROM school_accounts '
                      'WHERE school=?', (school,)).fetchone()
    if not row:
        return None
    return {'username': row[0], 'must_change': bool(row[1]),
            'created': row[2], 'last_login': row[3]}


class SchoolAuth:
    """进程内保存一次性凭证与失败计数；会话本身在数据库里，重启不掉线。"""

    def __init__(self):
        self.tickets = {}
        self.failures = {}

    def issue_ticket(self, school):
        now = time.time()
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
        value = secrets.token_urlsafe(24)
        self.tickets[value] = (now + TICKET_TTL, school)
        return value

    def take_ticket(self, value):
        item = self.tickets.pop(value or '', None)
        if not item or item[0] <= time.time():
            raise ValueError('凭证已过期，请重新输入卡密')
        return item[1]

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
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
        kept = {}
        for ip, stamps in self.failures.items():
            alive = [t for t in stamps if now - t < LOCK_WINDOW]
            if alive:
                kept[ip] = alive
        self.failures = kept


AUTH = SchoolAuth()


def verify_code(con, code):
    """校验卡密，返回 (school_id, school_name)。不消耗卡密，只发一次性凭证。"""
    value = (code or '').strip().upper()
    if not value:
        raise ValueError('请输入卡密')
    if len(value) > 64:
        raise ValueError('卡密格式不正确')
    row = con.execute('SELECT c.school,c.used,c.issued_at,c.bound_at,s.name,s.suspended '
                      'FROM school_cards c JOIN schools s ON s.id=c.school WHERE c.code=?',
                      (value,)).fetchone()
    if not row:
        raise ValueError('卡密无效，请核对后重新输入')
    school, used, issued_at, bound_at, name, suspended = row
    if used:
        raise ValueError('这张卡密已经使用过，请联系管理员')
    if bound_at:
        raise ValueError('这张卡密已经用来注册过账号了，请直接用账号登录')
    if not issued_at or int(time.time()) >= int(issued_at) + school_cards.CARD_TTL:
        raise ValueError('卡密已过期（生成后 12 小时内有效），请让管理员重新生成')
    if suspended:
        raise ValueError('该学校已停用，请联系管理员')
    if con.execute('SELECT 1 FROM school_accounts WHERE school=?', (school,)).fetchone():
        raise ValueError('该学校已经注册过账号，请联系管理员')
    return school, name


def register(con, ticket, username, password):
    """先校验参数再消耗凭证——密码打错不该把卡密通行证烧掉。

    注册只「绑定」卡密（bound），不置 used；等真正进后台才算已使用。
    """
    username = (username or '').strip()
    if not USERNAME_RE.match(username):
        raise ValueError('账号请用 4 至 20 位字母、数字或下划线')
    check_password(password, username)
    if con.execute('SELECT 1 FROM school_accounts WHERE username=? COLLATE NOCASE',
                   (username,)).fetchone():
        raise ValueError('这个账号已被占用，换一个')
    school = AUTH.take_ticket(ticket)
    if con.execute('SELECT 1 FROM school_accounts WHERE school=?', (school,)).fetchone():
        raise ValueError('该学校已经注册过账号')
    card = con.execute('SELECT issued_at FROM school_cards '
                       'WHERE school=? AND used=0 AND bound_at IS NULL', (school,)).fetchone()
    if not card or not card[0] or int(time.time()) >= int(card[0]) + school_cards.CARD_TTL:
        raise ValueError('卡密已过期（生成后 12 小时内有效），请让管理员重新生成')
    now = int(time.time())
    cur = con.execute('UPDATE school_cards SET bound_at=?,bound_account=? '
                      'WHERE school=? AND used=0 AND bound_at IS NULL',
                      (now, username, school))
    if cur.rowcount != 1:
        raise ValueError('卡密状态已变化，请重新验证')
    salt = secrets.token_bytes(32)
    con.execute('INSERT INTO school_accounts VALUES(?,?,?,?,?,?,?,?,?)',
                (school, username, _derive(password, salt), salt.hex(), ITERATIONS, 0, now, now, None))
    return school


def card_left(con, school):
    """卡密还剩多少秒可用来注册；已绑定、已使用、已过期都返回 0。"""
    row = con.execute('SELECT issued_at,used,bound_at FROM school_cards WHERE school=?',
                      (school,)).fetchone()
    if not row or row[1] or row[2] or not row[0]:
        return 0
    return max(0, int(row[0]) + school_cards.CARD_TTL - int(time.time()))


def activate(con, school, now=None):
    """首次真正进入后台：卡密转 used，学校有效期从这一刻开始算。

    幂等：已经 used 的直接返回 False，不会重复延长有效期。
    """
    now = int(time.time() if now is None else now)
    row = con.execute('SELECT used FROM school_cards WHERE school=?', (school,)).fetchone()
    if not row or row[0]:
        return False
    cur = con.execute('UPDATE school_cards SET used=1,used_at=?,activated=? '
                      'WHERE school=? AND used=0', (now, now, school))
    if cur.rowcount != 1:
        return False
    days = 31
    try:
        bought = con.execute('SELECT days FROM schools WHERE id=?', (school,)).fetchone()
        if bought and bought[0]:
            days = max(1, min(3650, int(bought[0])))
    except sqlite3.OperationalError:
        pass
    # 起算基准取「开通日」（建校那一刻），而不是首次进入后台的这一刻。
    # 否则凌晨走流程会把起始日推到第二天，用户会少一天。
    base = now
    created = con.execute('SELECT created FROM schools WHERE id=?', (school,)).fetchone()
    if created and created[0] and int(created[0]) < now:
        base = int(created[0])
        try:
            gap = service_access.window(base, days)[1] - now
        except Exception:
            gap = 0
        # 建校太久、按建校算几乎没有剩余，就按激活时刻，避免开通即过期
        if gap < 86400:
            base = now
    service_access.grant(con, school, days, now=now, base=base)
    return True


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


def reset_password(con, school):
    if not con.execute('SELECT 1 FROM school_accounts WHERE school=?', (school,)).fetchone():
        raise ValueError('该学校还没有注册账号，无需重置')
    temporary = secrets.token_urlsafe(18)
    _set_password(con, school, temporary, 1)
    return temporary


def must_change(con, school):
    row = con.execute('SELECT must_change FROM school_accounts WHERE school=?', (school,)).fetchone()
    return bool(row and row[0])


def setup_state(con, school, model_path, authorized):
    """首次登录引导三步的真实状态，不存进度字段。"""
    account = account_of(con, school)
    card = school_cards.describe(con, school)
    return {
        'registered': bool(account),
        'password': bool(account) and not account['must_change'],
        'qr': bool(authorized),
        'model': model_path.exists(),
        'card': card,
        'card_used': bool(card and card['used']),
        'card_used_at': card['used_at'] if card else None,
    }
