"""Forward public links through the current circle's registered QQ bot."""
import json
import re
import secrets
import time
from urllib.parse import urlsplit

import bridge
import move
import notification_registry
import notify

SCOPE = 'qq_post_share'
POST_URL = 'https://hy.sns.sohu.com/?feedDetail='
DEFAULT_FORMAT = {'batch': 1, 'prefix': '', 'suffix': ''}


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS qq_post_shares (
        circle TEXT, feed TEXT, destination TEXT, state TEXT, at INTEGER,
        PRIMARY KEY(circle, feed, destination))""")
    con.execute("""CREATE TABLE IF NOT EXISTS qq_post_share_buffer (
        circle TEXT, destination TEXT, feed TEXT, payload TEXT, queued_at INTEGER,
        PRIMARY KEY(circle, destination, feed))""")


def load(con, circle):
    row = con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',
                      (circle, SCOPE)).fetchone()
    saved = json.loads(row[0]) if row else {}
    config = {**DEFAULT_FORMAT, **saved}
    if 'rules' not in config:
        config['rules'] = [
            {**config, 'id': 'legacy', 'board': str(config['board'])}
        ] if config.get('board') else []
    config.setdefault('automatic', bool(config['rules']))
    if not config['rules']:
        config['automatic'] = False
    return config


def channels(con, circle):
    return notification_registry.load(con, circle, notify.load(con, circle))


def public_feed(circle, feed):
    if not isinstance(feed, str) or not feed.isdigit() or len(feed) > 30:
        raise ValueError('请选择本圈帖子')
    post = move._feed(bridge.Session(), circle, feed)
    if str(post.get('feedId')) != feed or post.get('anonymous') is not False:
        raise ValueError('只支持转发可公开访问的普通帖')
    if str(post.get('content') or '').strip() == '该动态已删除':
        raise ValueError('这条帖子已删除')
    return post


def post_link(feed):
    return POST_URL + str(int(feed))


def summary(post):
    text = re.sub(r'https?://[^\s]+|<[^>]+>', '', str(post.get('content') or ''))
    text = ' '.join(text.split())
    return (text[:26] + ('…' if len(text) > 26 else '')) or '查看图片帖'


def markdown_text(value):
    value = value.replace('[', '［').replace(']', '］')
    return re.sub(r'([\\\x60*_{}<>#+.!|~-])', r'\\\1', value)


def suffix_config(body):
    link, label = body.get('suffix_link', ''), body.get('suffix_label', '')
    if not isinstance(link, str) or len(link) > 1000 or not isinstance(label, str) or len(label) > 20:
        raise ValueError('后缀链接限 1000 个字符，显示文字限 20 个字符')
    link, label = link.strip(), label.strip()
    if label in ('点击查看', '查看原帖'):
        raise ValueError('请为后缀链接另设显示文字')
    if label and not link:
        raise ValueError('填写链接显示文字时，需同时填写后缀链接')
    if link:
        try:
            parsed = urlsplit(link)
            valid = parsed.scheme in ('https', 'http') and parsed.hostname and not parsed.username and not parsed.password
        except ValueError:
            valid = False
        if not valid or re.search(r'[\s\x00-\x1f\x7f<>"\\]', link):
            raise ValueError('请输入完整的 HTTP 或 HTTPS 链接')
    return {'suffix_link': link, 'suffix_label': label}


def message(posts, cfg, *, markdown=False):
    def text(value):
        return markdown_text(value) if markdown else value

    def link_text(url, label):
        if not markdown:
            return label or url
        if not label:
            return '<' + url + '>'
        target = url.replace('(', '%28').replace(')', '%29')
        return '[' + text(label) + '](' + target + ')'

    entries = [text(summary(post)) + '\n' + link_text(post_link(post['feedId']), '查看原帖') for post in posts]
    suffix = '\n'.join(filter(None, (
        text(cfg.get('suffix', '')),
        link_text(cfg['suffix_link'], cfg.get('suffix_label', '')) if cfg.get('suffix_link') else '',
    )))
    return '\n──────────\n'.join(filter(None, (text(cfg.get('prefix', '')), '\n\n'.join(entries), suffix)))


def send_batch(con, circle, group, posts, cfg):
    channel = notification_registry.group_channel(channels(con, circle), group)
    schema(con)
    ids = [str(post['feedId']) for post in posts]
    con.execute('BEGIN IMMEDIATE')
    try:
        for feed in ids:
            result = con.execute(
                "INSERT OR IGNORE INTO qq_post_shares VALUES (?,?,?,'pending',?)",
                (circle, feed, group, int(time.time())))
            if not result.rowcount:
                con.rollback()
                return {'state': 'duplicate'}
        con.commit()
    except Exception:
        con.rollback()
        raise
    state = 'uncertain'
    try:
        state, _ = notify._qq_delivery(channel, message(posts, cfg, markdown=True), markdown=True)
    finally:
        if state == 'failed':
            con.executemany("DELETE FROM qq_post_shares WHERE circle=? AND feed=? AND destination=? AND state='pending'",
                            [(circle, feed, group) for feed in ids])
        else:
            con.executemany('UPDATE qq_post_shares SET state=? WHERE circle=? AND feed=? AND destination=?',
                            [(state, circle, feed, group) for feed in ids])
        con.commit()
    return {'state': state}


def source_boards(session, circle):
    data = move._ok(session.core('/circle/show/v21', {'circle_id': circle, 'with_share': 0}), '读取来源板块')
    boards = {}
    for section in data.get('sections', []):
        group = str(section.get('name') or '其他板块')
        for board in section.get('boardList') or []:
            board_id = str(board.get('boardId') or '')
            if board_id and board.get('anonymous') is False:
                boards.setdefault(board_id, {'boardId': board_id, 'boardName': board.get('boardName') or board_id,
                                             'section': group, 'section_id': str(section.get('sectionType') or '')})
    return list(boards.values())


def board_ids(boards, choice):
    if choice.startswith('section:'):
        section = choice.removeprefix('section:')
        return [board['boardId'] for board in boards if section and board['section_id'] == section]
    return [board['boardId'] for board in boards if board['boardId'] == choice]


def prior_author_scope(rule):
    return (rule or {}).get('authors', 'owner' if rule else 'all')


def rule_sources(rule):
    return rule.get('sources') or ([rule['board']] if rule.get('board') else [])


def selected_boards(boards, sources):
    return {board for choice in sources for board in board_ids(boards, choice)}


def store(con, circle, config, rules):
    # Retain legacy fields for rollback and keep manual formatting derived from the first rule.
    value = {**config, 'rules': rules}
    con.execute('INSERT OR REPLACE INTO settings VALUES (?,?,?)',
                (circle, SCOPE, json.dumps(value, ensure_ascii=False)))
    return value


def manual_format(config):
    return (config['rules'] or [config])[0]


def handle(session, con, circle, body):
    action = body.get('action')
    if action == 'status':
        schema(con)
        rows = con.execute('SELECT feed,state,at FROM qq_post_shares WHERE circle=? ORDER BY at DESC LIMIT 12',
                           (circle,)).fetchall()
        return {**notification_registry.public(channels(con, circle)), 'config': load(con, circle),
                'history': rows}
    if not session.authorized:
        raise ValueError('请先授权本圈管理员账号')
    if action == 'choices':
        return {'boards': source_boards(session, circle),
                'posts': [p for p in move.list_feeds(session, circle)['items'] if not p['anonymous']]}
    group = str(body.get('group') or '')
    if action == 'preview':
        return {'message': message([public_feed(circle, str(body.get('feed') or ''))], manual_format(load(con, circle)))}
    if action == 'toggle':
        enabled = body.get('enabled')
        if type(enabled) is not bool:
            raise ValueError('自动转发开关无效')
        config = load(con, circle)
        rules = config['rules']
        if enabled and not rules:
            raise ValueError('请先添加至少一条转发规则')
        if enabled and not config['automatic']:
            rules = [{**rule, 'since': int(time.time())} for rule in rules]
        return {'config': store(con, circle, {**config, 'automatic': enabled}, rules)}
    if action == 'remove':
        cfg = load(con, circle)
        identity = str(body.get('id') or '')
        rules = [rule for rule in cfg['rules'] if rule['id'] != identity]
        if len(rules) == len(cfg['rules']):
            raise ValueError('找不到这条转发规则')
        if not rules:
            cfg['automatic'] = False
        return {'config': store(con, circle, cfg, rules)}
    if action == 'save':
        batch = body.get('batch', 1)
        if type(batch) is not int or not 1 <= batch <= 10:
            raise ValueError('每批转发条数须为 1 至 10')
        fmt = {'batch': batch}
        for name in ('prefix', 'suffix'):
            value = body.get(name, '')
            if not isinstance(value, str) or len(value) > 120:
                raise ValueError('前缀和后缀各限 120 个字符')
            fmt[name] = value.strip()
        if re.search(r'(?i)https?\s*[:：]|www\.|#小程序://|(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?#:]|\b)', fmt['prefix']):
            raise ValueError('消息前缀只支持文字，请在后缀设置链接')
        fmt.update(suffix_config(body))
        enabled = body.get('enabled')
        if type(enabled) is not bool:
            raise ValueError('自动转发开关无效')
        sources = body.get('sources')
        if sources is None:
            sources = [str(body.get('board') or '')]
        if (not isinstance(sources, list) or not 1 <= len(sources) <= 150
                or any(not isinstance(source, str) or len(source) > 60 for source in sources)):
            raise ValueError('请至少勾选一个来源板块')
        sources = sorted(set(sources))
        notification_registry.group_channel(channels(con, circle), group)
        available = source_boards(session, circle)
        if any(not board_ids(available, source) for source in sources):
            raise ValueError('来源板块已变更，请刷新后重新勾选')
        config = load(con, circle)
        rules = config['rules']
        identity = str(body.get('id') or '')
        previous = next((rule for rule in rules if rule['id'] == identity), None)
        if identity and previous is None:
            raise ValueError('找不到这条转发规则，请刷新页面')
        if previous is None and len(rules) >= 30:
            raise ValueError('最多可设置 30 条转发规则')
        authors = body.get('authors', prior_author_scope(previous))
        if authors not in ('all', 'owner'):
            raise ValueError('发帖人范围无效')
        scope = selected_boards(available, sources)
        if any(rule['id'] != identity and rule['group'] == group
               and scope & selected_boards(available, rule_sources(rule)) for rule in rules):
            raise ValueError('规则重复，请检查')
        same_route = previous and previous['enabled'] and previous['group'] == group and sorted(rule_sources(previous)) == sources and prior_author_scope(previous) == authors
        since = previous['since'] if enabled and same_route else int(time.time())
        value = {'id': identity or secrets.token_hex(8), 'enabled': enabled,
                 'group': group, 'sources': sources, 'authors': authors, 'since': since, **fmt}
        updated = [value if r['id'] == identity else r for r in rules] if previous else [*rules, value]
        return {'config': store(con, circle, config, updated)}
    if action == 'send':
        return send_batch(con, circle, group, [public_feed(circle, str(body.get('feed') or ''))],
                          manual_format(load(con, circle)))
    raise ValueError('未知转发操作')


def post_time(item):
    stamp = item['time']
    return stamp // 1000 if stamp >= 10**12 else stamp


def tick(session, con, circle):
    config = load(con, circle)
    if not config['automatic']:
        return
    active = [rule for rule in config['rules'] if rule['enabled']]
    if not active:
        return
    groups = channels(con, circle)['groups']
    boards = source_boards(session, circle)
    recent = {}
    schema(con)
    for rule in active:
        if rule['group'] not in groups:
            continue
        scope = selected_boards(boards, rule_sources(rule))
        owner_only = prior_author_scope(rule) == 'owner'
        candidates = {}
        for board in scope:
            if board not in recent:
                recent[board] = move.list_feeds(session, circle, board)['items']
            for item in recent[board]:
                if (not item['anonymous'] and (not owner_only or item['authorId'] == str(session.uid))
                        and item['boardId'] in scope and post_time(item) > rule['since']):
                    candidates[item['id']] = item
        now_q = int(time.time())
        buf_dest = f"{rule['group']}#{rule.get('id') or ''}"
        for item in sorted(candidates.values(), key=lambda item: (post_time(item), item['id'])):
            if con.execute('SELECT 1 FROM qq_post_shares WHERE circle=? AND feed=? AND destination=?',
                           (circle, item['id'], rule['group'])).fetchone():
                continue
            if con.execute('SELECT 1 FROM qq_post_share_buffer WHERE circle=? AND destination=? AND feed=?',
                           (circle, buf_dest, item['id'])).fetchone():
                continue
            try:
                post = public_feed(circle, item['id'])
            except ValueError:
                continue
            if (owner_only and str(post.get('userId')) != str(session.uid)) or str(post.get('boardId')) not in scope:
                continue
            con.execute('INSERT OR IGNORE INTO qq_post_share_buffer(circle,destination,feed,payload,queued_at) VALUES(?,?,?,?,?)',
                        (circle, buf_dest, item['id'], json.dumps(post, ensure_ascii=False), now_q))
        con.commit()
        buf_rows = con.execute(
            'SELECT feed, payload, queued_at FROM qq_post_share_buffer WHERE circle=? AND destination=? ORDER BY queued_at, feed',
            (circle, buf_dest)).fetchall()
        if buf_rows and (len(buf_rows) >= rule['batch'] or now_q - int(buf_rows[0][2]) >= 1800):
            take = buf_rows[:rule['batch']]
            pending = [json.loads(r[1]) for r in take]
            current = load(con, circle)
            if current['automatic'] and rule in current['rules']:
                send_batch(con, circle, rule['group'], pending, rule)
                con.executemany('DELETE FROM qq_post_share_buffer WHERE circle=? AND destination=? AND feed=?',
                                [(circle, buf_dest, r[0]) for r in take])
                con.commit()
