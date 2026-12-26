"""One-time signed tickets shared by the U portal, Huyou gateway and channel admin."""
import base64
import hashlib
import hmac
import json
import secrets
import threading
import time

MAX_TICKET = 4096
MAX_TTL = 600


class TicketError(ValueError):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def read_key(path: str) -> bytes:
    try:
        with open(path, 'rb') as f:
            key = f.read().strip()
    except OSError as e:
        raise TicketError('SSO 密钥不可用（%s）' % type(e).__name__) from None
    if len(key) < 24:
        raise TicketError('SSO 密钥不可用')
    return key


def make_ticket(key: bytes, aud: str, sub: str, name: str = '', ttl: int = 60,
                nonce: str | None = None, now: int | None = None) -> str:
    if not key:
        raise TicketError('SSO 密钥不可用')
    now = int(time.time() if now is None else now)
    ttl = max(10, min(MAX_TTL, int(ttl)))
    payload = {
        'v': 1,
        'aud': str(aud),
        'sub': str(sub),
        'name': str(name)[:80],
        'iat': now,
        'exp': now + ttl,
        'nonce': nonce or secrets.token_urlsafe(12),
    }
    body = _b64(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    sig = _b64(hmac.new(key, body.encode('ascii'), hashlib.sha256).digest())
    return body + '.' + sig


class NonceCache:
    """Each ticket may be accepted once while its short TTL is alive."""

    def __init__(self):
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def use(self, nonce: str, exp: int) -> bool:
        now = int(time.time())
        with self._lock:
            if len(self._seen) > 5000:
                self._seen = {k: v for k, v in self._seen.items() if v > now}
            if self._seen.get(nonce, 0) > now:
                return False
            self._seen[nonce] = exp
            return True


def verify(ticket: str, key: bytes, aud: str, nonces: NonceCache | None = None,
           now: int | None = None) -> dict:
    if not key:
        raise TicketError('SSO 密钥不可用')
    ticket = str(ticket or '')
    if not ticket or len(ticket) > MAX_TICKET or ticket.count('.') != 1:
        raise TicketError('登录链接无效')
    body, sig = ticket.split('.', 1)
    want = _b64(hmac.new(key, body.encode('ascii'), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, want):
        raise TicketError('登录链接无效')
    try:
        payload = json.loads(_unb64(body))
    except Exception:
        raise TicketError('登录链接无效') from None
    if not isinstance(payload, dict) or payload.get('v') != 1:
        raise TicketError('登录链接无效')
    now = int(time.time() if now is None else now)
    try:
        exp, iat = int(payload.get('exp', 0)), int(payload.get('iat', 0))
    except (TypeError, ValueError):
        raise TicketError('登录链接无效') from None
    if str(payload.get('aud') or '') != str(aud):
        raise TicketError('登录链接不属于当前入口')
    if not str(payload.get('sub') or '').strip():
        raise TicketError('登录链接无效')
    if exp < now:
        raise TicketError('登录链接已过期，请回到 U 重新进入')
    if exp - iat > MAX_TTL or iat > now + 120:
        raise TicketError('登录链接无效')
    nonce = str(payload.get('nonce') or '')
    if not nonce:
        raise TicketError('登录链接无效')
    if nonces is not None and not nonces.use(nonce, exp):
        raise TicketError('登录链接已经使用过，请回到 U 重新进入')
    return payload
