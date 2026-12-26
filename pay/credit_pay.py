"""狐友模型额度：下单、限额、结算。只做业务判断，不碰支付宝 SDK。

支付宝的下单与验签在 checkout.py 里（那边已有可用的生产配置）。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'credit'))
import credit  # noqa: E402
import lifecycle  # noqa: E402

LINE = 'huyou'
MIN_FEN = 100          # 最低 1 元
MAX_FEN = 5000         # 单笔最高 50 元（个人账户限额）
DAILY_FEN = 100000     # 单日累计 1000 元
TRIAL_FEN = 1          # 1 分钱体验
TRIAL_CREDIT = 5000    # 体验赠送 0.50 元额度（万分之一元）
TRIAL_DAYS = 3

SUBJECT_CREDIT = '狐友模型额度'
SUBJECT_TRIAL = '狐友额度体验'
REG_DB = (_data_home() + '/registry/registry.sqlite3')


def _school_name(school):
    try:
        import sqlite3
        con = sqlite3.connect(REG_DB)
        try:
            row = con.execute('SELECT name FROM schools WHERE id=?', (str(school),)).fetchone()
            return str(row[0]).strip() if row and row[0] else ''
        finally:
            con.close()
    except Exception:
        return ''

TZ = timezone(timedelta(hours=8))


def today_start(now=None):
    t = datetime.fromtimestamp(now or time.time(), TZ)
    return int(t.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


PENDING_RESERVE_SECONDS = 1800

def daily_paid_fen(con, account, now=None):
    row = con.execute(
        "SELECT coalesce(sum(amount_fen),0) FROM credit_orders"
        " WHERE product_line=? AND account=? AND state='paid' AND paid_at>=?",
        (LINE, account, today_start(now))).fetchone()
    return int(row[0] or 0)


def daily_reserved_fen(con, account, now=None):
    now_ts = int(now or time.time())
    paid = daily_paid_fen(con, account, now_ts)
    pend = con.execute(
        "SELECT coalesce(sum(amount_fen),0) FROM credit_orders"
        " WHERE product_line=? AND account=? AND state='pending' AND created>=?",
        (LINE, account, now_ts - PENDING_RESERVE_SECONDS)).fetchone()
    return paid + int(pend[0] or 0)


def create(con, school, amount_fen=0, trial=False, now=None):
    """建单。返回 dict（order/amount_fen/credit/subject/trial）。"""
    life = lifecycle.read_state(school, now)
    if life.get('state') not in ('trial', 'paid'):
        raise ValueError('工具服务已到期，请先续费工具后再充值模型额度')
    account = credit.account_of(school)
    if trial:
        if credit.trial_used(con, school, LINE):
            raise ValueError('这个圈子已经领过体验')
        amount_fen = TRIAL_FEN
        _name = _school_name(school)
        subject = (f'{SUBJECT_TRIAL}-{_name}' if _name else SUBJECT_TRIAL)[:60]
        override = TRIAL_CREDIT
    else:
        amount_fen = int(amount_fen)
        if amount_fen < MIN_FEN or amount_fen > MAX_FEN:
            raise ValueError('单笔充值需在 1 元到 50 元之间')
        if daily_reserved_fen(con, account, now) + amount_fen > DAILY_FEN:
            raise ValueError('今日充值已达上限，请明天再试')
        _yuan = str(amount_fen // 100) if amount_fen % 100 == 0 else ('%.2f' % (amount_fen / 100.0))
        _name = _school_name(school)
        subject = (f'{SUBJECT_CREDIT}{_yuan}元-{_name}' if _name else f'{SUBJECT_CREDIT}{_yuan}元')[:60]
        override = None
    order, credit_wan, account = credit.create_order(
        con, school, 'trial' if trial else 'credit', amount_fen,
        line=LINE, now=now, account=account, credit_override=override,
        daily_limit_fen=None if trial else DAILY_FEN,
        reserve_seconds=PENDING_RESERVE_SECONDS,
        day_start=None if trial else today_start(now))
    return {'order': order, 'amount_fen': amount_fen, 'credit': credit_wan,
            'account': account, 'subject': subject, 'trial': bool(trial)}


def order_row(con, order_id):
    return con.execute(
        'SELECT id,account,school,product,amount_fen,credit,state,trade_id'
        ' FROM credit_orders WHERE id=? AND product_line=?', (order_id, LINE)).fetchone()


def settle(con, order_id, trade_id, paid_fen=None):
    """回调入账。订单必须存在且金额一致；重复通知返回 duplicate。"""
    row = order_row(con, order_id)
    if not row:
        raise ValueError('订单不存在')
    return credit.settle(con, order_id, trade_id, paid_fen)


def status(con, order_id):
    row = order_row(con, order_id)
    if not row:
        return None
    _, account, school, product, amount_fen, credit_wan, state, trade = row
    return {'order': order_id, 'state': state, 'amount_fen': amount_fen,
            'credit': credit_wan, 'trial': product == 'trial',
            'account': account, 'school': school,
            'balance': credit.balance(con, account, LINE)}


def account_of(school):
    return credit.account_of(school)


def balance_of(con, school):
    return credit.balance(con, credit.account_of(school), LINE)


def trial_available(con, school):
    return not credit.trial_used(con, school, LINE)


def conn():
    """支付服务用的账本连接（WAL、忙等 8 秒）。"""
    return credit.connect()
