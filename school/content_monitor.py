"""Isolated draft of the school content monitor. No platform mutations."""

import json
import time

SCOPE = 'content_monitor'
PRIVATE_PREFIX = 'private:'
DESTINATION_REQUIRED = '请先配置机器人和通知方式'


def destination_route(destination):
    if not destination:
        return None
    if destination.startswith(PRIVATE_PREFIX):
        return {'type': 'private', 'id': destination[len(PRIVATE_PREFIX):]}
    return {'type': 'group', 'id': destination}


def validate_destination(con, circle, state, destination, enabled):
    import notification_registry
    import private_binding

    if destination is not None and not isinstance(destination, str):
        raise ValueError('通知接收方格式错误')
    route = destination_route(destination)
    if route is None:
        if enabled:
            raise ValueError(DESTINATION_REQUIRED)
        return
    target = route['id']
    if route['type'] == 'private':
        valid = target in state['bots'] and private_binding.target(con, circle, target)
    else:
        group = state['groups'].get(target)
        valid = group and group['bot_id'] in state['bots']
        if valid:
            notification_registry.group_channel(state, target)
    if not valid:
        raise ValueError(DESTINATION_REQUIRED)


def load(con, circle):
    row = con.execute(
        'SELECT value FROM settings WHERE circle=? AND scope=?', (circle, SCOPE)
    ).fetchone()
    return json.loads(row[0]) if row else {'enabled': False, 'since_ms': 0, 'rules': []}


def save(con, circle, enabled, rules, destination=None, *, now_ms=None):
    previous = load(con, circle)
    if not isinstance(enabled, bool) or not isinstance(rules, list):
        raise ValueError('监测配置格式错误')
    cleaned = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get('kind') not in ('keyword', 'content'):
            raise ValueError('监测规则类型错误')
        value = str(rule.get('value') or '').strip()
        context = str(rule.get('context') or '').strip()
        if not value or len(value) > 500 or len(context) > 1000:
            raise ValueError('监测词或内容描述为空或过长')
        cleaned.append(dict(kind=rule['kind'], value=value, context=context))
    if enabled and not cleaned:
        raise ValueError('开启前请添加监测规则')
    since_ms = previous['since_ms']
    if enabled and not previous['enabled']:
        since_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    config = dict(enabled=enabled, since_ms=since_ms, rules=cleaned, destination=destination)
    con.execute(
        'INSERT OR REPLACE INTO settings VALUES (?,?,?)',
        (circle, SCOPE, json.dumps(config, ensure_ascii=False)),
    )
    return config


def scan(con, circle, posts, classify, deliver=None, *, filler_ids):
    """Consume verified creation timestamps and read-only post snapshots.

    The caller validates the destination against this school's notification registry.
    filler_ids is the verified set of this school's filler account IDs.
    classify receives post text and candidate rules and returns rule index/reason,
    or None. Exceptions leave the post eligible for a later retry.
    """
    config = load(con, circle)
    if not config['enabled']:
        return 0
    con.execute("""
        CREATE TABLE IF NOT EXISTS content_monitor_seen(
            circle TEXT NOT NULL, feed TEXT NOT NULL, created_ms INTEGER NOT NULL,
            PRIMARY KEY(circle, feed)
        )
    """)
    hits = 0
    for post in posts:
        timestamp = post.get('created_ms')
        feed = str(post.get('id') or '')
        body = str(post.get('content') or '').strip()
        if (str(post.get('circle')) != str(circle) or not feed.isdigit() or not body
                or type(timestamp) is not int or timestamp < config['since_ms']):
            continue
        if con.execute(
            'SELECT 1 FROM content_monitor_seen WHERE circle=? AND feed=?', (circle, feed)
        ).fetchone():
            continue
        candidates = [rule for rule in config['rules']
                      if rule['kind'] == 'content' or rule['value'].casefold() in body.casefold()]
        decision = classify(body, candidates) if candidates else None
        if decision is not None:
            index, reason = decision
            if type(index) is not int or not 0 <= index < len(candidates) or not str(reason).strip():
                raise ValueError('模型返回无效的监测判断')
        # Recheck after the model call: a changed or disabled rule set is never used to send.
        if load(con, circle) != config:
            break
        event_id = None
        with con:
            inserted = con.execute(
                'INSERT OR IGNORE INTO content_monitor_seen VALUES (?,?,?)',
                (circle, feed, timestamp),
            )
            if not inserted.rowcount or decision is None:
                continue
            rule = candidates[index]
            author_id = str(post.get('author_id') or '')
            author_kind = ('本校填充号' if author_id in filler_ids else
                           '其他账号' if author_id else '来源未核实')
            detail = dict(action='内容监测', feed=feed, keyword=rule['value'],
                          author_kind=author_kind, reason=str(reason)[:500],
                          url='https://hy.sns.sohu.com/?feedDetail=' + feed,
                          result='未配置通知')
            if config.get('destination') and deliver:
                detail['result'] = '发送结果待核对'
            event_id = con.execute(
                'INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle, 'governance', int(time.time()), json.dumps(detail, ensure_ascii=False)),
            ).lastrowid
        hits += 1
        if detail['result'] == '发送结果待核对':
            if load(con, circle) != config:
                detail['result'] = '配置已变更，未发送'
            else:
                try:
                    detail['result'] = '已通知' if deliver(config['destination'], detail.copy()) else '通知失败'
                except Exception:
                    detail['result'] = '通知失败'
            with con:
                con.execute('UPDATE events SET detail=? WHERE id=? AND circle=?',
                            (json.dumps(detail, ensure_ascii=False), event_id, circle))
    return hits
