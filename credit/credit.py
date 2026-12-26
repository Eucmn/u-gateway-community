"""模型额度账本（中央库，按产品线 + 主账号计）。

产品线
    huyou   —— 狐友（按主账号归集，名下多圈共用一份额度）
    channel —— 频道（按频道账号计）

设计要点
1. 金额一律用整数「万分之一元」存，避免浮点误差；1 元 = 10000。
2. 所有表都带 product_line，狐友和频道各记各的，互不干扰，查询必须带产品线。
3. 自部署不收取平台手续费。
4. 扣费按 DeepSeek 官方价，**按调用时刻判高峰/空闲**，两档差一倍。
5. 免费模型（智谱 glm-4.7-flash）单价为 0，走它不扣余额。
6. 所有写操作都在 BEGIN IMMEDIATE 里做，同一笔 trade_id 只入账一次。
7. 只有 enabled=1 的账号才扣费；没开的不受影响，照旧跑。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

DB = (_data_home() + '/registry/credit.sqlite3')
REGISTRY = (_data_home() + '/registry/registry.sqlite3')
UNIT = 10000  # 1 元 = 10000 万分之一元

LINES = ('huyou', 'channel')


class InsufficientBalance(ValueError):
    """余额不足时拒绝扣款，不允许把账本扣成负数。"""

# 官方价：元 / 百万 token。空闲档 / 高峰档
PRICES = {
    'deepseek-flash': {'hit': (0.02, 0.04), 'miss': (1.0, 2.0), 'out': (4.0, 8.0)},
    'deepseek-chat': {'hit': (0.02, 0.04), 'miss': (1.0, 2.0), 'out': (4.0, 8.0)},
    # 模型费率由部署者按实际合同核对。
    'deepseek-v4.1-flash-1214': {'hit': (0.02, 0.04), 'miss': (1.0, 2.0), 'out': (4.0, 8.0)},
    'glm-4.7-flash': {'hit': (0.0, 0.0), 'miss': (0.0, 0.0), 'out': (0.0, 0.0)},  # 免费
    'glm-4.6v-flash': {'hit': (0.0, 0.0), 'miss': (0.0, 0.0), 'out': (0.0, 0.0)},
}

TZ = timezone(timedelta(hours=8))
MODEL2_NAME = 'deepseek-v4.1-flash-1214'
MODEL2_DISCOUNT_FROM = int(datetime(2026, 12, 22, 23, 59, 0, tzinfo=TZ).timestamp())
MODEL2_DISCOUNT = 1.0


def model_discount(model, at=None):
    """消费模型 2 在 2026-12-22 23:59 BJT 起专属 8 折；模型 1 始终 1 倍。"""
    if MODEL2_NAME in str(model or '') and int(at or time.time()) >= MODEL2_DISCOUNT_FROM:
        return MODEL2_DISCOUNT
    return 1.0


def schema(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS credit_accounts(
        product_line TEXT NOT NULL,
        account TEXT NOT NULL,
        balance INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 0,
        updated INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(product_line, account));
    CREATE TABLE IF NOT EXISTS credit_orders(
        id TEXT PRIMARY KEY,
        product_line TEXT NOT NULL,
        account TEXT NOT NULL,
        school TEXT NOT NULL,
        product TEXT NOT NULL,
        amount_fen INTEGER NOT NULL,
        credit INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        trade_id TEXT UNIQUE,
        created INTEGER NOT NULL,
        paid_at INTEGER);
    CREATE UNIQUE INDEX IF NOT EXISTS credit_order_trade ON credit_orders(trade_id) WHERE trade_id IS NOT NULL;
    CREATE INDEX IF NOT EXISTS credit_order_line ON credit_orders(product_line, account, created);
    CREATE TABLE IF NOT EXISTS credit_ledger(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_line TEXT NOT NULL,
        account TEXT NOT NULL,
        at INTEGER NOT NULL,
        kind TEXT NOT NULL,
        amount INTEGER NOT NULL,
        balance_after INTEGER NOT NULL,
        ref TEXT,
        detail TEXT);
    CREATE INDEX IF NOT EXISTS credit_ledger_account ON credit_ledger(product_line, account, at);
    CREATE UNIQUE INDEX IF NOT EXISTS credit_ledger_recharge_ref ON credit_ledger(product_line, ref) WHERE kind='recharge' AND ref IS NOT NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS credit_ledger_consume_ref ON credit_ledger(product_line, ref) WHERE kind='consume' AND ref IS NOT NULL AND ref<>'';
    CREATE TABLE IF NOT EXISTS credit_settings(
        product_line TEXT NOT NULL,
        k TEXT NOT NULL,
        v TEXT NOT NULL,
        PRIMARY KEY(product_line, k));
    CREATE TABLE IF NOT EXISTS credit_grants(
        ref TEXT PRIMARY KEY,
        product_line TEXT NOT NULL,
        account TEXT NOT NULL,
        amount INTEGER NOT NULL,
        created INTEGER NOT NULL,
        detail TEXT);
    """)
    con.commit()


