"""Safe, read-only reconciliation for submitted posts.

Rules:
  * only local state='submitted' with a feed_id is ever probed;
  * unknown is never retried, verified, charged or re-published;
  * state advances to verified only through a conditional update;
  * direct connections have no proxy fees or settlement queue.
"""
import json
import time

import errlog
import persona_lock

INTERVAL = 300
BATCH = 3
REVIEW_BACKOFF = 6 * 3600
RETRY_MAX = 3600


def _table(con, name):
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _load(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _event_once(con, circle, uid, action, result, reason, now, extra=None):
    hit = con.execute(
        "SELECT 1 FROM events WHERE circle=? AND category='posting' "
        "AND json_valid(detail) AND json_extract(detail,'$.job')=? "
        "AND json_extract(detail,'$.action')=? AND json_extract(detail,'$.result')=? "
        "AND COALESCE(json_extract(detail,'$.reason'),'')=? LIMIT 1",
        (circle, str(uid), action, result, reason or '')).fetchone()
    if hit:
        return
    detail = {
        'action': action,
        'result': result,
        'job': str(uid),
        'reason': reason or '',
        'reconcile_at': int(now),
    }
    if extra:
        detail.update(extra)
    con.execute(
        "INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
        (circle, 'posting', int(now), json.dumps(detail, ensure_ascii=False)))


def _wait(con, circle, uid, raw, data, now, status, reason):
    data = dict(data)
    attempts = int(data.get('reconcile_attempts') or 0) + 1
    data['reconcile_status'] = status
    data['reconcile_reason'] = reason
    data['reconcile_at'] = int(now)
    data['reconcile_attempts'] = attempts
    delay = (REVIEW_BACKOFF if status == 'review'
             else min(RETRY_MAX, 60 * 2 ** min(attempts - 1, 6)))
    data['reconcile_next_at'] = int(now) + delay
    action = '发帖补核待核查' if status == 'review' else '发帖补核待重试'
    result = '待核查' if status == 'review' else '待重试'
    with con:
        changed = con.execute(
            "UPDATE posting_queue SET value=? "
            "WHERE circle=? AND id=? AND state='submitted' AND value=?",
            (json.dumps(data, ensure_ascii=False), circle, uid, raw)).rowcount
        if changed:
            _event_once(con, circle, uid, action, result, reason, now,
                        {'feed_id': str(data.get('feed_id') or '')})
    return bool(changed)


def _match(circle, actor, kind, data, feed_data, session, feed_id):
    owner = str((feed_data.get('circle') or {}).get('circleId')
                or feed_data.get('circleId') or '')
    if owner != str(circle):
        return False, '圈子归属不符'
    board = str(data.get('board') or '')
    if not board or str(feed_data.get('boardId') or '') != board:
        return False, '板块归属不符'
    if kind not in ('normal', 'anonymous'):
        return False, '发帖类型无效'
    anonymous = feed_data.get('anonymous') is True
    if kind == 'anonymous' and not anonymous:
        return False, '匿名属性不符'
    if kind == 'normal' and anonymous:
        return False, '普通帖被标记为匿名'
    uid = str(feed_data.get('userId') or '')
    if kind == 'normal':
        if not actor or uid != str(actor):
            return False, '作者不符'
    else:
        admin = str(getattr(session, 'uid', '') or '')
        if not uid or uid not in {str(actor), admin}:
            return False, '匿名作者不符'
    remote_feed = str(feed_data.get('feedId') or '')
    if remote_feed and remote_feed != str(feed_id):
        return False, 'feed_id 不符'
    return True, ''


def _verify(session, con, circle, uid, raw, data, feed, feed_data, now, kind, actor):
    admin = str(getattr(session, 'uid', '') or '')
    data = dict(data)
    data.update(
        state_note='submitted→verified 已回读确认',
        verified_at=int(now),
        reconcile_status='verified',
        reconcile_reason='平台回读与圈子/作者/板块/匿名属性一致',
        reconcile_at=int(now),
        reconcile_evidence={
            'circle': str(circle),
            'board': str(data.get('board') or ''),
            'author': str(actor),
            'anonymous': bool(feed_data.get('anonymous') is True),
            'feed_id': str(feed),
        },
    )
    data.pop('reconcile_next_at', None)
    data.pop('reconcile_attempts', None)
    facts = persona_lock.extract(str(data.get('content') or '')) if kind == 'normal' else {}
    with con:
        changed = con.execute(
            "UPDATE posting_queue SET state='verified', value=? "
            "WHERE circle=? AND id=? AND state='submitted'",
            (json.dumps(data, ensure_ascii=False), circle, uid)).rowcount
        if not changed:
            return False
        _event_once(con, circle, uid, '发帖补核', 'verified',
                    '平台回读与圈子/作者/板块/匿名属性一致', now,
                    {'feed_id': str(feed), 'actor_id': str(actor), 'kind': kind,
                     'verified_at': int(now)})
        if facts:
            before = persona_lock.anchors(con, circle, actor)[0]
            persona_lock.learn(con, circle, actor, facts, now)
            after = persona_lock.anchors(con, circle, actor)[0]
            if after != before:
                _event_once(con, circle, uid, '发帖补核补齐人设锚点', '已补齐',
                            '普通帖首次确认后补齐渐进人设锚点', now,
                            {'actor_id': str(actor), 'kind': kind})
    return True


def reconcile_one(session, con, circle, uid, now=None):
    now = int(time.time() if now is None else now)
    row = con.execute(
        "SELECT actor,kind,state,value FROM posting_queue WHERE circle=? AND id=?",
        (circle, uid)).fetchone()
    if not row:
        return {'state': 'missing', 'reason': '记录不存在'}
    actor, kind, state, raw = row
    if state == 'unknown':
        return {'state': 'unknown', 'skipped': 'unknown 不自动重发、不转 verified、不扣费'}
    if state != 'submitted':
        return {'state': state, 'skipped': 'not_submitted'}
    data = _load(raw)
    if int(data.get('reconcile_next_at') or 0) > now:
        return {'state': 'submitted', 'skipped': 'backoff'}
    feed = str(data.get('feed_id') or '').strip()
    if not feed.isdigit():
        reason = '缺少有效 feed_id，仅列待人工核查，不自动重发/扣费'
        _wait(con, circle, uid, raw, data, now, 'review', reason)
        return {'state': 'submitted', 'review': 'missing_feed', 'reason': reason}
    try:
        read = session.core('/v7/feeds/show', {'feed_id': feed})
    except Exception as exc:
        reason = '回读网络异常：%s，保持 submitted 并退避' % type(exc).__name__
        _wait(con, circle, uid, raw, data, now, 'retry', reason)
        return {'state': 'submitted', 'retry': 'network', 'reason': reason}
    status = read.get('status') if isinstance(read, dict) else None
    if status == 301003:
        reason = '平台回读帖子不存在/已删除，待人工核查，不自动重发'
        _wait(con, circle, uid, raw, data, now, 'review', reason)
        return {'state': 'submitted', 'review': 'gone', 'reason': reason}
    if status != 100000:
        reason = '平台回读状态 %s，保持 submitted 并退避' % status
        _wait(con, circle, uid, raw, data, now, 'retry', reason)
        return {'state': 'submitted', 'retry': 'status', 'reason': reason}
    return confirm_read(session, con, circle, uid, raw, data, feed, read, now,
                         actor=actor, kind=kind)


def confirm_read(session, con, circle, uid, raw, data, feed, read, now,
                 actor=None, kind=None):
    feed_data = (read.get('data') or {}).get('sourceFeed') if isinstance(read, dict) else None
    if not isinstance(feed_data, dict) or not feed_data:
        reason = '平台未返回可核验帖子，保持 submitted 并退避'
        _wait(con, circle, uid, raw, data, now, 'retry', reason)
        return {'state': 'submitted', 'retry': 'no_feed', 'reason': reason}
    ok, reason = _match(circle, actor, kind, data, feed_data, session, feed)
    if not ok:
        reason = '回读属性不匹配：' + reason + '，保持 submitted 待人工核查'
        _wait(con, circle, uid, raw, data, now, 'review', reason)
        return {'state': 'submitted', 'review': 'mismatch', 'reason': reason}
    try:
        verified = _verify(session, con, circle, uid, raw, data, feed,
                           feed_data, now, kind, actor)
    except Exception as exc:
        reason = '补核写库失败：%s，保持 submitted 并退避' % type(exc).__name__
        _wait(con, circle, uid, raw, data, now, 'retry', reason)
        return {'state': 'submitted', 'retry': 'write', 'reason': reason}
    if not verified:
        return {'state': 'submitted', 'skipped': 'race'}
    return {'state': 'verified', 'feed_id': feed, 'verified_at': now}


def enabled(con, circle):
    if not _table(con, 'settings'):
        return False
    row = con.execute(
        "SELECT value FROM settings WHERE circle=? AND scope='post_reconcile'",
        (circle,)).fetchone()
    if not row:
        return False
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and value.get('enabled') is True


def tick(session, con, circle, now=None, force=False):
    now = int(time.time() if now is None else now)
    if not _table(con, 'posting_queue') or not _table(con, 'settings'):
        return {'checked': 0, 'skipped': 'schema'}
    if not force and not enabled(con, circle):
        return {'checked': 0, 'skipped': 'disabled'}
    row = con.execute(
        "SELECT value FROM settings WHERE circle=? AND scope='post_reconcile'",
        (circle,)).fetchone()
    cfg = _load(row[0]) if row else {}
    last = int(cfg.get('last') or 0)
    if not force and last and now - last < INTERVAL:
        return {'checked': 0, 'skipped': 'interval'}
    with con:
        cfg['last'] = now
        con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                    (circle, 'post_reconcile', json.dumps(cfg, ensure_ascii=False)))
    rows = con.execute(
        "SELECT id FROM posting_queue WHERE circle=? AND state='submitted' "
        "AND json_valid(value) "
        "AND COALESCE(json_extract(value,'$.feed_id'),'')!='' "
        "AND COALESCE(json_extract(value,'$.reconcile_next_at'),0)<=? "
        "ORDER BY COALESCE(json_extract(value,'$.submitted_at'),created) LIMIT ?",
        (circle, now, BATCH)).fetchall()
    results = []
    for (uid,) in rows:
        try:
            results.append(reconcile_one(session, con, circle, uid, now))
        except Exception as exc:
            errlog.note('发帖补核单条失败', str(uid))
            results.append({'state': 'error', 'reason': type(exc).__name__})
    return {'checked': len(rows), 'results': results}


