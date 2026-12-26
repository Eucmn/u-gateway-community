"""Per-school QQ channel CLI: isolated HOME, read-only commands, 5s/153."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()


import base64
import filelock_compat as fcntl
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

BIN = os.environ.get('HUYOU_CHANNEL_CLI', 'tencent-channel-cli')
BASE = Path((_data_home() + '/school/cli'))
MIN_INTERVAL = 5.0
BACKOFF = 70.0
LOCK_WAIT = 6.0
READ_COMMANDS = {
    'manage get-my-join-guild-info',
    'manage search-guild-content',
    'manage get-user-info',
    'manage get-guild-channel-list',
    'feed get-guild-feeds',
    'feed get-channel-timeline-feeds',
}
_SAFE_ID = re.compile(r'[0-9a-f]{16,40}')


def school_dir(school):
    school = str(school or '')
    if not _SAFE_ID.fullmatch(school):
        raise ValueError('学校编号无效')
    path = BASE / school
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _json(path):
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False)
    os.replace(tmp, path)


def _auth_files(home):
    return [home / '.env', home / '.qqcli' / '.env']


def paused(school):
    home = school_dir(school)
    for path in (home / 'huyou-auth.json', home / '.qqcli' / 'huyou-auth.json'):
        if _json(path).get('expired'):
            return True
    return False


def set_paused(school, expired):
    home = school_dir(school)
    target = home / '.qqcli' / 'huyou-auth.json'
    target.parent.mkdir(mode=0o700, exist_ok=True)
    _write(target, {'expired': bool(expired), 'at': int(time.time())})


def _token_present(path):
    try:
        for line in path.read_text(encoding='utf-8').splitlines():
            if line.startswith('QQ_AI_CONNECT_TOKEN=') and line.partition('=')[2].strip():
                return True
    except OSError:
        pass
    return False


def auth_state(school):
    if paused(school):
        return 'expired'
    home = school_dir(school)
    return 'authorized' if any(_token_present(path) for path in _auth_files(home)) else 'auth_required'


def _command(args):
    if args and args[0] == 'login':
        return 'login'
    return ' '.join(str(x) for x in args[:2])


def allowed(args):
    return _command(args) == 'login' or _command(args) in READ_COMMANDS


def _classify(result, rc):
    if not isinstance(result, dict):
        return 'invalid_response', rc or 1
    code = result.get('code') or result.get('retCode') or result.get('errcode')
    try:
        code = int(code or 0)
    except (TypeError, ValueError):
        code = 0
    text = ' '.join(str(result.get(k) or '') for k in ('error', 'message', 'msg')).casefold()
    if code in (153, 429) or '频率上限' in text or '限频' in text or 'rate' in text:
        return 'rate_limited', 153
    if code in (401,) or '重新扫码' in text or '未登录' in text or '登录态' in text or 'auth' in text:
        return 'auth_expired', 1
    if code in (403, 27004) or '权限' in text or 'permission' in text:
        return 'permission_denied', 1
    if result.get('success') is False or result.get('error') or code not in (0,):
        return 'cli_error', rc or 1
    return '', 0


def _rate(school):
    home = school_dir(school)
    return home / 'rate.json', home / 'rate.lock'


def _state(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return float(value.get('last') or 0), float(value.get('until') or 0)
    except (OSError, ValueError, TypeError):
        return 0.0, 0.0


def _save(path, last, until):
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump({'last': last, 'until': until}, handle)
    os.replace(tmp, path)


def run(school, args, timeout=60):
    if not allowed(args):
        return 1, {'success': False, 'error_type': 'read_only',
                   'error': '狐友频道素材源只允许只读命令'}
    home = school_dir(school)
    if _command(args) != 'login' and Path((_data_home() + '/school/channel-sources'), str(school) + '.disabled').exists():
        return 1, {'success': False, 'error_type': 'disabled',
                   'error': '该圈子频道素材源已被总后台停用'}
    if _command(args) != 'login' and paused(school):
        return 1, {'success': False, 'error_type': 'auth_expired',
                   'error': 'QQ 频道授权已失效，请重新扫码'}
    rate_path, lock_path = _rate(school)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+b') as lock:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return 1, {'success': False, 'error_type': 'queue_busy',
                               'error': '频道 CLI 正在处理其他请求'}
                time.sleep(0.05)
        now = time.time()
        last, until = _state(rate_path)
        if until > now:
            return 153, {'success': False, 'error_type': 'rate_limited',
                         'error': 'QQ 频道接口正在冷却', 'retry_after': int(until - now)}
        delay = last + MIN_INTERVAL - now
        if delay > 0:
            if delay > deadline - time.monotonic():
                return 1, {'success': False, 'error_type': 'queue_busy',
                           'error': '频道 CLI 请求间隔未到'}
            time.sleep(delay)
        started = time.time()
        _save(rate_path, started, 0)
        env = dict(os.environ)
        env['HOME'] = str(home)
        try:
            proc = subprocess.run([BIN, *args, '--json'], cwd=str(home), env=env,
                                  capture_output=True, text=True, encoding='utf-8',
                                  errors='replace', timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 124, {'success': False, 'error_type': 'timeout',
                         'error': '频道 CLI 请求超时，结果待核查'}
        try:
            result = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
        except ValueError:
            result = {}
        if not result and proc.stderr.strip():
            try:
                result = json.loads(proc.stderr.strip())
            except ValueError:
                result = {'success': False, 'error': '频道 CLI 未返回有效 JSON'}
        kind, rc = _classify(result, proc.returncode)
        if kind == 'rate_limited':
            _save(rate_path, started, time.time() + BACKOFF)
            result = {'success': False, 'error_type': 'rate_limited',
                      'error': 'QQ 频道接口限频', 'code': 153}
            return 153, result
        if kind == 'auth_expired':
            set_paused(school, True)
            return 1, {'success': False, 'error_type': 'auth_expired',
                       'error': 'QQ 频道授权已失效，请重新扫码'}
        if kind:
            return rc, {'success': False, 'error_type': kind,
                        'error': result.get('error') or result.get('message') or '频道 CLI 执行失败',
                        'code': result.get('code')}
        return 0, result


def data_of(result):
    return result.get('data') if isinstance(result, dict) and 'data' in result else result


def _items(data):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ('channels', 'channel_list', 'channelList', 'items', 'list', 'guilds',
                'created_guilds', 'managed_guilds', 'joined_guilds'):
        value = data.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
    return []


def _guild(item, role=''):
    return {
        'guild_id': str(item.get('guild_id') or item.get('guildId') or item.get('id') or ''),
        'name': str(item.get('guild_name') or item.get('guildName') or item.get('name') or ''),
        'role': role or str(item.get('role') or item.get('member_role') or ''),
        'member_count': item.get('member_count') or item.get('memberCount') or 0,
    }


def choices(school):
    rc, result = run(school, ['manage', 'get-my-join-guild-info'])
    if rc != 0:
        return rc, result
    data = data_of(result)
    rows = []
    seen = set()
    for key, role in (('created_guilds', '创建'), ('managed_guilds', '管理'), ('joined_guilds', '加入')):
        for item in (data.get(key) if isinstance(data, dict) else None) or []:
            if not isinstance(item, dict):
                continue
            row = _guild(item, role)
            if row['guild_id'] and row['guild_id'] not in seen:
                seen.add(row['guild_id'])
                rows.append(row)
    return 0, {'items': rows}


def search(school, keyword):
    keyword = str(keyword or '').strip()[:60]
    if not keyword:
        raise ValueError('请输入频道关键词')
    rc, result = run(school, ['manage', 'search-guild-content', '--keyword', keyword,
                              '--scope', 'channel'])
    if rc != 0:
        return rc, result
    data = data_of(result)
    rows = []
    for item in (data.get('channels') if isinstance(data, dict) else None) or []:
        if isinstance(item, dict):
            row = _guild(item, '公开')
            if row['guild_id']:
                rows.append(row)
    return 0, {'items': rows}


def boards(school, guild_id):
    guild_id = str(guild_id or '')
    if not guild_id.isdigit():
        raise ValueError('频道 ID 无效')
    rc, result = run(school, ['manage', 'get-guild-channel-list', '--guild-id', guild_id])
    if rc != 0:
        return rc, result
    data = data_of(result)
    rows = []
    for item in _items(data):
        cid = str(item.get('channel_id') or item.get('channelId') or item.get('id') or '')
        if cid:
            rows.append({'id': cid,
                         'name': str(item.get('channel_name') or item.get('channelName') or item.get('name') or ''),
                         'type': item.get('channel_type') or item.get('channelType') or item.get('type') or ''})
    return 0, {'items': rows}


def flow(school):
    home = school_dir(school)
    value = _json(home / 'auth-flow.json')
    if value.get('state') == 'waiting' and int(value.get('expires') or 0) <= int(time.time()):
        value = {**value, 'state': 'expired', 'message': '二维码已失效，请重新生成'}
    return value


def start_login(school):
    home = school_dir(school)
    current = flow(school)
    if current.get('state') == 'waiting' and int(current.get('expires') or 0) > int(time.time()):
        return current
    if current.get('state') == 'authorized' and auth_state(school) == 'authorized':
        return current
    lock = (home / 'auth-flow.lock').open('a+b')
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return current or {'state': 'preparing'}
    _write(home / 'auth-flow.json', {'state': 'preparing', 'started': int(time.time())})
    thread = threading.Thread(target=_login_worker, args=(school, lock), daemon=True)
    thread.start()
    return {'state': 'preparing'}


def _login_worker(school, lock):
    home = school_dir(school)
    try:
        qr_path = home / 'login-qr.png'
        rc, result = run(school, ['login', '--yes', '--qrcode-path', str(qr_path)], timeout=20)
        if rc != 0:
            _write(home / 'auth-flow.json', {'state': 'failed',
                                             'message': result.get('error') or '生成二维码失败'})
            return
        data = data_of(result) or {}
        link = str(data.get('verification_uri') or '')
        expires = int(time.time()) + max(30, min(600, int(data.get('expires_in_s') or 180)))
        qr = ''
        if qr_path.is_file() and qr_path.stat().st_size <= 300000:
            raw = qr_path.read_bytes()
            if raw.startswith(b'\x89PNG\r\n\x1a\n'):
                qr = 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii')
            qr_path.unlink(missing_ok=True)
        _write(home / 'auth-flow.json', {'state': 'waiting', 'link': link, 'qr': qr,
                                         'expires': expires,
                                         'message': '请使用 QQ 扫码授权'})
        rc2, result2 = run(school, ['login', 'poll-token'], timeout=605)
        data2 = data_of(result2) or {}
        if rc2 == 0 and str(data2.get('status') or '') == 'authorized':
            set_paused(school, False)
            _write(home / 'auth-flow.json', {'state': 'authorized',
                                             'message': '扫码成功，请选择频道'})
        else:
            _write(home / 'auth-flow.json', {'state': 'failed',
                                             'message': result2.get('error') or '扫码授权未完成，请重试'})
    except Exception as error:
        _write(home / 'auth-flow.json', {'state': 'failed',
                                         'message': type(error).__name__ + ': ' + str(error)[:120]})
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()