_SCHEMA_READY = set()


def connect(path=None, timeout=8):
    """每次调用都要连一次库；建表只在进程内第一次做，避免热路径反复执行 DDL。"""
    target = path or DB
    con = sqlite3.connect(target, timeout=timeout, isolation_level=None)
    con.execute('PRAGMA busy_timeout=%d' % max(1000, int(float(timeout) * 1000)))
    key = str(target)
    if key not in _SCHEMA_READY:
        con.execute('PRAGMA journal_mode=WAL')
        schema(con)
        _SCHEMA_READY.add(key)
    return con


def ratio(con, line='huyou'):
    return 1.0


_ACCOUNT_CACHE = {}


def account_of(school, registry=None):
    """狐友：学校 → 主账号。没有归属关系就是它自己。带 60 秒进程内缓存。"""
    key = str(school)
    hit = _ACCOUNT_CACHE.get(key)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    value = _account_of_uncached(key, registry)
    _ACCOUNT_CACHE[key] = (value, time.time())
    return value


def _account_of_uncached(school, registry=None):
    try:
        con = sqlite3.connect('file:%s?mode=ro' % (registry or REGISTRY), uri=True, timeout=3)
        try:
            row = con.execute('SELECT owner_school FROM school_memberships WHERE school=?',
                              (school,)).fetchone()
            return str(row[0]) if row else school
        finally:
            con.close()
    except sqlite3.Error:
        return school


def is_peak(at=None):
    """北京时间周一至周五 09:00-12:00、14:00-18:00 为高峰。"""
    t = datetime.fromtimestamp(at or time.time(), TZ)
    if t.weekday() >= 5:
        return False
    hm = t.hour * 60 + t.minute
    return (9 * 60 <= hm < 12 * 60) or (14 * 60 <= hm < 18 * 60)


def cost_of(model, hit=0, miss=0, out=0, at=None, markup=1.0):
    """本地费用估算，单位为万分之一元。"""
    table = PRICES.get(str(model or ''))
    if not table:
        table = PRICES['deepseek-flash']  # 未知模型按最贵的算，宁可多扣不漏扣
    when = int(at or time.time())
    tier = 1 if is_peak(when) else 0
    yuan = (max(hit, 0) * table['hit'][tier] + max(miss, 0) * table['miss'][tier]
            + max(out, 0) * table['out'][tier]) / 1_000_000
    yuan *= model_discount(model, when)
    return int(round(yuan * UNIT))


def balance(con, account, line='huyou'):
    row = con.execute('SELECT balance FROM credit_accounts WHERE product_line=? AND account=?',
                      (line, account)).fetchone()
    return int(row[0]) if row else 0


def enforced(con, account, line='huyou'):
    """该账号是否已纳入额度计费。未纳入的照旧跑，不受余额限制。"""
    row = con.execute('SELECT enabled FROM credit_accounts WHERE product_line=? AND account=?',
                      (line, account)).fetchone()
    return bool(row and row[0])


