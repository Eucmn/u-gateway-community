"""总后台付费标记与付款记录（只用于总后台，不影响单校后台）。"""
import secrets
import time
import service_access


_SCHEMA_READY = False

def schema(con):
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    con.execute(
        'CREATE TABLE IF NOT EXISTS circle_billing('
        'school TEXT PRIMARY KEY, paid INTEGER NOT NULL DEFAULT 0, '
        'plan TEXT NOT NULL DEFAULT \'\', updated INTEGER NOT NULL DEFAULT 0)')
    con.execute(
        'CREATE TABLE IF NOT EXISTS billing_payments('
        'id TEXT PRIMARY KEY, account TEXT NOT NULL, plan TEXT NOT NULL DEFAULT \'\', '
        'note TEXT NOT NULL DEFAULT \'\', created INTEGER NOT NULL)')
    con.execute(
        'CREATE TABLE IF NOT EXISTS billing_payment_circles('
        'payment_id TEXT NOT NULL, school TEXT NOT NULL, PRIMARY KEY(payment_id,school))')
    con.execute(
        'CREATE TABLE IF NOT EXISTS circle_support('
        'school TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0, '
        'active INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT \'none\', '
        'source TEXT NOT NULL DEFAULT \'\', note TEXT NOT NULL DEFAULT \'\', '
        'updated INTEGER NOT NULL DEFAULT 0, updated_by TEXT NOT NULL DEFAULT \'\')')
    con.commit()


def map_schools(con):
    schema(con)
    return {r[0]: {'paid': bool(r[1]), 'plan': r[2] or ''}
            for r in con.execute('SELECT school,paid,plan FROM circle_billing')}


ANNUAL_PLANS = {'一年', '年付', '包年', '年费', '1年'}


def annual_renewal(con, school, paid, plan, now):
    old = con.execute('SELECT paid,plan FROM circle_billing WHERE school=?', (school,)).fetchone()
    if not paid or ''.join(plan.split()) not in ANNUAL_PLANS:
        return None
    if old and old[0] and ''.join((old[1] or '').split()) in ANNUAL_PLANS:
        return None
    return service_access.grant(con, school, 372, now=now, renew=True)['expires']


def support_map(con):
    schema(con)
    return {r[0]: {'used': bool(r[1]), 'active': bool(r[2]), 'status': r[3] or 'none',
                   'source': r[4] or '', 'note': r[5] or '', 'updated': int(r[6] or 0),
                   'updated_by': r[7] or ''}
            for r in con.execute('SELECT school,used,active,status,source,note,updated,updated_by '
                                 'FROM circle_support')}


def _support_row(con, school):
    row = con.execute('SELECT school,used,active,status,source,note,updated,updated_by '
                      'FROM circle_support WHERE school=?', (str(school),)).fetchone()
    if not row:
        return {'used': False, 'active': False, 'status': 'none', 'source': '',
                'note': '', 'updated': 0, 'updated_by': ''}
    return {'used': bool(row[1]), 'active': bool(row[2]), 'status': row[3] or 'none',
            'source': row[4] or '', 'note': row[5] or '', 'updated': int(row[6] or 0),
            'updated_by': row[7] or ''}


def support_mark(con, school, note='', by='super_admin', commit=True):
    schema(con)
    school = str(school)
    if not con.execute('SELECT 1 FROM schools WHERE id=?', (school,)).fetchone():
        raise ValueError('圈子不存在')
    now = int(time.time())
    con.execute('INSERT INTO circle_support(school,used,active,status,source,note,updated,updated_by) '
                "VALUES(?,1,1,'active','admin',?,?,?) "
                "ON CONFLICT(school) DO UPDATE SET used=1,active=1,status='active',"
                'source=\'admin\',note=excluded.note,updated=excluded.updated,updated_by=excluded.updated_by',
                (school, str(note or '')[:200], now, str(by or 'super_admin')))
    if commit:
        con.commit()
    return _support_row(con, school)


def support_revoke(con, school, note='', by='super_admin', suspend=False, commit=True):
    schema(con)
    school = str(school)
    if not con.execute('SELECT 1 FROM schools WHERE id=?', (school,)).fetchone():
        raise ValueError('圈子不存在')
    now = int(time.time())
    con.execute('INSERT INTO circle_support(school,used,active,status,source,note,updated,updated_by) '
                "VALUES(?,1,0,'revoked','admin',?,?,?) "
                "ON CONFLICT(school) DO UPDATE SET used=1,active=0,status='revoked',"
                'source=\'admin\',note=excluded.note,updated=excluded.updated,updated_by=excluded.updated_by',
                (school, str(note or '')[:200], now, str(by or 'super_admin')))
    if suspend:
        con.execute('UPDATE schools SET suspended=1 WHERE id=?', (school,))
    if commit:
        con.commit()
    return _support_row(con, school)


def set_circle(con, school, paid, plan='', commit=True):
    schema(con)
    plan = str(plan or '').strip()[:80]
    if commit:
        con.execute('BEGIN IMMEDIATE')
    now = int(time.time())
    expires = annual_renewal(con, str(school), paid, plan, now)
    con.execute(
        'INSERT OR REPLACE INTO circle_billing(school,paid,plan,updated) VALUES(?,?,?,?)',
        (str(school), 1 if paid else 0, plan, now))
    if commit:
        con.commit()
    return {'school': str(school), 'paid': bool(paid), 'plan': plan, 'renewed_until': expires}


def user_set(con, account, plan, all_schools, paid_schools, note='', commit=True):
    """按账号记录一次付款，并设置该账号名下哪些圈子已付费。"""
    schema(con)
    plan = str(plan or '').strip()[:80]
    all_set = {str(x) for x in (all_schools or [])}
    paid_set = {str(x) for x in (paid_schools or [])}
    if not paid_set <= all_set:
        raise ValueError('付费圈子不属于该账号')
    now = int(time.time())
    if commit:
        con.execute('BEGIN IMMEDIATE')
    renewed = {}
    payment_id = secrets.token_hex(8)
    con.execute('INSERT INTO billing_payments(id,account,plan,note,created) VALUES(?,?,?,?,?)',
                (payment_id, str(account), plan, str(note or '')[:200], now))
    for school in all_set:
        paid = school in paid_set
        item_plan = plan if paid else ''
        expires = annual_renewal(con, school, paid, item_plan, now)
        if expires is not None:
            renewed[school] = expires
        con.execute(
            'INSERT OR REPLACE INTO circle_billing(school,paid,plan,updated) VALUES(?,?,?,?)',
            (school, 1 if paid else 0, item_plan, now))
        if paid:
            con.execute('INSERT OR REPLACE INTO billing_payment_circles(payment_id,school) VALUES(?,?)',
                        (payment_id, school))
    if commit:
        con.commit()
    return {'payment_id': payment_id, 'account': account, 'plan': plan,
            'paid': sorted(paid_set), 'unpaid': sorted(all_set - paid_set), 'renewed': renewed}