def summary(con, circle, limit=100):
    if not _table(con, 'posting_queue'):
        return {'counts': {'submitted': 0, 'unknown': 0}, 'items': []}
    rows = con.execute(
        "SELECT id,state,actor,kind,value FROM posting_queue "
        "WHERE circle=? AND state IN ('submitted','unknown') "
        "ORDER BY COALESCE(json_extract(value,'$.submitted_at'),created) DESC LIMIT ?",
        (circle, int(limit))).fetchall()
    items = []
    counts = {'submitted': 0, 'unknown': 0}
    for state, count in con.execute(
            "SELECT state,COUNT(*) FROM posting_queue WHERE circle=? "
            "AND state IN ('submitted','unknown') GROUP BY state", (circle,)).fetchall():
        counts[str(state)] = int(count)
    for uid, state, actor, kind, raw in rows:
        data = _load(raw)
        feed = str(data.get('feed_id') or '')
        if state == 'unknown':
            reason = '发帖结果不明，永不自动重发、不自动转 verified、不自动扣费'
        elif not feed.isdigit():
            reason = '缺少有效 feed_id，仅待人工核查'
        else:
            reason = str(data.get('reconcile_reason') or '等待只读补核')
        items.append({
            'id': str(uid), 'state': state, 'actor': str(actor or ''),
            'kind': str(kind or ''), 'feed_id': feed,
            'submitted_at': int(data.get('submitted_at') or 0),
            'verified_at': int(data.get('verified_at') or 0),
            'reconcile_status': str(data.get('reconcile_status') or ''),
            'reconcile_reason': reason,
            'reconcile_next_at': int(data.get('reconcile_next_at') or 0),
            'charge_status': str(data.get('charge_status') or ''),
            'charge_error': str(data.get('charge_error') or data.get('charge_reason') or ''),
        })
    return {'counts': counts, 'items': items}