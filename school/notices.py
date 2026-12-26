"""站内信：总后台写给圈主的话。

存在共用登记库（registry.sqlite3）里，总后台写、单校读。
`circle='*'` 表示发给所有学校，否则是发给某一所的。

定位要说清楚：它只能等他登录后台时看见，不是短信也不是微信推送。
"""
import time


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS notices('
                'id INTEGER PRIMARY KEY AUTOINCREMENT,'
                "circle TEXT NOT NULL DEFAULT '*',"
                "kind TEXT NOT NULL DEFAULT 'manual',"
                "title TEXT NOT NULL DEFAULT '',"
                "body TEXT NOT NULL DEFAULT '',"
                'created INTEGER NOT NULL,'
                "sender TEXT NOT NULL DEFAULT '')")
    con.execute('CREATE TABLE IF NOT EXISTS notice_reads('
                'circle TEXT NOT NULL,'
                'notice INTEGER NOT NULL,'
                'at INTEGER NOT NULL,'
                'PRIMARY KEY(circle,notice))')
    # 「不再提示」：key 由调用方给（到期提醒用 `expiry:<到期时间戳>`），
    # 到期日一变 key 就变，提示会自己回来。
    con.execute('CREATE TABLE IF NOT EXISTS notice_dismiss('
                'circle TEXT NOT NULL,'
                'dkey TEXT NOT NULL,'
                'at INTEGER NOT NULL,'
                'PRIMARY KEY(circle,dkey))')


def send(con, circle, title, body, kind='manual', sender='super_admin'):
    """写一条。circle 传 '*' 就是发给所有学校。"""
    schema(con)
    cur = con.execute('INSERT INTO notices(circle,kind,title,body,created,sender) VALUES(?,?,?,?,?,?)',
                      (str(circle or '*'), str(kind or 'manual'), str(title or '')[:200],
                       str(body or '')[:4000], int(time.time()), str(sender or '')))
    return cur.lastrowid


def has(con, circle, kind, title):
    """这条信是不是已经发过了。

    同时看自己那一行和 `*` 那一行 —— 先全量推送、后来又对某几所学校
    单独推同一版，不能再给它们发一遍。
    """
    schema(con)
    row = con.execute("SELECT 1 FROM notices WHERE circle IN (?, '*') AND kind=? AND title=? LIMIT 1",
                      (str(circle), str(kind), str(title))).fetchone()
    return bool(row)


def inbox(con, circle, limit=30):
    """这所学校的信，新的在前，带读没读。

    读过的也返回 —— 面板里要能看见历史，只是灰掉。
    `count` 是未读数，铃铛上的红点看它。
    """
    schema(con)
    rows = con.execute(
        'SELECT n.id,n.kind,n.title,n.body,n.created,'
        'CASE WHEN r.notice IS NULL THEN 0 ELSE 1 END '
        'FROM notices n '
        'LEFT JOIN notice_reads r ON r.notice=n.id AND r.circle=? '
        "WHERE (n.circle=? OR n.circle='*') "
        'ORDER BY n.id DESC LIMIT ?', (circle, circle, int(limit))).fetchall()
    items = [{'id': r[0], 'kind': r[1], 'title': r[2], 'body': r[3],
              'at': r[4], 'read': bool(r[5])} for r in rows]
    return {'items': items, 'count': sum(1 for x in items if not x['read'])}


def mark_read(con, circle, ident=None):
    """标记已读。给了 ident 就标那一条，没给就全标。"""
    schema(con)
    now = int(time.time())
    if ident:
        try:
            con.execute('INSERT OR IGNORE INTO notice_reads(circle,notice,at) VALUES(?,?,?)',
                        (circle, int(ident), now))
        except Exception:
            pass
        return
    con.execute('INSERT OR IGNORE INTO notice_reads(circle,notice,at) '
                'SELECT ?,n.id,? FROM notices n '
                'LEFT JOIN notice_reads r ON r.notice=n.id AND r.circle=? '
                "WHERE (n.circle=? OR n.circle='*') AND r.notice IS NULL",
                (circle, now, circle, circle))


def dismiss(con, circle, key):
    """记一笔「这个提示别再弹了」。key 为空就什么都不做。"""
    schema(con)
    key = str(key or '')
    if not key:
        return
    con.execute('INSERT OR IGNORE INTO notice_dismiss(circle,dkey,at) VALUES(?,?,?)',
                (str(circle), key, int(time.time())))


def dismissed(con, circle, key):
    """这个提示是不是已经被点过「不再提示」。"""
    schema(con)
    key = str(key or '')
    if not key:
        return False
    row = con.execute('SELECT 1 FROM notice_dismiss WHERE circle=? AND dkey=? LIMIT 1',
                      (str(circle), key)).fetchone()
    return bool(row)


def sent(con, limit=50):
    """总后台用：发过哪些信，每条被几所学校读过。"""
    schema(con)
    rows = con.execute(
        'SELECT n.id,n.circle,n.kind,n.title,n.body,n.created,'
        '(SELECT COUNT(*) FROM notice_reads r WHERE r.notice=n.id) '
        'FROM notices n ORDER BY n.id DESC LIMIT ?', (int(limit),)).fetchall()
    items = [{'id': r[0], 'circle': r[1], 'kind': r[2], 'title': r[3], 'body': r[4],
              'at': r[5], 'reads': r[6]} for r in rows]
    return {'items': items, 'count': len(items)}
