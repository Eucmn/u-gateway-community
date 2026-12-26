"""Standalone offline QQ callback regression. Run python tests/test_qq_callback.py.

The HTTP server binds only to loopback. The HTTPS host and origin stand in
for headers forwarded by a reverse proxy. No QQ or platform account is used.
"""

from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run


BOT = 'offlinebot'
ORIGIN = 'https://school.example.org'
NEW_ORIGIN = 'https://new-school.example.org'
REGISTRY = '/api/notification-registry'
BLOCKED = []


def offline(event, args):
    if ((event in ('socket.connect', 'socket.bind') and args[1][0] != '127.0.0.1')
            or (event == 'socket.getaddrinfo' and args[0] != '127.0.0.1')
            or event in ('urllib.Request', 'subprocess.Popen', 'os.system')):
        BLOCKED.append(event)
        raise PermissionError('Only loopback is allowed in this test')


class Client:
    def __init__(self, args):
        self.port = args.port
        self.origin = args.public_origin or f'http://127.0.0.1:{self.port}'
        self.host = urlsplit(self.origin).netloc
        self.cookie = ''
        self.key = ''

    def request(self, path, payload=None, *, status=200, callback=False, headers=None):
        request_headers = {'Host': self.host, 'Content-Type': 'application/json'}
        if callback:
            request_headers['X-Bot-Appid'] = BOT
        else:
            request_headers.update({'Origin': self.origin, 'Cookie': self.cookie, 'X-Api-Key': self.key})
        request_headers.update(headers or {})
        raw = payload
        if payload is not None and not isinstance(payload, bytes):
            raw = json.dumps(payload).encode('utf-8')
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)) as conn:
            conn.request('GET' if raw is None else 'POST', path, raw, request_headers)
            response = conn.getresponse()
            content = response.read().decode('utf-8')
            expected = status if isinstance(status, tuple) else (status,)
            assert response.status in expected, (('callback' if callback else path), response.status, status)
            cookie = response.getheader('Set-Cookie')
            if callback:
                assert not cookie, 'Callback must not start a browser session'
            elif cookie:
                assert ('; Secure' in cookie) == self.origin.startswith('https://')
                self.cookie = cookie.split(';')[0]
            return json.loads(content) if raw is not None else content

    def login(self, credentials, code_path):
        if code_path.exists():
            self.request(run.SETUP_PATH, {**credentials, 'code': code_path.read_text().strip()})
        else:
            self.request(run.LOGIN_PATH, credentials)
        page = self.request('/')
        import server
        self.key = next(key for key in reversed(server.API_KEYS) if key in page)
        assert self.cookie and self.key

    def setup(self, bot=BOT, status=200):
        return self.request(REGISTRY, {'action': 'pair_setup', 'id': bot}, status=status)

    def verified(self, expected):
        status = self.request(REGISTRY, {'action': 'status'})
        bot, = status['bots']
        assert bot['id'] == BOT
        assert bot['webhook_verified'] is expected
        assert not {'secret', 'callback_key', 'callback', 'callback_origin'}.intersection(bot)

    def challenge(self, path, secret):
        token, stamp = secrets.token_hex(12), str(int(time.time()))
        challenge = {'op': 13, 'd': {'event_ts': stamp, 'plain_token': token}}
        response = self.request(path, challenge, callback=True)
        assert response['plain_token'] == token
        key = Ed25519PrivateKey.from_private_bytes(secret.encode('ascii'))
        key.public_key().verify(bytes.fromhex(response['signature']), (stamp + token).encode('ascii'))
        self.verified(True)
        # A signed event with no side effects also exercises the event handler.
        event = b'{"op":0,"t":"OFFLINE_TEST","d":{}}'
        headers = {'X-Signature-Timestamp': stamp,
                   'X-Signature-Ed25519': key.sign(stamp.encode('ascii') + event).hex()}
        assert self.request(path, event, callback=True, headers=headers) == {'op': 12}
        self.request(path, event, callback=True, status=403)


