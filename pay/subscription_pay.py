"""狐友套餐订阅：下单、服务期入账与年付赠送模型额度。金额一律用「分」。

和 credit_pay（模型额度充值）分开：这个加服务期；标准年付结算时额外赠送
平台模型额度。旧订单兼容：plan 为空或 annual_legacy 时按 372 天/年、0 赠送结算。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json
import sqlite3
import sys
import time
import uuid

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'credit'))
import credit  # noqa: E402
import lifecycle  # noqa: E402
import pricing  # noqa: E402

REG = (_data_home() + '/registry/registry.sqlite3')
YEAR_SECONDS = 372 * 86400
TEST_FEN = 100
MAX_YEARS = pricing.MAX_YEARS


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS subscription_orders(
        id TEXT PRIMARY KEY, school TEXT NOT NULL, account TEXT,
        circles TEXT NOT NULL, years INTEGER NOT NULL,
        amount_fen INTEGER NOT NULL, test INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL, trade_id TEXT, created INTEGER, paid_at INTEGER,
        plan TEXT NOT NULL DEFAULT 'annual_legacy',
        days INTEGER NOT NULL DEFAULT 372,
        credit_fen INTEGER NOT NULL DEFAULT 0,
        support INTEGER NOT NULL DEFAULT 0,
        units INTEGER NOT NULL DEFAULT 1)""")
    cols = {r[1] for r in con.execute('PRAGMA table_info(subscription_orders)')}
    for name, ddl in (
        ('plan', "plan TEXT NOT NULL DEFAULT 'annual_legacy'"),
        ('days', 'days INTEGER NOT NULL DEFAULT 372'),
        ('credit_fen', 'credit_fen INTEGER NOT NULL DEFAULT 0'),
        ('support', 'support INTEGER NOT NULL DEFAULT 0'),
        ('units', 'units INTEGER NOT NULL DEFAULT 1'),
    ):
        if name not in cols:
            con.execute('ALTER TABLE subscription_orders ADD COLUMN ' + ddl)
    con.execute("""CREATE TABLE IF NOT EXISTS circle_support(
        school TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'none',
        source TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
        updated INTEGER NOT NULL DEFAULT 0, updated_by TEXT NOT NULL DEFAULT '')""")
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS subscription_trade '
                'ON subscription_orders(trade_id) WHERE trade_id IS NOT NULL')
    con.execute('''CREATE TABLE IF NOT EXISTS trial_year_claims(circle TEXT PRIMARY KEY, order_id TEXT NOT NULL, state TEXT NOT NULL, updated INTEGER NOT NULL)''')
    con.commit()


def owner_of(con, school):
    row = con.execute('SELECT owner_school FROM school_memberships WHERE school=?', (school,)).fetchone()
    return (row[0] if row and row[0] else school)


def is_test_account(con, school):
    """测试白名单：只放圈主自己的账号。"""
    owner = owner_of(con, school)
    row = con.execute("SELECT value FROM settings WHERE scope='pay_test' AND circle=?", (owner,)).fetchone() \
        if _has_settings(con) else None
    allowed = set()
    if row:
        try:
            allowed = set(json.loads(row[0]).get('accounts') or [])
        except Exception:
            allowed = set()
    return owner in allowed or school in allowed


def _has_settings(con):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone())


def create(con, school, circles, years, plan='year', test=False, amount_fen=None):
    """建单。金额由后端按套餐公式重算，前端传入金额只用于一致性校验。"""
    schema(con)
    circles = [str(c) for c in (circles or [])]
    years = int(years)
    if not circles:
        raise ValueError('至少选一个圈子')
    if not 1 <= years <= MAX_YEARS:
        raise ValueError('续费年限需在 1 到 5 年之间')
    plan = str(plan or 'year')
    if plan in ('trial_year', 'trial_early'):
        raise ValueError('体验期特价年付已取消，请选择正常年付或其他套餐')
    q = pricing.quote(plan, len(circles), years)
    expected = TEST_FEN if test else q['total_fen']
    if amount_fen is not None and int(amount_fen) != expected:
        raise ValueError('金额已变化，请刷新后重新下单')
    owner = owner_of(con, school)
    now_ts = int(time.time())
    for c in circles:
        row = con.execute("SELECT created FROM schools WHERE id=? AND archived=0 AND (id=? OR id IN "
                          "(SELECT school FROM school_memberships WHERE owner_school=?))",
                          (c, owner, owner)).fetchone()
        if not row:
            raise ValueError('圈子不属于当前账号')
        if q.get('support'):
            sup_row = con.execute("SELECT status FROM circle_support WHERE school=?", (c,)).fetchone()
            if sup_row and sup_row[0] == 'revoked':
                raise ValueError('该圈子无收益扶持资格已被撤销，无法继续购买扶持套餐')
    order = uuid.uuid4().hex
    credit_fen = 0 if test else q['credit_fen']
    support = 0 if test else (1 if q['support'] else 0)
    con.execute('BEGIN IMMEDIATE')
    try:
        con.execute("INSERT INTO subscription_orders(id,school,account,circles,years,amount_fen,test,state,"
                    "created,plan,days,credit_fen,support,units) "
                    "VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)",
                    (order, school, owner, json.dumps(circles), years, expected,
                     1 if test else 0, now_ts, plan, q['days'], credit_fen,
                     support, q['units']))
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    return {'order': order, 'amount_fen': expected, 'circles': circles, 'years': years,
            'plan': plan, 'days': q['days'], 'credit_fen': credit_fen,
            'support': bool(support), 'units': q['units'], 'test': bool(test)}


