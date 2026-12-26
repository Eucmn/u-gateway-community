"""Read paginated post snapshots without invoking platform write endpoints."""


def posts_since(session, circle, since_ms):
    cursor = 0
    visited = {cursor}
    while True:
        response = session.core('/v8/circle/feed/list', {
            'circle_id': circle, 'tpl': '1,2,3,4,26',
            'stpl': '1,2,3,4,7,9,11,12,13,16', 'count': 20,
            'withTop': 0, 'score': cursor, 'list_type': 2, 'extras': 1,
        })
        if response.get('status') != 100000:
            raise ValueError('读取本校动态失败')
        data = response.get('data') or {}
        reached_cutoff = False
        saw_recent = False
        for item in data.get('feedList', []):
            feed = item.get('sourceFeed') or {}
            reported_circle = (feed.get('circle') or {}).get('circleId')
            if reported_circle and str(reported_circle) != str(circle):
                continue
            try:
                stamp = int(feed.get('score') or 0)
            except (TypeError, ValueError):
                continue
            if stamp <= 0:
                continue
            if stamp < 10**12:
                stamp *= 1000
            if stamp < since_ms:
                reached_cutoff = True
                continue
            saw_recent = True
            yield {
                'circle': circle, 'id': feed.get('feedId'),
                'created_ms': stamp, 'content': feed.get('content'),
                'author_id': feed.get('userId'),
            }
        page = data.get('pageInfo') or {}
        if (reached_cutoff and not saw_recent) or not page.get('hasMore'):
            return
        cursor = int(page.get('score') or 0)
        if cursor in visited:
            raise ValueError('狐友动态分页游标未推进')
        visited.add(cursor)
