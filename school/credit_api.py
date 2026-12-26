"""单校后台用的额度接口：余额、试用资格、按日用量。"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'credit'))
import credit  # noqa: E402

LINE = 'huyou'
ANON_IP_FEE = 0
TZ = timezone(timedelta(hours=8))


def _window(days):
    if days == 'week':
        n = 7
    else:
        try:
            n = int(days)
        except (TypeError, ValueError):
            n = 7
    n = max(1, min(90, n))
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((today - timedelta(days=n - 1)).timestamp()), n


def reclaim_signup_gift(con, school, account, cutoff):
    """Expire a single signup grant. Debits after the grant spend that grant first."""
    ref = 'signup-anon-trial:' + school
    expiry_ref = 'signup-anon-trial-expiry:' + school
    con.execute('BEGIN IMMEDIATE')
    try:
        grant = con.execute(
            "SELECT id,amount FROM credit_ledger WHERE product_line=? AND account=? "
            "AND kind='grant' AND ref=?", (LINE, account, ref)).fetchone()
        seen = con.execute(
            "SELECT 1 FROM credit_ledger WHERE product_line=? AND kind='trial_expiry' AND ref=?",
            (LINE, expiry_ref)).fetchone()
        if not grant or seen:
            con.commit()
            return None
        spent = con.execute(
            "SELECT COALESCE(SUM(-amount),0) FROM credit_ledger "
            "WHERE product_line=? AND account=? AND id>? AND amount<0",
            (LINE, account, grant[0])).fetchone()[0]
        remaining = min(max(0, int(grant[1])-int(spent)), max(0, credit.balance(con,account,LINE)))
        if remaining > 0:
            credit._apply(con, LINE, account, -remaining, 'trial_expiry', expiry_ref,
                          {'school':school,'category':'trial_expiry','grant_ref':ref,
                           'expired_at':cutoff,'reason':'三天体验到期回收赠额'}, in_tx=True)
        con.commit()
        return remaining
    except Exception:
        con.rollback()
        raise


def overview(school):
    """余额 + 是否已开通计费 + 是否还能领 1 分钱体验。"""
    account = credit.account_of(school)
    con = credit.connect(timeout=3)
    try:
        return {'school': str(school), 'account': account,
                'balance': credit.balance(con, account, LINE),
                'enabled': credit.enforced(con, account, LINE),
                'trial': not credit.trial_used(con, school, LINE)}
    finally:
        con.close()


def has_balance(school, amount=ANON_IP_FEE, db_path=None):
    return amount == 0


def anon_ip_spent(school, since=0, db_path=None):
    return 0


REGISTRY = (_data_home() + '/registry/registry.sqlite3')


def _visible_schools(school):
    """当前账号可看的圈子集合；注册表不可用时只回落当前圈。"""
    school = str(school)
    fallback = {school}
    try:
        con = sqlite3.connect('file:%s?mode=ro' % REGISTRY, uri=True, timeout=3)
        try:
            tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if 'schools' not in tables:
                return fallback
            owner = school
            if 'school_memberships' in tables:
                row = con.execute(
                    'SELECT owner_school FROM school_memberships WHERE school=?', (school,)).fetchone()
                if row and row[0]:
                    owner = str(row[0])
                cols = {r[1] for r in con.execute('PRAGMA table_info(schools)')}
                archived = 'archived=0 AND ' if 'archived' in cols else ''
                rows = con.execute(
                    'SELECT id FROM schools WHERE %s(id=? OR id IN '
                    '(SELECT school FROM school_memberships WHERE owner_school=?))' % archived,
                    (owner, owner)).fetchall()
            else:
                rows = con.execute('SELECT id FROM schools WHERE id=?', (school,)).fetchall()
            visible = {str(r[0]) for r in rows if r[0]}
            return visible or fallback
        finally:
            con.close()
    except Exception:
        return fallback


def summary(school, days):
    """按日汇总：请求数、输入/输出 token、扣费金额。数据源是账本流水。"""
    start, n = _window(days)
    account = credit.account_of(school)
    con = credit.connect(timeout=3)
    try:
        enabled = credit.enforced(con, account, LINE)
        balance = credit.balance(con, account, LINE)
        rows = con.execute(
            "SELECT at,amount,detail FROM credit_ledger"
            " WHERE product_line=? AND account=? AND kind='consume' AND at>=?"
            " AND json_extract(detail, '$.school')=?"
            " ORDER BY at", (LINE, account, start, str(school))).fetchall()
        visible = _visible_schools(school)
        if visible:
            marks = ','.join('?' for _ in visible)
            all_rows = con.execute(
                "SELECT at,amount,detail FROM credit_ledger"
                " WHERE product_line=? AND account=? AND kind='consume' AND at>=?"
                " AND json_extract(detail, '$.school') IN (%s)"
                " ORDER BY at" % marks,
                (LINE, account, start, *sorted(visible))).fetchall()
        else:
            all_rows = []
    finally:
        con.close()

    # 顶部那几个数（合计/请求/扣费/日均）只算「本圈」的；
    # 余额是账号级的，另算。多圈共用一个账号时，不这样拆每个圈看到的都是同一份总数。
    def _is_own(detail):
        try:
            return str(json.loads(detail or '{}').get('school') or '') == str(school)
        except (TypeError, ValueError):
            return False

    rows = [r for r in rows if _is_own(r[2])]

    by_day = {}
    for at, amount, detail in rows:
        day = datetime.fromtimestamp(at, TZ).strftime('%Y-%m-%d')
        item = by_day.setdefault(day, {'date': day, 'requests': 0, 'input': 0,
                                       'output': 0, 'total': 0, 'ip_count': 0,
                                       'ip_charge': 0, 'charge': 0})
        cost = -int(amount or 0)
        item['charge'] += cost
        try:
            d = json.loads(detail or '{}')
        except (TypeError, ValueError):
            d = {}
        if d.get('category') == 'anon_ip' or d.get('type') == 'anon_ip':
            item['ip_count'] += 1
            item['ip_charge'] += cost
        else:
            item['requests'] += 1
            hit = d.get('hit') if isinstance(d.get('hit'), int) else 0
            miss = d.get('miss') if isinstance(d.get('miss'), int) else 0
            out = d.get('out') if isinstance(d.get('out'), int) else 0
            item['input'] += hit + miss
            item['output'] += out
            item['total'] += hit + miss + out

    # 按圈子拆一份：同一个账号下的几个圈共用一份余额，但要能看出谁用得多。
    by_school = {}
    for at, amount, detail in all_rows:
        try:
            d = json.loads(detail or '{}')
        except (TypeError, ValueError):
            d = {}
        sid = str(d.get('school') or '')
        if not sid or sid not in visible:
            continue
        it = by_school.setdefault(sid, {'school': sid, 'name': '', 'requests': 0,
                                        'ip_count': 0, 'ip_charge': 0, 'total': 0, 'charge': 0})
        cost = -int(amount or 0)
        it['charge'] += cost
        if d.get('category') == 'anon_ip' or d.get('type') == 'anon_ip':
            it['ip_count'] += 1
            it['ip_charge'] += cost
        else:
            it['requests'] += 1
            it['total'] += (int(d.get('hit') or 0) + int(d.get('miss') or 0) + int(d.get('out') or 0))

    names = {}
    try:
        import sqlite3 as _sq
        _c = _sq.connect('file:%s?mode=ro' % REGISTRY, uri=True, timeout=3)
        try:
            names = {str(r[0]): str(r[1]) for r in _c.execute('SELECT id,name FROM schools')}
        finally:
            _c.close()
    except Exception:
        names = {}
    for it in by_school.values():
        it['name'] = names.get(it['school'], it['school'])

    return {'purchased': enabled, 'balance': balance, 'days': n,
            'items': [by_day[k] for k in sorted(by_day)],
            'by_school': sorted(by_school.values(), key=lambda x: -x['charge'])}