def _mark_support(con, circles, now):
    for c in circles:
        con.execute("""INSERT INTO circle_support(school,used,active,status,source,updated)
                       VALUES(?,1,1,'active','purchase',?)
                       ON CONFLICT(school) DO UPDATE SET
                         used=1,active=1,status='active',source='purchase',updated=excluded.updated
                       WHERE circle_support.status <> 'revoked'""",
                    (c, now))


def settle(con, order_id, trade_id, paid_fen=None, credit_con=None):
    """回调入账：加服务期；标准年付按份赠送模型额度；重复通知只生效一次。

    赠送额度先按 subscription:<order_id> 幂等写入额度账本，再在注册库事务里
    加服务期并标记订单。额度已赠送但服务期事务失败时，回调返回失败，支付宝重试，
    重试不会重复加额度。
    """
    schema(con)
    row = con.execute("SELECT school,circles,years,amount_fen,state,plan,days,credit_fen,"
                      "support,units,test,account FROM subscription_orders WHERE id=?",
                      (order_id,)).fetchone()
    if not row:
        raise ValueError('订单不存在')
    (school, circles_json, years, amount_fen, state, plan, days,
     credit_fen, support, units, test, account) = row
    if state in ('paid', 'conflict_paid'):
        return {'state': 'duplicate'}
    if state != 'pending':
        raise ValueError('订单状态不可入账')
    if paid_fen is not None and int(paid_fen) != int(amount_fen):
        raise ValueError('金额不符：订单 %d 分，实付 %d 分' % (amount_fen, int(paid_fen)))
    if trade_id:
        dup = con.execute('SELECT id FROM subscription_orders WHERE trade_id=?', (trade_id,)).fetchone()
        if dup and dup[0] != order_id:
            raise ValueError('该交易号已用于其他订单')
    circles = json.loads(circles_json)
    now = int(time.time())
    plan = plan or 'annual_legacy'
    days = int(days or 372)
    credit_fen = int(credit_fen or 0)
    support = bool(support)
    test = bool(test)

    if (not test) and credit_fen > 0:
        account = account or owner_of(con, school)
        ref = 'subscription:' + str(order_id)
        ccon = credit_con or credit.connect()
        try:
            credit.grant_once(ccon, account, credit_fen * 100, line='huyou', ref=ref,
                              detail={'order': order_id, 'school': school, 'plan': plan,
                                      'paid_fen': amount_fen, 'trade': trade_id or ''},
                              enable=True)
        finally:
            if credit_con is None:
                ccon.close()

    add = days * int(years) * 86400
    lifecycle.schema(con)
    con.execute('BEGIN IMMEDIATE')
    try:
        cur = con.execute('SELECT state FROM subscription_orders WHERE id=?', (order_id,)).fetchone()
        if not cur:
            raise ValueError('订单不存在')
        if cur[0] in ('paid', 'conflict_paid'):
            con.execute('ROLLBACK')
            return {'state': 'duplicate'}
        if cur[0] != 'pending':
            raise ValueError('订单状态不可入账')
        if plan == 'trial_year' and not test:
            used_hit = any(
                con.execute("SELECT 1 FROM trial_year_claims WHERE circle=? AND state='used'", (c,)).fetchone()
                for c in circles
            )
            if used_hit:
                con.execute("UPDATE subscription_orders SET state='conflict_paid', trade_id=?, paid_at=? WHERE id=?",
                            (trade_id, now, order_id))
                con.execute('COMMIT')
                return {'state': 'conflict_paid', 'reason': '早鸟资格已被消费，待人工退款处理'}
            for c in circles:
                con.execute(
                    "INSERT INTO trial_year_claims(circle, order_id, state, updated) VALUES(?, ?, 'used', ?)"
                    " ON CONFLICT(circle) DO UPDATE SET state='used', order_id=excluded.order_id, updated=excluded.updated",
                    (c, order_id, now))
        detail = []
        for c in circles:
            r = con.execute('SELECT expires FROM service_access WHERE circle=?', (c,)).fetchone()
            base = max(int(r[0] or 0), now) if r else now
            new = base + add
            if r:
                con.execute('UPDATE service_access SET expires=? WHERE circle=?', (new, c))
            else:
                con.execute('INSERT INTO service_access(circle,starts,expires,opened,day_rule) '
                            'VALUES(?,?,?,?,1)', (c, now, new, now))
            con.execute('UPDATE circle_lifecycle SET stopped_at=0,updated=?,reason=? WHERE school=?',(now,'',c))
            if not test:
                con.execute(
                    'INSERT INTO circle_billing(school, paid, updated) VALUES(?, 1, ?)'
                    ' ON CONFLICT(school) DO UPDATE SET paid=1, updated=excluded.updated',
                    (c, now))
            detail.append({'circle': c, 'from': base, 'to': new})
        if (not test) and support:
            _mark_support(con, circles, now)
        con.execute("UPDATE subscription_orders SET state='paid', trade_id=?, paid_at=? WHERE id=?",
                    (trade_id, now, order_id))
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    return {'state': 'paid', 'circles': detail, 'credit_fen': credit_fen, 'support': support}


def status(con, order_id):
    schema(con)
    row = con.execute('SELECT id,school,circles,years,amount_fen,test,state,trade_id,paid_at,'
                      'plan,days,credit_fen,support,units FROM subscription_orders WHERE id=?',
                      (order_id,)).fetchone()
    if not row:
        return None
    circles = json.loads(row[2])
    return {'order': row[0], 'school': row[1], 'circles': circles, 'years': row[3],
            'amount_fen': row[4], 'test': bool(row[5]), 'state': row[6],
            'trade_id': row[7], 'paid_at': row[8], 'plan': row[9] or 'annual_legacy',
            'days': row[10] or 372, 'credit_fen': row[11] or 0,
            'support': bool(row[12]), 'units': row[13] or (len(circles) * row[3])}
