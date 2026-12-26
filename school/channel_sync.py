"""Incremental read-only fetch for bound Huyou channel sources."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()


import datetime as dt
import filelock_compat as fcntl
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import channel_cli
import channel_images
import channel_import
import channel_source
import registry
import lifecycle

TZ = dt.timezone(dt.timedelta(hours=8))
MAX_PAGES = 3
MANUAL_COOLDOWN = 60
ROOT = Path((_data_home() + '/school/channel-sources'))


def _now_iso():
    return dt.datetime.now(TZ).isoformat(timespec='seconds')


def _feeds(data):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ('feeds', 'feed_list', 'feedList', 'items', 'list'):
        value = data.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
    return []


def _text(item):
    for key in ('content_snippet', 'content', 'summary', 'text', 'title'):
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get('text') or value.get('content') or ''
        if value:
            return str(value).strip()
    return ''


def _author(item):
    for key in ('author_name', 'authorName', 'author', 'author_info', 'authorInfo', 'nickname'):
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get('name') or value.get('nickname') or value.get('userName')
        if value:
            return str(value)
    return ''


def _author_id(item):
    for key in ('author_id', 'authorId', 'uid', 'userId'):
        value = item.get(key)
        if value not in (None, ''):
            return str(value)
    for key in ('author','author_info','authorInfo'):
        nested = item.get(key)
        if isinstance(nested, dict):
            for field in ('id','uid','user_id','userId','tiny_id','tinyId'):
                if nested.get(field) not in (None,''):
                    return str(nested[field])
    return ''


def _time(item):
    value = None
    for key in ('create_time_raw', 'create_time', 'createTime', 'publish_time',
                'publishTime', 'create_time_ms'):
        if item.get(key) not in (None, ''):
            value = item[key]
            break
    if value is None:
        return 0, ''
    try:
        stamp = int(value)
        if stamp > 10 ** 12:
            stamp //= 1000
        return stamp, dt.datetime.fromtimestamp(stamp, TZ).isoformat(timespec='seconds')
    except (TypeError, ValueError, OverflowError, OSError):
        try:
            parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(TZ)
            return int(parsed.timestamp()), parsed.isoformat(timespec='seconds')
        except ValueError:
            return 0, ''


def _next_token(data):
    if not isinstance(data, dict):
        return ''
    for key in ('feed_attach_info', 'attach_info', 'next_page_token', 'nextPageToken', 'next'):
        if data.get(key):
            return str(data[key])
    return ''


def _has_more(data):
    if not isinstance(data, dict):
        return False
    if 'has_more' in data:
        return bool(data['has_more'])
    return bool(_next_token(data))


def _board_map(school, binding):
    detail = binding.get('boards_detail') or []
    if detail:
        return {str(x.get('name') or ''): str(x.get('id') or '') for x in detail if isinstance(x, dict)}
    rc, result = channel_cli.boards(school, binding.get('guild_id'))
    if rc != 0:
        raise RuntimeError(result.get('error') or '读取板块失败')
    detail = [{'id': str(x.get('id') or ''), 'name': str(x.get('name') or '')}
              for x in result.get('items', []) if str(x.get('id') or '') in set(binding.get('boards') or [])]
    binding['boards_detail'] = detail
    channel_source._write(school, binding)
    return {x['name']: x['id'] for x in detail}


def fetch_pages(school, binding):
    guild = str(binding.get('guild_id') or '')
    selected = {str(x) for x in (binding.get('boards') or [])}
    bmap = _board_map(school, binding)
    last_feed = str(binding.get('last_feed_id') or '')
    cutoff = int(binding.get('last_feed_ts') or 0)
    boundary = set(binding.get('last_feed_ids') or [])
    if last_feed:
        boundary.add(last_feed)
    token = ''
    tokens = set()
    rows = []
    pages = 0
    fetched = 0
    for _ in range(MAX_PAGES):
        args = ['feed', 'get-guild-feeds', '--guild-id', guild, '--count', '20']
        if token:
            args += ['--feed-attach-info', token]
        rc, result = channel_cli.run(school, args, timeout=60)
        if rc != 0:
            return [],'',pages,result.get('error_type') or 'fetch_failed',result.get('error') or '',{}
        data = channel_cli.data_of(result)
        page = _feeds(data)
        fetched += len(page)
        pages += 1
        found = False
        for row in page:
            fid = str(row.get('feed_id') or row.get('feedId') or row.get('id') or '')
            if not fid:
                continue
            stamp,text = _time(row)
            found = found or fid in boundary
            if fid == last_feed and not cutoff:
                cutoff = stamp
            rows.append((fid,stamp,text,row))
        # Finish this page even when a pinned or reordered row is the old cursor.
        if found or not _has_more(data):
            break
        token = _next_token(data)
        if not token or token in tokens:
            break
        tokens.add(token)
    newest = last_feed
    latest = cutoff
    latest_ids = set(boundary)
    items = []
    seen = set()
    outside = 0
    passed_legacy = False
    for fid,stamp,text,row in rows:
        if fid in seen:
            continue
        seen.add(fid)
        if stamp > latest:
            newest,latest,latest_ids = fid,stamp,{fid}
        elif stamp and stamp == latest:
            latest_ids.add(fid)
        elif not newest:
            newest = fid
        if fid in boundary:
            passed_legacy = True
            continue
        if (cutoff and stamp and stamp < cutoff) or (passed_legacy and not stamp):
            continue
        name = str(row.get('channel_name') or row.get('channelName') or '')
        cid = str(row.get('channel_id') or row.get('channelId') or bmap.get(name) or '')
        if selected and cid not in selected:
            outside += 1
            continue
        items.append({
            'feed_id': fid, 'guild_id': guild, 'board_id': cid, 'board_name': name,
            'content': _text(row), 'author': _author(row), 'author_id': _author_id(row),
            'author_roles': channel_import.author_identity(row), 'title': str(row.get('title') or ''),
            'images': channel_images.extract_images(row), 'publish_ts': stamp,
            'publish_time': text, 'last_seen_at': '',
        })
    return items,newest,pages,'','',{'fetched':fetched, 'outside_boards':outside,
                                     'feed_ts':latest, 'feed_ids':sorted(latest_ids)}


def _mapping(school, binding):
    circle = str(binding.get('circle') or '')
    with registry.connect() as reg:
        row = reg.execute(
            'SELECT s.name FROM schools s JOIN tenants t ON t.school=s.id WHERE s.id=? AND t.circle=?',
            (school, circle)).fetchone()
        code = reg.execute('SELECT code FROM school_material_codes WHERE circle=?', (circle,)).fetchone()
    if not row or not code:
        raise ValueError('目标圈子登记不完整')
    return {
        'id': 'huyou-channel-' + school,
        'source_guild_id': str(binding.get('guild_id') or ''),
        'cli_guild_id': str(binding.get('guild_id') or ''),
        'target_school_id': school, 'target_circle_id': circle,
        'target_school_name': row[0], 'material_prefix': code[0],
        'allowed_boards': binding.get('boards_detail') or [
            {'id': str(x), 'name': ''} for x in (binding.get('boards') or [])],
        'authorized': True,
    }


def sync_metrics(items, stats, result):
    added = int(result.get('added') or 0)
    approved = int(result.get('auto_approved') or 0)
    return {'fetched': stats['fetched'], 'processed': len(items), 'approved': approved,
            'needs_review': added-approved, 'filtered': int(result.get('skipped') or 0),
            'duplicate': int(result.get('existing') or 0), 'outside_boards': stats['outside_boards']}


def sync_one(school, manual=False):
    school = str(school)
    if not lifecycle.auto_allowed(school):
        return {'skipped': 'lifecycle'}
    binding = channel_source._load(school)
    if not binding.get('guild_id'):
        return {'skipped': 'unbound'}
    if (ROOT / (school + '.disabled')).exists():
        return {'skipped': 'disabled'}
    auth = channel_cli.auth_state(school)
    if auth != 'authorized':
        binding.update(auth_state=auth, last_error='QQ 频道授权已失效，请重新扫码')
        channel_source._write(school, binding)
        return {'skipped': 'auth_expired', 'auth_state': auth}
    lock_path = channel_cli.school_dir(school) / 'sync.lock'
    lock = lock_path.open('a+b')
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return {'skipped': 'busy'}
    try:
        binding = channel_source._load(school)
        if not binding.get('guild_id'):
            return {'skipped':'unbound'}
        now = int(time.time())
        if manual and int(binding.get('last_sync') or 0) > now - MANUAL_COOLDOWN:
            return {'error': '抓取冷却中，请稍后再试'}
        items, newest, pages, kind, error, stats = fetch_pages(school, binding)
        if kind:
            binding.update(last_error=error or kind, auth_state='expired' if kind == 'auth_expired' else binding.get('auth_state') or 'authorized')
            channel_source._write(school, binding)
            return {'error': error or kind, 'kind': kind}
        mapping = _mapping(school, binding)
        export = {
            'source': {'guild_id': mapping['source_guild_id'], 'alias': binding.get('name') or ''},
            'cursor': {'last_seen_at': _now_iso(), 'feed_id': newest},
            'items': items,
        }
        db = channel_import.tenant_db(mapping)
        result = channel_import.commit(mapping, export, db)
        metrics = sync_metrics(items, stats, result)
        binding.update(last_sync=now, last_added=int(result.get('added') or 0),
                       last_stats=metrics, last_feed_ts=stats['feed_ts'], last_feed_ids=stats['feed_ids'],
                       last_pages=pages, last_error='',
                       last_feed_id=newest or binding.get('last_feed_id') or '',
                       auth_state='authorized')
        channel_source._write(school, binding)
        return {'added': result.get('added', 0), 'skipped': result.get('skipped', 0), **metrics,
                'pages': pages, 'last_sync': now, 'last_feed_id': binding.get('last_feed_id')}
    except Exception as error:
        binding.update(last_error=type(error).__name__ + ': ' + str(error)[:180])
        channel_source._write(school, binding)
        return {'error': binding['last_error']}
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


def bindings():
    out = []
    try:
        names = os.listdir(ROOT)
    except OSError:
        return out
    for name in names:
        if not name.endswith('.json'):
            continue
        school = name[:-5]
        if (ROOT / (school + '.disabled')).exists():
            continue
        value = channel_source._load(school)
        if value.get('guild_id'):
            out.append((int(value.get('bound_at') or 0), school))
    return [school for _, school in sorted(out)]


def sync_all():
    results = []
    for school in bindings():
        results.append((school, sync_one(school)))
    return results


if __name__ == '__main__':
    if '--once' in sys.argv:
        print(json.dumps(sync_all(), ensure_ascii=False))
    elif '--school' in sys.argv:
        idx = sys.argv.index('--school')
        print(json.dumps(sync_one(sys.argv[idx + 1], manual=True), ensure_ascii=False))
    else:
        print('usage: channel_sync.py --once | --school <id>')