"""工具服务期与平台模型额度的联合生命周期。

状态：
  trial           新圈 3 天体验期，正常放行
  paid            正常付费/有效服务期
  expired_credit  工具已到期，但仍有可用平台额度；继续消耗、禁止再充值
  stopped         已停机（不超过 7 天），自动任务停止，可登录查看和续期
  locked          停机超过 7 天，业务锁定，仅留续期入口
  suspended       人工停用/归档
  pending         待开通/未激活
  unknown         未登记

本模块只依赖标准库，单校、总后台和支付服务共用同一份规则。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import datetime
from zoneinfo import ZoneInfo
import json
import os
import sqlite3
import time
from pathlib import Path

REGISTRY = Path(os.environ.get('HUYOU_REGISTRY', (_data_home() + '/registry/registry.sqlite3')))
CREDIT_DB = Path((_data_home() + '/registry/credit.sqlite3'))
TENANTS = Path(os.environ.get('HUYOU_TENANTS', (_data_home() + '/school')))
TRIAL_SECONDS = 3 * 86400
LOCK_SECONDS = 7 * 86400
LINE = 'huyou'

LABELS = {
    'trial': '体验期',
    'paid': '正常付费',
    'expired_credit': '到期消耗余额中（禁充）',
    'stopped': '已停用（7天内）',
    'locked': '已锁定（超7天）',
    'suspended': '已停用',
    'pending': '待开通',
    'unknown': '未登记',
}


def label(state):
    return LABELS.get(str(state or ''), str(state or ''))


def _connect(path=None, readonly=True, timeout=8):
    target = str(path or REGISTRY)
    if readonly:
        return sqlite3.connect('file:%s?mode=ro' % target, uri=True, timeout=timeout)
    con = sqlite3.connect(target, timeout=timeout)
    con.execute('PRAGMA busy_timeout=%d' % max(1000, timeout * 1000))
    return con


def schema(con):
    con.execute(
        'CREATE TABLE IF NOT EXISTS circle_lifecycle('
        'school TEXT PRIMARY KEY, stopped_at INTEGER NOT NULL DEFAULT 0, '
        'updated INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT \'\')')
    con.commit()


def _ensure_schema(con):
    try:
        schema(con)
    except sqlite3.Error:
        pass


def _school(con, school):
    return con.execute(
        'SELECT id,name,suspended,archived,created,days FROM schools WHERE id=?',
        (str(school),)).fetchone()


def _service(con, school):
    return con.execute(
        'SELECT opened,starts,expires FROM service_access WHERE circle=?',
        (str(school),)).fetchone()


def _trial(con, school):
    try:
        return con.execute(
            'SELECT at,promoted_at FROM trial_apps WHERE school=? ORDER BY id DESC LIMIT 1',
            (str(school),)).fetchone()
    except sqlite3.Error:
        return None


def _paid(con, school):
    try:
        return con.execute(
            'SELECT paid,plan FROM circle_billing WHERE school=?', (str(school),)).fetchone()
    except sqlite3.Error:
        return None


def trial_deadline(registered_at):
    tz = ZoneInfo('Asia/Shanghai')
    day = datetime.datetime.fromtimestamp(registered_at, tz).date()
    # Exclusive deadline. The previous second is the last usable second.
    return int(datetime.datetime.combine(day + datetime.timedelta(days=3),
                                         datetime.time.min, tz).timestamp())


def signup_trial_cutoff(con, school, opened, expires, paid):
    if paid or school == 'demo_payathon_2026':
        return None
    row = con.execute(
        "SELECT at,detail FROM events WHERE circle=? AND category='anon_trial_enrollment' "
        "ORDER BY at LIMIT 1", (school,)).fetchone()
    if not row:
        return None
    mark = json.loads(row[1] or '{}')
    cutoff = trial_deadline(int(row[0]))
    # Legacy events predate the natural-day rule; keep their original service expiry.
    if not isinstance(mark, dict) or 'trial_deadline' not in mark:
        return None
    try:
        original_end = int(mark.get('trial_deadline'))
    except (TypeError, ValueError):
        return None
    return min(cutoff, expires) if expires <= original_end else None


def _life_row(con, school):
    try:
        return con.execute(
            'SELECT stopped_at,reason FROM circle_lifecycle WHERE school=?',
            (str(school),)).fetchone()
    except sqlite3.Error:
        return None


def _account_paid_active(con, school, now):
    """同账号是否有正常付费且服务未过期的圈子；表缺失时保持旧锁定行为。"""
    try:
        row = con.execute(
            'SELECT owner_school FROM school_memberships WHERE school=?',
            (str(school),)).fetchone()
        root = str(row[0]) if row and row[0] else str(school)
        hit = con.execute(
            "SELECT 1 FROM schools s "
            "JOIN service_access a ON a.circle=s.id "
            "JOIN circle_billing b ON b.school=s.id "
            "WHERE COALESCE(s.archived,0)=0 AND COALESCE(s.suspended,0)=0 "
            "AND (s.id=? OR s.id IN "
            "(SELECT school FROM school_memberships WHERE owner_school=?)) "
            "AND b.paid=1 AND a.opened<=? AND a.expires>? LIMIT 1",
            (root, root, int(now), int(now))).fetchone()
        return bool(hit)
    except sqlite3.Error:
        return False


def _credit(con, school):
    account = str(school)
    try:
        row = con.execute(
            'SELECT owner_school FROM school_memberships WHERE school=?', (str(school),)).fetchone()
        if row and row[0]:
            account = str(row[0])
    except sqlite3.Error:
        pass
    try:
        cc = _connect(CREDIT_DB, timeout=3)
        try:
            row = cc.execute(
                "SELECT balance,enabled FROM credit_accounts WHERE product_line=? AND account=?",
                (LINE, account)).fetchone()
            if row:
                return int(row[0] or 0), bool(row[1])
        finally:
            cc.close()
    except sqlite3.Error:
        pass
    return 0, False


def _tenant_model(con, school):
    """返回 (是否自配模型, 租户库路径)。只在工具到期后才调用。"""
    try:
        row = con.execute('SELECT circle,legacy FROM tenants WHERE school=?', (str(school),)).fetchone()
    except sqlite3.Error:
        return False, None
    if not row or not row[0]:
        return False, None
    circle, legacy = str(row[0]), bool(row[1])
    base = TENANTS if legacy else TENANTS / 'tenants' / str(school)
    db = base / 'personas.sqlite3'
    if not db.exists():
        return False, base
    cfg = {}
    try:
        tc = _connect(db, timeout=3)
        try:
            got = tc.execute("SELECT value FROM settings WHERE circle=? AND scope='model'", (circle,)).fetchone()
            if got and got[0]:
                cfg = json.loads(got[0])
        finally:
            tc.close()
    except (sqlite3.Error, ValueError, TypeError):
        cfg = {}
    if str((cfg or {}).get('prefer') or '').lower() == 'platform':
        return False, base
    provider = str((cfg or {}).get('provider') or 'deepseek').strip().lower()
    key = base / ('model-key.dpapi' if provider == 'deepseek' else 'model-key-%s.dpapi' % provider)
    if key.exists():
        return True, base
    try:
        return any(p.name.startswith('model-key') and p.name.endswith('.dpapi')
                   for p in base.glob('model-key*.dpapi')), base
    except OSError:
        return False, base


def _set_stopped(con, school, stopped_at, reason=''):
    if stopped_at:
        con.execute(
            'INSERT INTO circle_lifecycle(school,stopped_at,updated,reason) VALUES(?,?,?,?) '
            'ON CONFLICT(school) DO UPDATE SET stopped_at=excluded.stopped_at,'
            'updated=excluded.updated,reason=excluded.reason',
            (str(school), int(stopped_at), int(time.time()), str(reason or '')[:200]))
    else:
        con.execute(
            'INSERT INTO circle_lifecycle(school,stopped_at,updated,reason) VALUES(?,0,?,?) '
            'ON CONFLICT(school) DO UPDATE SET stopped_at=0,updated=excluded.updated,reason=excluded.reason',
            (str(school), int(time.time()), str(reason or '')[:200]))
    con.commit()


def clear(con, school, now=None):
    """续费/延长后清除停机标记。"""
    _ensure_schema(con)
    try:
        con.execute(
            'INSERT INTO circle_lifecycle(school,stopped_at,updated,reason) VALUES(?,0,?,?) '
            'ON CONFLICT(school) DO UPDATE SET stopped_at=0,updated=excluded.updated,reason=excluded.reason',
            (str(school), int(time.time() if now is None else now), ''))
        con.commit()
    except sqlite3.Error:
        pass


def details(con, school):
    """总后台用：单独读取余额/自配标记，避免正常付费态热路径反复读库。"""
    self_model, _ = _tenant_model(con, school)
    balance, enabled = _credit(con, school)
    return {'credit': int(balance), 'credit_enabled': bool(enabled), 'self_model': bool(self_model)}


def state(con, school, now=None, persist=True):
    now = int(time.time() if now is None else now)
    school = str(school)
    if con is None:
        rc = _connect(timeout=3)
        try:
            return state(rc, school, now, persist=False)
        finally:
            rc.close()
    if persist:
        _ensure_schema(con)
    srow = _school(con, school)
    base = {'school': school, 'state': 'unknown', 'label': '未登记', 'auto': False,
            'login': False, 'write': False, 'starts': 0, 'expires': 0, 'opened': 0,
            'credit': 0, 'credit_enabled': False, 'self_model': False,
            'trial': False, 'paid': False, 'stopped_at': 0, 'stop_days': 0,
            'suspended': False, 'archived': False, 'reason': ''}
    if not srow:
        return base
    _, name, suspended, archived, created, days = srow
    base.update(name=name, suspended=bool(suspended), archived=bool(archived),
                created=int(created or 0))
    if archived or suspended:
        base.update(state='suspended', label='已停用', auto=False, login=False, write=False)
        return base

    svc = _service(con, school)
    if not svc or svc[0] is None or svc[2] is None:
        base.update(state='pending', label='待开通', auto=False, login=False, write=False)
        return base
    opened, starts, expires = int(svc[0] or 0), int(svc[1] or 0), int(svc[2] or 0)
    trip = _trial(con, school)
    paidrow = _paid(con, school)
    paid = bool(paidrow and paidrow[0])
    trial_rec = bool(trip and not trip[1])
    new_trial = bool(created and now < created + TRIAL_SECONDS)
    trial = bool(trial_rec or new_trial)
    base.update(opened=opened, starts=starts, expires=expires,
                paid=paid, trial=trial)
    life = _life_row(con, school)
    stopped_at = int(life[0] or 0) if life else 0

    cutoff = signup_trial_cutoff(con, school, opened, expires, paid)
    if cutoff is not None:
        base.update(expires=cutoff, trial=True)
        if now >= cutoff:
            balance, enabled = _credit(con, school)
            base.update(state='stopped', label='体验已到期', login=True, auto=False, write=False,
                        trial_expired=True, stopped_at=cutoff, credit=int(balance),
                        credit_enabled=bool(enabled), stop_days=(now-cutoff)//86400,
                        reason='体验期已结束，后台仅供查看，可续期恢复')
            return base
        expires = cutoff
        trial = True

    active_period = opened <= now < expires
    if active_period:
        st = 'paid' if paid else 'trial' if trial else 'paid'
        base.update(state=st, label=label(st), auto=True, login=True, write=True,
                    stopped_at=0, stop_days=0, reason='')
        if stopped_at and persist:
            clear(con, school, now)
        return base

    # 工具期已过；3 天新圈体验期仍放行（覆盖已过期但尚未满 72 小时的新圈）。
    if trial and not paid and created and now < created + TRIAL_SECONDS:
        base.update(state='trial', label='体验期', auto=True, login=True, write=True,
                    stopped_at=0, stop_days=0, reason='新圈体验期')
        if stopped_at and persist:
            clear(con, school, now)
        return base

    self_model, _ = _tenant_model(con, school)
    balance, enabled = _credit(con, school)
    base.update(self_model=bool(self_model), credit=int(balance),
                credit_enabled=bool(enabled))
    if (not self_model) and enabled and balance > 0:
        base.update(state='expired_credit', label='到期消耗余额中（禁充）',
                    auto=True, login=True, write=True, stopped_at=0, stop_days=0,
                    reason='工具已到期，继续消耗剩余平台额度')
        if stopped_at and persist:
            clear(con, school, now)
        return base

    if not stopped_at:
        stopped_at = now
        if persist:
            _set_stopped(con, school, stopped_at,
                         '自配模型或平台额度为 0' if self_model else '平台额度为 0')
    stop_days = max(0, (now - stopped_at) // 86400)
    if now - stopped_at >= LOCK_SECONDS:
        if _account_paid_active(con, school, now):
            base.update(state='stopped', label='已停用（同账号有付费圈）', auto=False, login=True,
                        write=False, stopped_at=stopped_at, stop_days=stop_days,
                        reason='同账号存在有效付费圈子，未付费圈子保持可登录，不进入锁定')
        else:
            base.update(state='locked', label='已锁定（超7天）', auto=False, login=True,
                        write=False, stopped_at=stopped_at, stop_days=stop_days,
                        reason='停机超过 7 天，仅保留续期入口')
    else:
        base.update(state='stopped', label='已停用（7天内）', auto=False, login=True,
                    write=False, stopped_at=stopped_at, stop_days=stop_days,
                    reason='自动任务已停止，可续期恢复')
    return base


def read_state(school, now=None):
    return state(None, school, now, persist=False)


def auto_allowed(school, now=None):
    return bool(read_state(school, now).get('auto'))


def sweep(con, now=None):
    now = int(time.time() if now is None else now)
    counts = {}
    try:
        ids = [r[0] for r in con.execute('SELECT id FROM schools WHERE archived=0')]
    except sqlite3.Error:
        return counts
    for school in ids:
        st = state(con, school, now, persist=True)
        counts[st['state']] = counts.get(st['state'], 0) + 1
    return counts
