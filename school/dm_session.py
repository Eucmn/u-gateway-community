"""Explicit private-message session controls for an existing Huyou login."""

from copy import copy
from urllib.parse import urlsplit

import bridge


ROUTES = {
    'status': ('/dm-poll/api/v2/newmsgcount', 'dm-spc-ol.sns.sohu.com', False),
    'connect': ('/dm/api/v2/login', 'dm-ol.sns.sohu.com', True),
    'send': ('/dm/api/v2/message', 'dm-ol.sns.sohu.com', True),
    'history': ('/dm/api/v3/message', 'dm-ol.sns.sohu.com', False),
}


def exchange(current, action, params=None):
    path, host, post = ROUTES[action]
    client = bridge.Session()
    client.uid = current.uid
    client.authorized = current.authorized
    for cookie in current.jar:
        client.jar.set_cookie(copy(cookie))
    request = client.request

    def route(url, data=None, headers=None):
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc, parts.path, data is not None) != (
            'https', 'cs-ol.sns.sohu.com', path, post
        ):
            raise ValueError('私信请求目标无效')
        return request(parts._replace(netloc=host).geturl(), data, headers)

    client.request = route
    return client.core(path, params, post=post)


def _call(current, action):
    return exchange(current, action).get('status')


def handle(session, action):
    if action not in {'status', 'connect'}:
        raise ValueError('私信连接操作无效')
    if not session.authorized:
        return {'state': 'authorization_required'}
    if action == 'connect':
        code = _call(session, 'connect')
        if code != 100000:
            return {'state': 'disconnected' if code == 800100 else 'unavailable', 'code': code}
    code = _call(session, 'status')
    return {
        'state': 'connected' if code == 100000 else 'disconnected' if code == 800100 else 'unavailable',
        'code': code,
    }
