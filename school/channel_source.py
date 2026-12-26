"""Per-circle single read-only channel binding (step 1: no scheduled pulls)."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()


import json
import os
import re
import time
from pathlib import Path

import channel_cli

DIR = Path((_data_home() + '/school/channel-sources'))
_SAFE = re.compile(r'[0-9a-f]{16,40}')


def _valid_school(school):
    school = str(school or '')
    if not _SAFE.fullmatch(school):
        raise ValueError('学校编号无效')
    return school


def _path(school):
    school = _valid_school(school)
    DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DIR, 0o2770)
    try:
        import grp
        gid = grp.getgrnam('huyou-registry').gr_gid
        os.chown(DIR, -1, gid)
    except (ImportError, KeyError, PermissionError, OSError):
        pass
    return DIR / (school + '.json')


def _flag(school):
    return DIR / (_valid_school(school) + '.disabled')


def _load(school):
    try:
        value = json.loads(_path(school).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(school, value):
    path = _path(school)
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
    try:
        import grp
        gid = grp.getgrnam('huyou-registry').gr_gid
        os.chown(tmp, -1, gid)
    except (ImportError, KeyError, PermissionError, OSError):
        pass
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


def status(school, circle):
    value = _load(school)
    disabled = _flag(school).exists()
    auth = channel_cli.auth_state(school)
    if not value.get('guild_id'):
        return {'bound': False, 'disabled': disabled, 'auth_state': auth,
                'guild_id': '', 'name': '', 'boards': [], 'boards_detail': [],
                'last_sync': 0, 'last_added': 0, 'last_pages': 0,
                'last_error': '', 'last_feed_id': ''}
    return {
        'bound': True,
        'disabled': disabled,
        'auth_state': auth if not disabled else 'disabled',
        'guild_id': str(value.get('guild_id') or ''),
        'name': str(value.get('name') or ''),
        'boards': value.get('boards') or [],
        'boards_detail': value.get('boards_detail') or [],
        'bound_at': int(value.get('bound_at') or 0),
        'last_sync': int(value.get('last_sync') or 0),
        'last_added': int(value.get('last_added') or 0),
        'last_stats': value.get('last_stats') or None,
        'last_pages': int(value.get('last_pages') or 0),
        'last_error': str(value.get('last_error') or ''),
        'last_feed_id': str(value.get('last_feed_id') or ''),
        'circle': str(value.get('circle') or ''),
    }


def bind(school, circle, guild_id, name, boards, rebind=False):
    guild_id = str(guild_id or '')
    if not guild_id.isdigit():
        raise ValueError('频道 ID 无效')
    if _flag(school).exists():
        raise ValueError('该圈子频道素材源已被总后台停用')
    if channel_cli.auth_state(school) != 'authorized':
        raise ValueError('QQ 扫码授权已失效，请重新扫码')
    current = _load(school)
    if current.get('guild_id') and str(current.get('guild_id')) != guild_id and not rebind:
        raise ValueError('本圈已绑定一个频道，请使用换绑')
    selected = [str(x) for x in (boards or []) if str(x).isdigit()]
    if not selected:
        raise ValueError('请至少选择一个公开板块')
    rc, result = channel_cli.boards(school, guild_id)
    if rc != 0:
        raise ValueError(result.get('error') or '读取频道板块失败')
    available_items = result.get('items', [])
    available = {str(item['id']) for item in available_items}
    if not set(selected).issubset(available):
        raise ValueError('板块不属于该频道，请刷新后重试')
    detail = [{'id': str(item['id']),
               'name': str(item.get('name') or item.get('id'))}
              for item in available_items if str(item['id']) in selected]
    value = {
        'school': _valid_school(school), 'circle': str(circle),
        'guild_id': guild_id, 'name': str(name or guild_id)[:100],
        'boards': selected, 'boards_detail': detail, 'bound_at': int(time.time()),
        'last_sync': 0, 'last_added': 0, 'last_pages': 0,
        'last_error': '', 'last_feed_id': '', 'auth_state': 'authorized',
    }
    _write(school, value)
    return status(school, circle)


def unbind(school, circle):
    try:
        _path(school).unlink()
    except FileNotFoundError:
        pass
    return status(school, circle)


def handle(school, circle, body):
    action = str(body.get('action') or 'status')
    if action == 'status':
        return status(school, circle)
    if action == 'start':
        return channel_cli.start_login(school)
    if action == 'poll':
        return channel_cli.flow(school)
    if action == 'choices':
        rc, result = channel_cli.choices(school)
        if rc != 0:
            raise ValueError(result.get('error') or '读取频道列表失败')
        return result
    if action == 'search':
        rc, result = channel_cli.search(school, body.get('keyword'))
        if rc != 0:
            raise ValueError(result.get('error') or '搜索频道失败')
        return result
    if action == 'boards':
        rc, result = channel_cli.boards(school, body.get('guild_id'))
        if rc != 0:
            raise ValueError(result.get('error') or '读取板块失败')
        return result
    if action == 'bind':
        return bind(school, circle, body.get('guild_id'), body.get('name'),
                    body.get('boards'), bool(body.get('rebind')))
    if action == 'unbind':
        return unbind(school, circle)
    if action in ('sync', 'sync_now'):
        from channel_sync import sync_one
        result = sync_one(_valid_school(school), manual=True)
        if result.get('error'):
            raise ValueError(str(result.get('error')))
        if result.get('skipped') == 'busy':
            raise ValueError('该圈正在抓取，请稍后刷新状态')
        if result.get('skipped') == 'auth_expired':
            raise ValueError('QQ 频道授权已失效，请重新扫码')
        return status(school, circle)
    raise ValueError('未知操作')