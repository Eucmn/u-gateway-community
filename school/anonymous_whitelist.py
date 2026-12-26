"""管理员匿名白名单复检：仅北京时间 19:00-次日 07:00，单圈单次。"""
import datetime
import json
import time
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Asia/Shanghai')
MESSAGE = '管理员刷新匿名昵称失败，请确认是否已开通官方匿名区白名单'
NIGHT_HINT = '需在 19:00 后点击复检'
PAUSE_SCOPE = 'anon_daily_pause'


def _now(now=None):
    return int(time.time() if now is None else now)


def _day(now=None):
    return datetime.datetime.fromtimestamp(_now(now), ZONE).date().isoformat()


def check_window(now=None):
    hour = datetime.datetime.fromtimestamp(_now(now), ZONE).hour
    return hour >= 19 or hour < 7


def current_pause(con, circle, now=None):
    row = con.execute(
        "SELECT value FROM settings WHERE circle=? AND scope=?", (str(circle), PAUSE_SCOPE)
    ).fetchone()
    if not row:
        return None
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        value = {}
    if str(value.get('day') or '') != _day(now):
        return None
    reason = str(value.get('reason') or MESSAGE)
    if '白名单' in reason or '昵称' in reason:
        reason = MESSAGE
    return {'day': value.get('day'), 'reason': reason, 'at': int(value.get('at') or 0),
            'can_check': check_window(now), 'hint': '' if check_window(now) else NIGHT_HINT}


def clear_pause(con, circle):
    return con.execute(
        "DELETE FROM settings WHERE circle=? AND scope=?", (str(circle), PAUSE_SCOPE)
    ).rowcount


def check(session, con, circle, now=None):
    """夜间执行一次管理员匿名昵称刷新；成功清除当日暂停，失败保持并返回上游原因。"""
    now = _now(now)
    if not check_window(now):
        raise ValueError(NIGHT_HINT)
    import anonymous_identity
    result = anonymous_identity.refresh_admin_detail(session, con, circle, now=now)
    if not result.get('ok'):
        reason = str(result.get('reason') or MESSAGE)
        con.execute(
            "INSERT OR REPLACE INTO settings VALUES(?,?,?)",
            (str(circle), PAUSE_SCOPE,
             json.dumps({'day': _day(now), 'reason': MESSAGE, 'detail': reason[:160], 'at': now},
                        ensure_ascii=False)),
        )
        con.execute(
            "INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
            (str(circle), 'posting', now,
             json.dumps({'action': '管理员匿名白名单复检', 'result': '失败',
                         'reason': reason[:160]}, ensure_ascii=False)),
        )
        con.commit()
        return {'ok': False, 'state': 'failed', 'reason': reason,
                'message': '检测未通过，匿名发帖仍暂停'}
    clear_pause(con, circle)
    con.execute(
        "INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
        (str(circle), 'posting', now,
         json.dumps({'action': '管理员匿名白名单复检', 'result': '通过',
                     'reason': '已清除当日暂停'}, ensure_ascii=False)),
    )
    con.commit()
    return {'ok': True, 'state': 'verified', 'message': '检测通过，已恢复匿名发帖'}