def _apply(con, line, account, delta, kind, ref, detail, in_tx=False, enable=False,
           return_meta=False):
    """原子加减余额并记流水，返回变动后的余额。in_tx 供 grant_once 复用外层事务。"""
    now = int(time.time())
    ref = str(ref) if ref is not None and str(ref) else None
    if not in_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        if kind == 'consume' and ref:
            # 同一笔消费 ref 只扣一次，重试直接返回首次扣款后的余额。
            previous = con.execute(
                "SELECT balance_after FROM credit_ledger"
                " WHERE product_line=? AND kind='consume' AND ref=? ORDER BY id LIMIT 1",
                (line, ref)).fetchone()
            if previous:
                if not in_tx:
                    con.execute('COMMIT')
                value = int(previous[0])
                return (value, True) if return_meta else value
        con.execute('INSERT OR IGNORE INTO credit_accounts(product_line,account,balance,updated)'
                    ' VALUES(?,?,0,?)', (line, account, now))
        if kind == 'recharge' or enable:
            # 充值/年付赠送入账自动启用平台额度计费；自配模型调用仍不扣。
            con.execute('UPDATE credit_accounts SET balance=balance+?, enabled=1, updated=?'
                        ' WHERE product_line=? AND account=?', (delta, now, line, account))
        elif delta < 0:
            cur = con.execute('UPDATE credit_accounts SET balance=balance+?, updated=?'
                              ' WHERE product_line=? AND account=? AND balance>=?',
                              (delta, now, line, account, -int(delta)))
            if cur.rowcount != 1:
                raise InsufficientBalance('余额不足')
        else:
            con.execute('UPDATE credit_accounts SET balance=balance+?, updated=?'
                        ' WHERE product_line=? AND account=?', (delta, now, line, account))
        after = con.execute('SELECT balance FROM credit_accounts WHERE product_line=? AND account=?',
                            (line, account)).fetchone()[0]
        con.execute('INSERT INTO credit_ledger(product_line,account,at,kind,amount,balance_after,ref,detail)'
                    ' VALUES(?,?,?,?,?,?,?,?)',
                    (line, account, now, kind, delta, after, ref,
                     json.dumps(detail or {}, ensure_ascii=False)))
        if not in_tx:
            con.execute('COMMIT')
        value = int(after)
        return (value, False) if return_meta else value
    except Exception:
        if not in_tx:
            con.execute('ROLLBACK')
        raise


def credit_for(con, amount_fen, line='huyou'):
    """实付金额（分）→ 入账额度（万分之一元）。**1:1，付多少显示多少。**

    手续费不在这里扣，已经含在扣费单价里（见 cost_of 的 markup）。
    """
    return int(round(amount_fen / 100 * UNIT))


def create_order(con, school, product, amount_fen, line='huyou', now=None, account=None, credit_override=None,
                 daily_limit_fen=None, reserve_seconds=1800, day_start=None):
    """建订单（pending），返回 (order_id, credit, account)。狐友账号由学校推出。"""
    import secrets
    if account is None:
        account = account_of(school)
    credit = int(credit_override) if credit_override is not None else credit_for(con, amount_fen, line)
    order = secrets.token_hex(16)
    now_ts = int(now or time.time())
    con.execute('BEGIN IMMEDIATE')
    try:
        if daily_limit_fen is not None and day_start is not None:
            paid = int((con.execute(
                "SELECT coalesce(sum(amount_fen),0) FROM credit_orders"
                " WHERE product_line=? AND account=? AND state='paid' AND paid_at>=?",
                (line, account, int(day_start))).fetchone() or (0,))[0] or 0)
            pend = int((con.execute(
                "SELECT coalesce(sum(amount_fen),0) FROM credit_orders"
                " WHERE product_line=? AND account=? AND state='pending' AND created>=?",
                (line, account, now_ts - int(reserve_seconds))).fetchone() or (0,))[0] or 0)
            if paid + pend + int(amount_fen) > int(daily_limit_fen):
                raise ValueError('今日充值已达上限，请明天再试')
        con.execute('INSERT INTO credit_orders(id,product_line,account,school,product,amount_fen,credit,state,created)'
                    ' VALUES(?,?,?,?,?,?,?,?,?)',
                    (order, line, account, school, product, amount_fen, credit, 'pending', now_ts))
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    return order, credit, account


def trial_used(con, school, line='huyou'):
    """该圈是否已经买过 1 分钱体验（含待付款，避免并发重复领）。"""
    return bool(con.execute(
        "SELECT 1 FROM credit_orders WHERE product_line=? AND school=? AND product='trial'"
        " AND state IN ('pending','paid')", (line, school)).fetchone())


