"""One-way submission of selected local Huyou posts. No outbound network calls."""
import hmac
import json
import os
import re
import time
from urllib.parse import urlsplit, urlunsplit

PATH = '/api/channel-submission'


def receiver_token():
    token = os.environ.get('HUYOU_SUBMISSION_TOKEN', '')
    return token if re.fullmatch('[A-Za-z0-9_-]{32,128}', token) else ''


def receiver_allowed(handler, public_origin):
    """Only a configured server client may read the selected items."""
    headers = handler.headers
    tokens = headers.get_all('Authorization', [])
    token = receiver_token()
    return bool(token and (public_origin or handler.client_address[0] == '127.0.0.1')
                and handler.path == PATH and handler.command == 'POST'
                and 'Origin' not in headers and 'Cookie' not in headers
                and len(tokens) == 1 and tokens[0].isascii()
                and hmac.compare_digest(tokens[0], 'Bearer ' + token))


def pictures(feed):
    media = feed.get('picFeed')
    pics = media.get('pics') if isinstance(media,dict) else None
    urls = []
    for pic in pics[:9] if isinstance(pics,list) else ():
        if not isinstance(pic,dict):
            continue
        value = str(pic.get('rp') or pic.get('bp') or pic.get('tp') or '')[:2048]
        try:
            url = urlsplit(value)
            if (url.scheme in ('https','http') and url.port in (None,443)
                    and not url.username and not url.password
                    and re.fullmatch(r'[\w.-]+\.cdn\.sohucs\.com', url.hostname or '', re.ASCII)):
                link = urlunsplit(('https', url.hostname, url.path, url.query, ''))
                if link not in urls:
                    urls.append(link)
        except ValueError:
            continue
    return [{'url': link} for link in urls]


def _recent(con, circle):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='circle_posts'").fetchone():
        return {}
    items = {}
    rows = con.execute('SELECT id,value,seen FROM circle_posts WHERE circle=? ORDER BY seen DESC,id DESC LIMIT 100',
                       (circle,))
    for ident, raw, seen in rows:
        if not re.fullmatch(r'[1-9][0-9]{0,31}', str(ident)):
            continue
        try:
            value = json.loads(raw)
            if (not isinstance(value,dict) or str(value.get('id')) != ident
                    or value.get('deleted') or value.get('private')):
                continue
            content = str(value.get('content') or '').strip()[:6000]
            if not content or content == '该动态已删除':
                continue
            images = pictures({'picFeed':{'pics':[{'rp':i['url']} for i in value.get('images',[])
                                                  if isinstance(i,dict) and 'url' in i]}})
            items[ident] = dict(id=ident, content=content, url='https://hy.sns.sohu.com/?feedDetail='+ident,
                                author='', author_name='', board='', images=images, has_images=bool(images),
                                collected=int(seen), published_at=int(value.get('published_at') or 0))
        except (TypeError,ValueError):
            continue
    return items


def _selected(con, circle):
    con.execute('''CREATE TABLE IF NOT EXISTS outgoing_submissions(
        circle TEXT, feed TEXT, snapshot TEXT NOT NULL, created INTEGER, PRIMARY KEY(circle,feed))''')
    return dict(con.execute('SELECT feed,snapshot FROM outgoing_submissions WHERE circle=? ORDER BY created DESC',
                            (circle,)))


def _snapshot(post):
    # A changed post needs fresh approval. Never include the author or account.
    return json.dumps([post['content'], post['images']], ensure_ascii=False)


def manage(session, con, circle, body):
    """Local administrator session only. This endpoint cannot ingest external posts."""
    if not circle:
        raise ValueError('请先绑定本圈')
    action = body.get('action', 'status')
    recent = _recent(con,circle)
    selected = _selected(con,circle)
    if action == 'status':
        return {'connected': bool(receiver_token()), 'authorized': bool(session.authorized),
                'posts': [dict(p, selected=selected.get(k)==_snapshot(p)) for k,p in recent.items()]}
    if action not in ('submit','withdraw'):
        raise ValueError('不支持该操作')
    feed = str(body.get('feed') or '')
    if action == 'withdraw':
        con.execute('DELETE FROM outgoing_submissions WHERE circle=? AND feed=?',(circle,feed))
        return {'selected':False}
    if not session.authorized or not session.uid:
        raise ValueError('请先授权本圈管理员')
    if not receiver_token():
        raise ValueError('未配置接稿端，请复制稿件后手动投稿')
    if not recent.get(feed) or body.get('confirmed') is not True:
        raise ValueError('请先选中本圈帖子并确认投稿')
    post = recent[feed]
    if body.get('content') != post['content'] or body.get('images') != post['images']:
        raise ValueError('帖子已更新，请重新预览')
    con.execute('INSERT OR REPLACE INTO outgoing_submissions VALUES(?,?,?,?)',
                (circle,feed,_snapshot(post),int(time.time())))
    return {'selected': True}


def export(con, circle, school, body):
    """Keep the receiving service's list/images format, scoped to approved snapshots."""
    if not receiver_token() or not circle or body.get('school',school) != school:
        raise ValueError('接稿范围无效')
    action = body.get('action')
    if action not in ('list','images'):
        raise ValueError('只支持读取已选投稿')
    recent = _recent(con,circle)
    approved = {k:recent[k] for k,v in _selected(con,circle).items()
                if k in recent and v == _snapshot(recent[k])}
    if action == 'images':
        ids = body.get('feed_ids',[])
        if not isinstance(ids,list) or len(ids)>9:
            raise ValueError('一次最多读取九篇稿件')
        return {'items':[{'feed_id':k,'content':approved[k]['content'],'images':approved[k]['images']}
                         for k in ids if isinstance(k,str) and k in approved]}
    limit = max(1,min(100,int(body.get('limit') or 100)))
    return {'circle':circle,'posts':list(approved.values())[:limit],'fill_ids':[],'admin_ids':[]}