@contextmanager
def application(directory, origin, credentials):
    args = run.arguments(['--data-dir', directory, '--no-background', '--public-origin', origin])
    school, code_path = run.initialize(args)
    import server
    import registry
    import bridge
    assert not bridge.configured()
    with registry.connect() as con:
        con.execute("UPDATE tenants SET circle='42' WHERE school=?", (school,))
        con.execute("UPDATE schools SET name='测试圈' WHERE id=?", (school,))
    server.CIRCLE = '42'
    with server.ExclusiveHTTPServer(('127.0.0.1', 0), server.Handler) as httpd:
        args.port = server.SCHOOL_PORT = httpd.server_port
        httpd.RequestHandlerClass = run.make_handler(server, args, code_path)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
        thread.start()
        try:
            client = Client(args)
            client.login(credentials, code_path)
            yield school, client
        finally:
            httpd.shutdown()
            thread.join()


def main():
    if not __debug__:
        raise RuntimeError('Run without -O')
    for name in list(os.environ):
        if name.startswith('HUYOU_'):
            del os.environ[name]
    sys.addaudithook(offline)
    credentials = {'username': 'local_admin', 'password': secrets.token_urlsafe(24)}
    secret = secrets.token_hex(16)
    probe = {'op': 13, 'd': {'plain_token': 'test', 'event_ts': str(int(time.time()))}}
    with tempfile.TemporaryDirectory() as directory, run.instance_lock(Path(directory)):
        with application(directory, '', credentials) as (school, local):
            import notify
            # The QQ token response alone is simulated, all application state is real and disposable.
            with patch.object(notify, '_post_json', return_value=(True, '{"access_token":"offline"}')) as verify:
                local.request(REGISTRY, {'action': 'add_bot', 'name': '测试机器人',
                                         'appid': BOT, 'secret': secret})
                verify.assert_called_once()
            local.verified(False)
            assert 'error' in local.setup(status=400)
            local.request(f'/api/qq-pair/{school}/{BOT}/' + 'a' * 32, probe, callback=True, status=403)
            print('PASS local bot configuration, no public callback without HTTPS origin')

        with application(directory, ORIGIN, credentials) as (school, client):
            callback = client.setup()['callback']
            assert callback == client.setup()['callback']
            path = urlsplit(callback).path
            assert callback == ORIGIN + path
            assert re.fullmatch(fr'/api/qq-pair/{re.escape(school)}/{BOT}/[A-Za-z0-9_-]{{32}}', path)
            bad_key = path[:-1] + ('a' if path[-1] != 'a' else 'b')
            client.setup('missingbot', status=400)
            for wrong_path, extra_headers in [
                (bad_key, {}),
                (path + '/extra', {}),
                (path.replace(school, 'other-school'), {}),
                (path, {'Host': 'other.example.org'}),
                (path, {'Origin': 'https://other.example.org'}),
                (path, {'Cookie': client.cookie}),
                (path, {'X-Bot-Appid': 'otherbot'}),
                (path.replace(BOT, 'otherbot'), {'X-Bot-Appid': 'otherbot'}),
            ]:
                client.request(wrong_path, probe, callback=True, headers=extra_headers, status=(403, 404))
            client.request(path, {'op': 13, 'd': {}}, callback=True, status=400)
            client.request(path, probe, status=404)
            client.verified(False)
            print('PASS invalid Host, origin, path, school, bot, key, cookie and malformed challenge')
            client.challenge(path, secret)
            assert callback == client.setup()['callback']
            client.verified(True)
            print('PASS offline signed challenge and event, stable callback on same origin')

        with application(directory, 'https://SCHOOL.example.org:443/', credentials) as (_, restarted):
            restarted.verified(True)
            assert restarted.setup()['callback'] == callback
            print('PASS persisted callback and verification for equivalent HTTPS origin')

        with application(directory, NEW_ORIGIN, credentials) as (_, changed):
            changed.verified(False)
            changed.request(path, probe, callback=True, status=(403, 404))
            new_callback = changed.setup()['callback']
            new_path = urlsplit(new_callback).path
            assert new_callback == NEW_ORIGIN + new_path and new_path != path
            assert changed.setup()['callback'] == new_callback
            changed.request(path, probe, callback=True, status=(403, 404))
            changed.verified(False)
            changed.challenge(new_path, secret)
            print('PASS changed origin resets verification and revokes old callback')
    assert not BLOCKED, BLOCKED
    print('PASS loopback only, no external attempts')


if __name__ == '__main__':
    main()
