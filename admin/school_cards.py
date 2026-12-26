"""卡密：生成 -> 绑定 -> 使用。卡密只是开通凭据，不是登录凭据。

状态一行三态（由时间推导，不存 state 字段）：
- generated：已生成，从生成时刻起 CARD_TTL 秒内可用于注册，过期作废。
- bound：已绑定账号（注册完成），等首次进入后台；此时卡密本身不再可用，
         但账号必须能登录，否则注册完关掉页面就再也进不来。
- used：已经进入过后台，used_at 记激活时刻，学校有效期从这一刻起算。

过期的 generated 卡密可以在总后台「重新生成」，旧码立即作废。
"""
import secrets
import time

CARD_TTL = 43200  # 12 小时


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS school_cards(school TEXT PRIMARY KEY,'
                'code TEXT NOT NULL UNIQUE,used INTEGER NOT NULL DEFAULT 0,'
                'activated INTEGER,binding TEXT,issued_at INTEGER,'
                'bound_at INTEGER,bound_account TEXT,used_at INTEGER,used_by TEXT)')
    columns = {r[1] for r in con.execute('PRAGMA table_info(school_cards)')}
    for name, ddl in (('used_at', 'INTEGER'), ('used_by', 'TEXT'), ('issued_at', 'INTEGER'),
                      ('bound_at', 'INTEGER'), ('bound_account', 'TEXT'),
                      ('ttl', 'INTEGER NOT NULL DEFAULT 0')):
        if name not in columns:
            con.execute('ALTER TABLE school_cards ADD COLUMN ' + name + ' ' + ddl)
    # 老库：used=1 只是「自有学校已激活」的旧标记，没有任何人注册过，放开。
    con.execute('UPDATE school_cards SET used=0 '
                'WHERE used=1 AND used_at IS NULL AND activated IS NOT NULL')
    con.execute('CREATE TABLE IF NOT EXISTS community_ids(circle TEXT PRIMARY KEY,'
                'tracking TEXT NOT NULL UNIQUE,created INTEGER NOT NULL)')


def ensure(con, school):
    """确保该校有一行卡密；缺了才新建一枚（生成即开始 12 小时倒计时）。"""
    schema(con)
    con.execute('INSERT OR IGNORE INTO school_cards(school,code,used,issued_at,ttl) VALUES(?,?,0,?,?)',
                (school, 'HY-' + secrets.token_hex(16).upper(), int(time.time()), CARD_TTL))
    con.execute('INSERT OR IGNORE INTO community_ids VALUES(?,?,?)',
                (school, 'CM-' + secrets.token_hex(10).upper(), int(time.time())))
    return describe(con, school)


def _ttl(row):
    """这一行自己的有效期秒数。0 = 沿用 CARD_TTL（人工发卡那条路）。"""
    try:
        value = int(row['ttl'] or 0)
    except (KeyError, TypeError, ValueError):
        value = 0
    return value if value > 0 else CARD_TTL


def window_text(ttl):
    """有效期怎么说：86400 -> 24 小时，43200 -> 12 小时，其余按分钟取整。"""
    ttl = int(ttl or 0) or CARD_TTL
    if ttl % 3600 == 0:
        return '%d 小时' % (ttl // 3600)
    return '%d 分钟' % max(1, int(round(ttl / 60.0)))


def state_of(row, now=None):
    """row 需含 used / issued_at / bound_at / ttl。"""
    now = int(time.time() if now is None else now)
    if row['used']:
        return 'used'
    if row['bound_at']:
        return 'bound'
    if row['issued_at'] and now < row['issued_at'] + _ttl(row):
        return 'generated'
    return 'expired'


def describe(con, school):
    """给总后台看的卡密信息，含前端倒计时需要的绝对时间戳（纯只读）。"""
    row = con.execute('SELECT code,used,activated,binding,issued_at,bound_at,'
                      'bound_account,used_at,used_by,ttl FROM school_cards WHERE school=?',
                      (school,)).fetchone()
    if not row:
        return None
    keys = ('code', 'used', 'activated', 'binding', 'issued_at', 'bound_at',
            'bound_account', 'used_at', 'used_by', 'ttl')
    data = dict(zip(keys, row))
    data['used'] = bool(data['used'])
    data['ttl'] = int(data['ttl'] or 0)
    data['state'] = state_of(data)
    data['expires_at'] = (data['issued_at'] + _ttl(data)) if data['issued_at'] else None
    tracking = con.execute('SELECT tracking FROM community_ids WHERE circle=?', (school,)).fetchone()
    data['tracking'] = tracking[0] if tracking else ''
    return data


def regenerate(con, school):
    """重新生成：换码并重置 12 小时；已绑定/已使用的卡密不动。"""
    schema(con)
    row = con.execute('SELECT used,bound_at FROM school_cards WHERE school=?', (school,)).fetchone()
    if not row:
        raise ValueError('这张卡密还不存在，请先添加学校')
    if row[0]:
        raise ValueError('卡密已经使用过，重新生成会破坏已经开通的账号')
    if row[1]:
        raise ValueError('卡密已经绑定账号，等她首次登录激活就行，不需要重新生成')
    code = 'HY-' + secrets.token_hex(16).upper()
    now = int(time.time())
    con.execute('UPDATE school_cards SET code=?,issued_at=?,ttl=?,used=0,used_at=NULL,'
                'activated=NULL,binding=NULL,bound_at=NULL,bound_account=NULL WHERE school=?',
                (code, now, CARD_TTL, school))
    return describe(con, school)


def redeem(con, code, school, binding):
    """保留给以后的多租户登录；当前流程走 school_auth.register。"""
    if not binding:
        raise ValueError('缺少绑定凭据')
    cur = con.execute('UPDATE school_cards SET used=1,activated=?,binding=? '
                      'WHERE code=? AND school=? AND used=0',
                      (int(time.time()), binding, code, school))
    if cur.rowcount != 1:
        raise ValueError('卡密无效、已使用或不属于该学校')
    return {'activated': True, 'school': school}
