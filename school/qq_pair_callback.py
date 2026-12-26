"""Process signed QQ callbacks for one preselected school and bot."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()


import hmac
import json
import time
import threading
import re
from collections import OrderedDict
from urllib.parse import quote

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import private_binding


def handle(con, circle, bot_id, secret, callback_key, supplied_key, headers, body, *,
           now=None, school=None, relay_school=None):
    relay = relay_school is not None
    # Include a distinct random key in each registered callback URL. Even QQ's
    # initial challenge must reach the address provisioned for this school/bot.
    if not relay and (not callback_key or not hmac.compare_digest(callback_key, supplied_key)):
        return 403, {}
    if headers.get('X-Bot-Appid') != bot_id:
        return 403, {}
    if not secret or not isinstance(body, bytes) or len(body) > 16384:
        return 400, {}
    raw_secret = secret.encode('utf-8')
    seed = (raw_secret * ((32 + len(raw_secret) - 1) // len(raw_secret)))[:32]
    key = Ed25519PrivateKey.from_private_bytes(seed)
    try:
        envelope = json.loads(body)
    except (ValueError, UnicodeError):
        return 400, {}
    if not isinstance(envelope, dict) or not isinstance(envelope.get('d'), dict):
        return 400, {}
    data = envelope['d']
    if envelope.get('op') == 13:
        if relay:
            return 403, {}
        plain = data.get('plain_token')
        stamp = data.get('event_ts')
        if (not isinstance(plain, str) or not 1 <= len(plain) <= 128
                or not isinstance(stamp, str) or not stamp.isascii() or not stamp.isdecimal()):
            return 400, {}
        try:
            import notification_registry as _nr
            with con:
                _nr.mark_webhook_verified(con, circle, bot_id, now=now)
            print(f'[qq-pair] bot={bot_id} op=13 webhook_verified=True', flush=True)
        except Exception as _exc:
            print(f'[qq-pair] bot={bot_id} op=13 mark_verified_err={type(_exc).__name__}', flush=True)
        return 200, {'plain_token': plain, 'signature': key.sign((stamp + plain).encode()).hex()}
    try:
        stamp = headers.get('X-Signature-Timestamp', '')
        clock = time.time() if now is None else now
        if not stamp.isascii() or not stamp.isdecimal() or abs(clock - int(stamp)) > 300:
            return 403, {}
        if relay:
            expected = hmac.digest(raw_secret, b'huyou-qq-pair:' + relay_school.encode()
                                   + b':' + stamp.encode('ascii') + b':' + body, 'sha256')
            seen = bytes.fromhex(headers.get('X-Huyou-Relay-Signature', ''))
            if not hmac.compare_digest(expected, seen):
                return 403, {}
        else:
            signature = bytes.fromhex(headers.get('X-Signature-Ed25519', ''))
            key.public_key().verify(signature, stamp.encode('ascii') + body)
    except (ValueError, InvalidSignature):
        return 403, {}
    group_event = envelope.get('t')
    if (not relay and envelope.get('op') == 0
            and group_event in ('GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE')):
        _handle_group_command(bot_id, secret, data, clock, group_event)
        return 200, {'op': 12}
    accepted = False
    if envelope.get('op') == 0:
        with con:
            accepted = private_binding.accept_private_event(
                con, bot_id, envelope.get('t'), data, now=now, circle=circle, school=school,
            )
    if accepted and not relay:
        event_id = data.get('id')
        if isinstance(event_id, str) and event_id and len(event_id) <= 256:
            threading.Thread(
                target=_reply_bound, args=(bot_id, secret, data['author']['user_openid'], event_id),
                daemon=True,
            ).start()
    print(f'[qq-pair] bot={bot_id} op={envelope.get("op")} t={envelope.get("t")} accepted={accepted}', flush=True)
    return (200, {'bound': accepted}) if relay else (200, {'op': 12})


def _reply_bound(bot_id, secret, openid, event_id):
    import notify
    try:
        token, _ = notify._qq_token(bot_id, secret)
        if not token:
            print('[qq-pair] confirmation token unavailable', flush=True)
            return
        code, result = notify._qq_group_post(
            '/v2/users/' + quote(openid, safe='') + '/messages',
            {'content': '已绑定', 'msg_type': 0, 'msg_id': event_id, 'msg_seq': 1}, token,
        )
        confirmed = code in (200, 201) and bool(result.get('id') or result.get('msg_id'))
        print(f'[qq-pair] confirmation accepted={confirmed} http={code}', flush=True)
    except Exception as exc:
        print(f'[qq-pair] confirmation error={type(exc).__name__}', flush=True)



_group_events = OrderedDict()
_group_lock = threading.Lock()


def _handle_group_command(bot_id, secret, data, now, group_event='GROUP_AT_MESSAGE_CREATE'):
    import unicodedata
    content = unicodedata.normalize('NFKC', str(data.get('content') or ''))
    content = ''.join(ch for ch in content if unicodedata.category(ch) != 'Cf')
    command = re.sub(r'<@!?[^>]+>', '', content).strip().lstrip('/')
    if re.sub(r'\s+', '', command).casefold() not in {'获取群id', '获取群openid'}:
        return
    print(f'[qq-pair] bot={bot_id} group command matched event={group_event}', flush=True)
    group_id, event_id = data.get('group_openid'), data.get('id')
    if not isinstance(group_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', group_id):
        print(f'[qq-pair] bot={bot_id} group command missing or invalid group OpenID', flush=True)
        return
    if not isinstance(event_id, str) or not event_id or len(event_id) > 256:
        print(f'[qq-pair] bot={bot_id} group command missing or invalid message ID', flush=True)
        return
    key = (bot_id, group_id, event_id)
    key_str = f'{bot_id}:{group_id}:{event_id}'
    with _group_lock:
        if key in _group_events:
            return
        try:
            import sqlite3 as _sq
            _dcon = _sq.connect((_data_home() + '/school/qq_cmd_dedup.sqlite3'), timeout=5)
            _dcon.execute('CREATE TABLE IF NOT EXISTS dedup(k TEXT PRIMARY KEY, at INTEGER NOT NULL)')
            _dcon.execute('DELETE FROM dedup WHERE at < ?', (now - 600,))
            _cur = _dcon.execute('INSERT OR IGNORE INTO dedup(k, at) VALUES(?, ?)', (key_str, now))
            _dcon.commit()
            _dcon.close()
            if _cur.rowcount != 1:
                _group_events[key] = now
                return
        except Exception as _exc:
            print('[qq-pair-dedup-error]', type(_exc).__name__, flush=True)
            return
        _group_events[key] = now
        while _group_events and (len(_group_events) > 2048 or next(iter(_group_events.values())) < now - 600):
            _group_events.popitem(last=False)
    threading.Thread(target=_reply_group_id, args=(bot_id, secret, group_id, event_id), daemon=True).start()


def _reply_group_id(bot_id, secret, group_id, event_id):
    import notify
    try:
        token, _ = notify._qq_token(bot_id, secret)
        if not token:
            print('[qq-pair] group ID reply token unavailable', flush=True)
            return
        code, result = notify._qq_group_post(
            '/v2/groups/' + quote(group_id, safe='') + '/messages',
            {'content': '本群 OpenID：' + group_id,
             'msg_type': 0, 'msg_id': event_id, 'msg_seq': 1}, token,
        )
        confirmed = code in (200, 201) and bool(result.get('id') or result.get('msg_id'))
        upstream_code = str(result.get('code') or '')
        upstream_code = upstream_code if re.fullmatch(r'[0-9]{1,16}', upstream_code) else '-'
        print(f'[qq-pair] bot={bot_id} group ID reply accepted={confirmed} http={code} upstream_code={upstream_code}', flush=True)
    except Exception as exc:
        print(f'[qq-pair] group ID reply error={type(exc).__name__}', flush=True)
