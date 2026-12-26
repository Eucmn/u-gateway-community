"""School-scoped QQ bot and group configuration."""

import hashlib
import json
import re
import os

SCOPE = 'notification_registry'
OPERATIONS = {
    'offline': '账号掉线',
    'daily': '运营日报',
    'weekly': '运营周报',
    'monthly': '运营月报',
}


def load(con, circle, legacy):
    row = con.execute(
        'SELECT value FROM settings WHERE circle=? AND scope=?', (circle, SCOPE)
    ).fetchone()
    if row:
        return json.loads(row[0])
    state = {'bots': {}, 'groups': {}, 'legacy_group': None}
    for channel in legacy.get('channels', []):
        if channel.get('type') != 'qq' or not channel.get('appid') or not channel.get('secret'):
            continue
        appid = channel['appid']
        state['bots'][appid] = {'name': '机器人 ' + str(appid)[-4:], 'secret': channel['secret']}
        if channel.get('group'):
            group_id = add_group(state, appid, channel['group'], '通知群 ' + str(channel['group'])[-4:])
            if legacy.get('enabled') and state['legacy_group'] is None:
                state['legacy_group'] = group_id
    return state


def callback_current(bot):
    origin = os.environ.get('HUYOU_PUBLIC_ORIGIN','')
    return bool(origin and bot.get('callback_origin') == origin and bot.get('callback_key'))


def public(state, private_bound=None):
    group_bots = {g.get('bot_id') for g in state.get('groups', {}).values() if g.get('bot_id')}
    bound_set = set(private_bound or ())
    return {
        'bots': [{
            'id': key,
            'name': bot['name'],
            'webhook_verified': bool(callback_current(bot) and bot.get('webhook_verified')),
            'verified': bool((callback_current(bot) and bot.get('webhook_verified')) or key in group_bots or key in bound_set),
        } for key, bot in state['bots'].items()],
        'groups': [{'id': key, 'name': group['name'], 'bot_id': group['bot_id']}
                   for key, group in state['groups'].items()],
        'legacy_group': state.get('legacy_group'),
        'routes': state.get('routes', {}),
    }


def mark_webhook_verified(con, circle, bot_id, now=None):
    import time as _time
    row = con.execute(
        'SELECT value FROM settings WHERE circle=? AND scope=?', (circle, SCOPE),
    ).fetchone()
    if not row:
        return False
    try:
        state = json.loads(row[0])
    except Exception:
        return False
    bot = (state.get('bots') or {}).get(bot_id)
    if not isinstance(bot, dict) or not callback_current(bot):
        return False
    if bot.get('webhook_verified'):
        return True
    bot['webhook_verified'] = True
    bot['webhook_verified_at'] = int(_time.time() if now is None else now)
    save(con, circle, state)
    return True


def save(con, circle, state):
    con.execute(
        'INSERT OR REPLACE INTO settings VALUES (?,?,?)',
        (circle, SCOPE, json.dumps(state, ensure_ascii=False)),
    )


def save_legacy(con, circle, scope, state):
    """Save old notification settings within the caller's transaction."""
    con.execute(
        'INSERT OR REPLACE INTO settings VALUES (?,?,?)',
        (circle, scope, json.dumps(state, ensure_ascii=False)),
    )


def add_bot(state, appid, secret, name, verify):
    if not isinstance(appid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{4,64}', appid):
        raise ValueError('QQ 机器人 AppID 不正确')
    if not isinstance(secret, str) or not secret.strip() or len(secret) > 200:
        raise ValueError('请填写有效的 AppSecret')
    if appid in state['bots']:
        raise ValueError('这个机器人已配置')
    if not verify(appid, secret):
        raise ValueError('QQ 平台未通过机器人凭据验证，请核对 AppID 与 AppSecret 是否正确')
    state['bots'][appid] = {'name': str(name or appid).strip()[:60], 'secret': secret}


def group_channel(state, group_id):
    group = state['groups'].get(group_id)
    if not group or group['bot_id'] not in state['bots']:
        raise ValueError('请选择本校已绑定的通知群')
    appid = group['bot_id']
    return {'appid': appid, 'secret': state['bots'][appid]['secret'], 'group': group['openid']}


def add_group(state, bot_id, openid, name, verify=None):
    if bot_id not in state['bots']:
        raise ValueError('请选择本校已经配置的机器人')
    if not isinstance(openid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', openid):
        raise ValueError('群 OpenID 不正确')
    group_id = hashlib.sha256(f'{bot_id}:{openid}'.encode()).hexdigest()
    if group_id in state['groups']:
        raise ValueError('这个机器人已经绑定该群')
    if verify and not verify({'appid': bot_id, 'secret': state['bots'][bot_id]['secret'], 'group': openid}):
        raise ValueError('群绑定校验失败，请检查对应 QQ 群内是否已开启机器人的主动发言权限。建议将机器人设为群管理员。')
    state['groups'][group_id] = {'bot_id': bot_id, 'openid': openid,
                                 'name': str(name or '通知群').strip()[:60]}
    return group_id


def remove_group(state, group_id, in_use):
    in_use = set(in_use) | {route['id'] for route in state.get('routes', {}).values()
                            if route['type'] == 'group'}
    if group_id in in_use:
        raise ValueError('请先把使用此群的通知切换到其他接收方式')
    if group_id not in state['groups']:
        raise ValueError('群绑定不存在')
    channel = group_channel(state, group_id)
    del state['groups'][group_id]
    if group_id == state.get('legacy_group'):
        state['legacy_group'] = None
    return channel


def remove_bot(state, appid, in_use):
    in_use = set(in_use) | {route['id'] for route in state.get('routes', {}).values()
                            if route['type'] == 'private'}
    if appid in in_use or any(group['bot_id'] == appid for group in state['groups'].values()):
        raise ValueError('请先解除这个机器人的通知和群绑定')
    if appid not in state['bots']:
        raise ValueError('机器人不存在')
    del state['bots'][appid]


def set_route(state, event, route, private_bound):
    if event not in OPERATIONS:
        raise ValueError('未知通知类型')
    routes = state.setdefault('routes', {})
    if route is None:
        routes.pop(event, None)
        return
    kind, target = route.get('type'), route.get('id')
    if not isinstance(target, str):
        raise ValueError('通知接收方格式错误')
    if kind == 'group':
        group_channel(state, target)
    elif kind == 'private':
        if target not in state['bots'] or not private_bound(target):
            raise ValueError('请先绑定接收私信的 QQ')
    else:
        raise ValueError('请选择私信或群通知')
    routes[event] = {'type': kind, 'id': target}