def settle(con, order_id, trade_id, paid_fen=None, now=None):
    """回调入账（单事务原子化）。同一订单/trade_id 只生效一次；重复调用返回原结果。"""
    now = int(now or time.time())
    con.execute('BEGIN IMMEDIATE')
    try:
        row = con.execute('SELECT product_line,account,school,product,amount_fen,credit,state'
                          ' FROM credit_orders WHERE id=?', (order_id,)).fetchone()
        if not row:
            con.execute('ROLLBACK')
            raise ValueError('订单不存在')
        line, account, school, product, amount_fen, credit, state = row
        if paid_fen is not None and int(paid_fen) != int(amount_fen):
            con.execute('ROLLBACK')
            raise ValueError('实付金额与订单不符')
        if state == 'paid':
            con.execute('ROLLBACK')
            return {'ok': True, 'duplicate': True, 'credit': credit, 'balance': balance(con, account, line)}
        if state != 'pending':
            con.execute('ROLLBACK')
            raise ValueError('订单状态不可入账')
        if con.execute('SELECT 1 FROM credit_orders WHERE trade_id=? AND id<>?', (trade_id, order_id)).fetchone():
            con.execute('ROLLBACK')
            raise ValueError('该交易号已用于其他订单')
        cur = con.execute("UPDATE credit_orders SET state='paid',trade_id=?,paid_at=? WHERE id=? AND state='pending'",
                          (trade_id, now, order_id))
        if cur.rowcount != 1:
            con.execute('ROLLBACK')
            return {'ok': True, 'duplicate': True, 'credit': credit, 'balance': balance(con, account, line)}
        after = _apply(con, line, account, credit, 'recharge', order_id,
                       {'school': school, 'product': product, 'paid_fen': amount_fen, 'trade': trade_id},
                       in_tx=True)
        con.execute('COMMIT')
        return {'ok': True, 'duplicate': False, 'credit': credit, 'balance': after}
    except Exception:
        if con.in_transaction:
            con.execute('ROLLBACK')
        raise


def grant(con, account, amount, line='huyou', ref=None, detail=None):
    """手工赠送/调整额度（正数加，负数减）。"""
    return _apply(con, line, account, int(amount), 'grant', ref, detail or {})


def grant_once(con, account, amount, line='huyou', ref=None, detail=None, enable=False):
    """按 ref 幂等赠送。重复调用不重复加余额；enable=True 时启用平台模型计费。"""
    if not ref:
        raise ValueError('缺少幂等标识')
    amount = int(amount)
    now = int(time.time())
    con.execute('BEGIN IMMEDIATE')
    try:
        if con.execute('SELECT 1 FROM credit_grants WHERE ref=?', (ref,)).fetchone():
            con.execute('COMMIT')
            return {'ok': True, 'duplicate': True, 'credit': amount,
                    'balance': balance(con, account, line)}
        con.execute('INSERT INTO credit_grants(ref,product_line,account,amount,created,detail)'
                    ' VALUES(?,?,?,?,?,?)',
                    (ref, line, account, amount, now,
                     json.dumps(detail or {}, ensure_ascii=False)))
        after = _apply(con, line, account, amount, 'grant', ref, detail or {},
                       in_tx=True, enable=enable)
        con.execute('COMMIT')
        return {'ok': True, 'duplicate': False, 'credit': amount, 'balance': after}
    except Exception:
        con.execute('ROLLBACK')
        raise


def charge(con, school, model, hit=0, miss=0, out=0, at=None, ref=None, line='huyou'):
    """扣费。返回 (扣了多少, 扣后余额)。免费模型或未启用计费返回 (0, 余额)。"""
    account = account_of(school)
    if not enforced(con, account, line):
        return 0, balance(con, account, line)
    when = int(at or time.time())
    amount = cost_of(model, hit, miss, out, when, markup=ratio(con, line))
    if amount <= 0:
        return 0, balance(con, account, line)
    after = _apply(con, line, account, -amount, 'consume', ref,
                   {'school': school, 'model': model, 'actual_model': model,
                    'discount': model_discount(model, when),
                    'hit': hit, 'miss': miss, 'out': out,
                    'peak': is_peak(when)})
    return amount, after
