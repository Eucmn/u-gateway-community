"""狐友客户端。仅供获授权的管理员在其管理范围内使用。"""
import base64
import hashlib
import http.cookiejar
import json
import os
import secrets
import threading
import importlib.util
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import huyou_403_cooldown as upstream_guard

ROOT = Path(__file__).parent
KEY = secrets.token_urlsafe(32)
LOCK = threading.Lock()
PORT = 18763
def _vault_path():
    """会话文件必须按学校分开放：先看 HUYOU_VAULT，再看 HUYOU_WORK，最后才回落到老路径。"""
    direct = os.environ.get('HUYOU_VAULT')
    if direct:
        return Path(direct)
    work = os.environ.get('HUYOU_WORK')
    if work:
        return Path(work) / 'huyou-session.dpapi'
    return ROOT.parent.parent / 'work' / 'huyou-session.dpapi'


VAULT = _vault_path()


CLIENT_FIELDS = ('HUYOU_APP_ID', 'HUYOU_CLIENT_ID', 'HUYOU_CLIENT_SECRET')


def missing_client_fields():
    """Local presence check only. Never expose environment values."""
    return tuple(k for k in CLIENT_FIELDS if not os.environ.get(k, '').strip())


def configured():
    return not missing_client_fields()


class Session:
    def __init__(self, vault_path=None):
        self.vault_path = Path(vault_path) if vault_path else VAULT
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.jar))
        self.serial = None
        self.created = 0
        self.authorized = False
        self.uid = ''

    def cookies(self):
        return {c.name: urllib.parse.unquote(c.value) for c in self.jar}

    def request(self, url, data=None, headers=None, proxy=None):
        h = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://hy.sns.sohu.com/',
             'Origin': 'https://hy.sns.sohu.com'}
        h.update(headers or {})
        if data is not None:
            data = urllib.parse.urlencode(data).encode()
            h['Content-Type'] = 'application/x-www-form-urlencoded'
        opener = self.opener
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({'http': proxy, 'https': proxy}),
                urllib.request.HTTPCookieProcessor(self.jar),
            )
        with opener.open(urllib.request.Request(url, data=data, headers=h), timeout=20) as r:
            return r.read()

    def core(self, path, params=None, post=False, proxy=None):
        if path.startswith('/circle/bump/'):
            return {'status': 40300, 'desc': '填充号相关接口已暂停'}

        if not configured():
            raise ValueError("请先在部署端配置获授权的狐友客户端凭据")
        cv = self.cookies()
        stamp = str(int(time.time() * 1000))
        nonce = (hex(int(stamp))[2:] + secrets.token_hex(16))[:32]
        p = dict(params or {})
        p.update(flyer=stamp, appid=__import__('os').environ['HUYOU_APP_ID'], app_key_vs='6.24.0')
        parts = [f'{k}={v}' for k, v in p.items() if v is not None]
        parts += ['s-nonce=' + nonce, 'S-VS=6.24.0']
        p['sig'] = hashlib.md5((''.join(sorted(parts)) + __import__('os').environ['HUYOU_CLIENT_SECRET']).encode()).hexdigest()
        h = {'S-PID': self.uid or cv.get('hyuid', ''), 'S-PPID': cv.get('pchypp', ''),
             'S-VS': '6.24.0', 'S-CID': cv.get('gidinf', ''),
             'gid': cv.get('gidinf', ''), 'token': cv.get('pchytk', ''),
             'P-APPID': __import__('os').environ['HUYOU_CLIENT_ID'], 'appid': __import__('os').environ['HUYOU_APP_ID'], 's-nonce': nonce, 'flyer': stamp}
        url = 'https://cs-ol.sns.sohu.com' + path
        try:
            if post:
                raw = self.request(url, p, h, proxy=proxy)
            else:
                raw = self.request(url + '?' + urllib.parse.urlencode(p), headers=h, proxy=proxy)
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                upstream_guard.report_denial(exc, path)
            raise
        data = json.loads(raw)
        if isinstance(data,dict) and data.get('status')==100000:
            upstream_guard.observed(path,True)
        return data

    def create(self):
        if not configured():
            return {'state':'error','message':'请先在部署端配置获授权的狐友客户端凭据。'}
        self.__init__(self.vault_path)
        self.request('https://hy.sns.sohu.com/')
        self.request('https://v4.passport.sohu.com/i/cookie/common?callback=probe')
        result = self.core('/v8/login/qrcode/create', post=True)
        if result.get('status') != 100000:
            return {'state': 'error', 'status': result.get('status'), 'message': result.get('desc')}
        data = result['data']
        self.serial = data['serialno']
        self.created = time.monotonic()
        qr = data['codeBase64']
        if not qr.startswith('data:image/'):
            qr = 'data:image/png;base64,' + qr
        return {'state': 'waiting', 'image': qr}

    def poll(self):
        if self.authorized:
            return {'state': 'authorized'}
        if not self.serial or time.monotonic() - self.created > 180:
            return {'state': 'expired'}
        result = json.loads(self.request('https://pol.passport.sohu.com/passportapi/polling/apptkbyhy',
            {'serialno': self.serial, 'appid': __import__('os').environ['HUYOU_CLIENT_ID'], 'timestamp': int(time.time()*1000),
             'gid': self.cookies().get('gidinf', '')}))
        if result.get('code') == 0:
            # Require actual login cookies, do not treat polling success alone as authorization.
            cv = self.cookies()
            if cv.get('pchytk') and cv.get('pchypp'):
                profile = self.core('/v6/users/show_reduced',
                    {'user_id': cv['pchypp'], 'log_user_id': cv['pchypp']}, post=True)
                if isinstance(profile,dict) and profile.get('status')==100000:
                    uid = str((profile.get('data') or {}).get('userId') or '')
                    if uid.isascii() and uid.isdigit() and len(uid)<=30 and int(uid)>0:
                        self.uid = uid
                        self.authorized = True
                if self.authorized:
                    self.save()
            return {'state': 'authorized' if self.authorized else 'incomplete',
                    'message': '登录确认完成，但授权信息不完整' if not self.authorized else ''}
        return {'state': 'waiting' if result.get('code') == 100 else 'expired'}

    def _auth_signature(self):
        return tuple(sorted((c.domain, c.path, c.name, c.value) for c in self.jar
                            if c.name in {'pchytk', 'pchypp'}))

    def save(self):
        from vault import save
        save(self.vault_path, {'uid': self.uid, 'cookies': [c.__dict__ for c in self.jar]})
        self._saved_auth = self._auth_signature()

    def persist_verified_auth(self):
        current = self._auth_signature()
        if (self.authorized and self.uid and self.cookies().get('pchytk')
                and self.cookies().get('pchypp') and current != getattr(self, '_saved_auth', None)):
            self.save()

    def restore(self):
        if not self.vault_path.exists():
            return
        from vault import load
        value = load(self.vault_path)
        for fields in value['cookies']:
            fields['rest'] = fields.pop('_rest', {})
            self.jar.set_cookie(http.cookiejar.Cookie(**fields))
        self.uid = value['uid']
        self.authorized = bool(self.uid and self.cookies().get('pchytk'))
        if self.authorized:
            self._saved_auth = self._auth_signature()

    def inspect(self, circle):
        if not self.authorized:
            return {'state': 'error', 'message': '请先扫码授权'}
        if circle:
            if not circle.isdigit() or len(circle) > 30:
                return {'state': 'error', 'message': '圈子 ID 应为数字'}
            result = self.core('/circle/bump/user/list/v20', {'circle_id': circle, 'query_type': 2})
            users = (result.get('data') or {}).get('list', [])
            return {'state': 'result', 'status': result.get('status'), 'message': result.get('desc'),
                    'identities': [{'id': u.get('userId'), 'name': u.get('userName'), 'status': u.get('status')} for u in users]}
        result = self.core('/circle/manage/joined/list/v20', {'score': 0, 'count': 20})
        # Only return structural evidence until response schema is known. Never expose tokens.
        d = result.get('data')
        return {'state': 'result', 'status': result.get('status'), 'message': result.get('desc'),
                'data_type': type(d).__name__, 'fields': list(d) if isinstance(d, dict) else [],
                'note': '此结果只证明该请求的返回状态，不代表全部管理功能已接通'}


SESSION = Session()
try:
    SESSION.restore()
except Exception:
    # A vault belonging to another Windows user is not readable; require fresh login.
    pass
