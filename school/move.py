"""移帖：把帖子从一个板块挪到另一个板块；移出圈子（unlink）与移出前通知。

接口依据（见 00-交接文档 §10）：
- /circle/show/v21                 读板块
- /v8/circle/feed/list             读本圈动态
- /v7/feeds/show                   帖子详情（校验归属与当前板块）
- /v8/circle/feed/board/update     移帖（已验证：status 100000，且已回读确认）
- /v8/circle/feed/unlink           移出圈子（仅发现，参数未验证，必须回读校验）
- 违规移出必须先完成狐友私信转发；不使用评论替代通知。

原则：每一次真实动作都回读校验，失败把原始 status/desc 带回去，不静默吞掉，也不自动重试。
"""
import json
import time
import errlog

TPL = '1,2,3,4,26'
STPL = '1,2,3,4,7,9,11,12,13,16'


def _ok(result, what):
    if (result or {}).get('status') != 100000:
        raise ValueError('%s失败：%s %s' % (what, (result or {}).get('status'), (result or {}).get('desc', '')))
    return (result or {}).get('data') or {}


def boards(session, circle):
    data = _ok(session.core('/circle/show/v21', {'circle_id': circle, 'with_share': 0}), '读取板块')
    return [{'boardId': str(b.get('boardId')), 'boardName': b.get('boardName'), 'anonymous': bool(b.get('anonymous'))}
            for s in data.get('sections', []) if s.get('sectionType') == 1
            for b in s.get('boardList', [])]


def list_feeds(session, circle, board_id='', count=30):
    params = {'circle_id': circle, 'tpl': TPL, 'stpl': STPL, 'count': count,
              'withTop': 0, 'score': 0, 'list_type': 2, 'extras': 1}
    if board_id:
        params['board_id'] = board_id
    data = _ok(session.core('/v8/circle/feed/list', params), '读取本圈动态')
    items = []
    for item in data.get('feedList', []):
        f = item.get('sourceFeed') or {}
        if str((f.get('circle') or {}).get('circleId') or '') != str(circle):
            continue
        stamp = 0
        for src in (f, item):
            for key, val in src.items():
                if 'time' not in str(key).lower():
                    continue
                try:
                    num = int(val)
                except (TypeError, ValueError):
                    continue
                if num > 0:
                    stamp = num
                    break
            if stamp:
                break
        if not stamp:
            try: stamp = int(f.get('score') or 0)
            except (TypeError, ValueError): stamp = 0
        fid = str(f.get('feedId') or '')
        items.append({
            'id': fid,
            'content': (f.get('content') or '')[:400],
            'author': f.get('userName') or '',
            'authorId': str(f.get('userId') or ''),
            'boardId': str(f.get('boardId') or ''),
            'time': stamp,
            'anonymous': bool(f.get('anonymous')),
            'url': 'https://hy.sns.sohu.com/?feedDetail=' + fid,
            'hasImages': bool(f.get('picFeed')),
        })
    return {'items': [x for x in items if x['id']], 'hasMore': bool(data.get('hasMore'))}


def _feed(session, circle, feed_id):
    data = _ok(session.core('/v7/feeds/show', {'feed_id': str(feed_id)}), '读取帖子')
    feed = data.get('sourceFeed') or {}
    if str((feed.get('circle') or {}).get('circleId')) != str(circle):
        raise ValueError('这条帖子不属于本圈，不做处理')
    return feed


def move(session, circle, feed_id, to_board):
    feed = _feed(session, circle, feed_id)
    from_board = str(feed.get('boardId') or '')
    if from_board == str(to_board):
        raise ValueError('帖子已经在目标板块')
    res = session.core('/v8/circle/feed/board/update',
                       {'circle_id': str(circle), 'feed_ids': str(feed_id),
                        'to_board_id': str(to_board), 'action': 1}, post=True)
    after = ''
    try:
        after = str(_feed(session, circle, feed_id).get('boardId') or '')
    except Exception:
        errlog.note('移帖后回读分区失败，撤销判断可能不准')
    return {'ok': res.get('status') == 100000, 'status': res.get('status'),
            'desc': res.get('desc') or res.get('message') or '',
            'from': from_board, 'to': str(to_board), 'after': after,
            'verified': after == str(to_board)}


def unlink(session, circle, feed_id, notify='', uid=''):
    raise ValueError('必须先完成狐友内转发，当前未移出帖子')


def handle(session, circle, body, con=None, uid=''):
    action = body.get('action', 'list')
    if action == 'boards':
        return {'items': boards(session, circle)}
    if action == 'list':
        return list_feeds(session, circle, str(body.get('board_id') or ''), int(body.get('count') or 30))
    if action == 'move':
        feed_id = str(body.get('feed_id') or '')
        to_board = str(body.get('to_board') or '')
        if not feed_id or not to_board:
            raise ValueError('缺少帖子或目标板块')
        return move(session, circle, feed_id, to_board)
    if action == 'unlink':
        feed_id = str(body.get('feed_id') or '')
        if not feed_id:
            raise ValueError('缺少帖子')
        return unlink(session, circle, feed_id, body.get('notify') or '', uid or session.uid)
    raise ValueError('未配置的操作')
