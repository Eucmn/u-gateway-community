"""Deliver school operations notifications through the selected QQ destination."""

import datetime
import json
from urllib.parse import quote

import notification_registry
import private_binding

SHANGHAI = datetime.timezone(datetime.timedelta(hours=8), '北京时间')


def send(con, circle, state, event, text, qq):
    route = state.get('routes', {}).get(event)
    return send_route(con, circle, state, route, text, qq)


def send_route(con, circle, state, route, text, qq):
    if not route:
        return False
    if route['type'] == 'group':
        return qq._qq(notification_registry.group_channel(state, route['id']), text)[0]
    bot_id = route['id']
    bot = state['bots'].get(bot_id)
    openid = private_binding.target(con, circle, bot_id)
    if not bot or not openid:
        return False
    token, _error = qq._qq_token(bot_id, bot['secret'])
    if not token:
        return False
    status, result = qq._qq_group_post(
        '/v2/users/' + quote(openid, safe='') + '/messages',
        {'content': text[:4000], 'msg_type': 0}, token,
    )
    return status in (200, 201) and bool(result.get('id') or result.get('msg_id'))


def _report_windows(today):
    previous_day = today - datetime.timedelta(days=1)
    yield 'daily', previous_day, today
    monday = today - datetime.timedelta(days=today.weekday())
    yield 'weekly', monday - datetime.timedelta(days=7), monday
    month = today.replace(day=1)
    yield 'monthly', (month - datetime.timedelta(days=1)).replace(day=1), month


def tick(con, circle, state, qq, online, *, now):
    routes = state.get('routes', {})
    if not routes:
        return
    con.execute("""CREATE TABLE IF NOT EXISTS school_notice_delivery(
        circle TEXT, event TEXT, period TEXT, result TEXT,
        PRIMARY KEY(circle,event,period))""")
    notices = []
    local = datetime.datetime.fromtimestamp(now, SHANGHAI)
    if local.hour >= 9:
        for event, start, end in _report_windows(local.date()):
            if event not in routes:
                continue
            period = start.isoformat()
            seen = con.execute(
                'SELECT 1 FROM school_notice_delivery WHERE circle=? AND event=? AND period=?',
                (circle, event, period),
            ).fetchone()
            if seen:
                continue
            # Separate confirmed posts from requests still awaiting verification.
            rows = con.execute(
                """SELECT kind,state,count(*) FROM posting_queue
                   WHERE circle=? AND day>=? AND day<?
                   AND state IN ('verified','submitted','unknown') GROUP BY kind,state""",
                (circle, period, end.isoformat()),
            ).fetchall()
            confirmed = sum(count for _, status, count in rows if status == 'verified')
            pending = sum(count for _, status, count in rows if status != 'verified')
            notices.append((event, period, f'【{notification_registry.OPERATIONS[event]}】'
                            f'{period} 至 {(end - datetime.timedelta(days=1)).isoformat()}\n'
                            f'已确认发布：{confirmed}\n待核对：{pending}'))
    if 'offline' in routes and online is not None and type(online.get('online')) is bool:
        latest = con.execute(
            'SELECT value FROM settings WHERE circle=? AND scope=?',
            (circle, 'operations_online'),
        ).fetchone()
        old = json.loads(latest[0]) if latest else {}
        if online.get('at', 0) > old.get('at', 0):
            if old.get('online') is True and online['online'] is False:
                notices.append(('offline', str(online['at']), '【账号掉线】本校管理员账号需要重新授权。'))
            with con:
                con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',
                            (circle, 'operations_online', json.dumps(online)))
    for event, period, text in notices:
        with con:
            claim = con.execute(
                'INSERT OR IGNORE INTO school_notice_delivery VALUES(?,?,?,?)',
                (circle, event, period, '待核对'),
            )
        if not claim.rowcount:
            continue
        try:
            result = '成功' if send(con, circle, state, event, text, qq) else '失败'
        except Exception:
            result = '失败'
        with con:
            con.execute('UPDATE school_notice_delivery SET result=? WHERE circle=? AND event=? AND period=?',
                        (result, circle, event, period))
