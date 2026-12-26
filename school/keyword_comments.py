"""Explicit, per-circle keyword replies. Separate from source-comment copying."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import filler_pause as fp
import json
import re
import secrets
import time
import unicodedata

import move
from pathlib import Path
from actor_preferences import comment_mutes

SCOPE = 'keyword_comments'
MAX_AGE = 1800
REPLY_STUDY_ABUSE = re.compile(r'代课|替课|刷课|代刷|刷网课|替上课|代上课|代学|替学|代考|替考|刷考')
REPLY_SEPARATORS = re.compile(r'[\W_\u200b-\u200f\u2060\ufeff]+')



def normalize(text):
    return unicodedata.normalize('NFKC', str(text or '')).casefold()


def blocked_reply(reply, con=None, circle=None):
    if not reply:
        return False
    from subject_policy import sensitive_reason, cross_school_reason
    compact = REPLY_SEPARATORS.sub('', normalize(reply))
    if REPLY_STUDY_ABUSE.search(compact) or sensitive_reason(reply):
        return True
    host = ''
    if con is not None and circle:
        try:
            import material_store
            host = material_store.school_name(con, circle) or ''
        except Exception:
            host = ''
    return bool(cross_school_reason(reply, host or None))


def rule_terms(rule):
    return rule.get('keywords') or [rule['keyword']]


def config(con, circle):
    row = con.execute('SELECT value FROM settings WHERE circle=? AND scope=?', (circle, SCOPE)).fetchone()
    return json.loads(row[0]) if row else {'enabled': False, 'rules': []}


def fillers(session, circle):
    if fp.PAUSED:return set()
    result = session.core('/circle/bump/user/list/v20', {'circle_id': circle, 'query_type': 2})
    if result.get('status') != 100000:
        raise ValueError('读取填充账号失败，请检查狐友授权')
    return {str(item.get('userId')) for item in (result.get('data') or {}).get('list', [])}


def comment_actors(session, con, circle):
    """能参与评论的填充账号：本圈填充号减掉人设页勾了「不参与填充评论」的。

    填充评论一直按这个名单发，关键词评论也必须按它，否则勾了不参与评论的账号
    被规则点名后照样会去评论。
    """
    return fillers(session, circle)


def save(con, circle, session, body, now=None):
    now = int(time.time() if now is None else now)
    previous = config(con, circle)
    enabled = body.get('enabled', previous['enabled']) is True
    raw = body.get('rules')
    if not isinstance(raw, list) or len(raw) > 20 or (enabled and not raw):
        raise ValueError('请设置 1–20 条规则后启用')
    needs = any(isinstance(rule, dict) and rule.get('actor') != 'admin' for rule in raw)
    ids = fillers(session, circle) if needs else set()
    muted = comment_mutes(con, circle) if needs else set()
    rules = []
    seen = set()
    for rule in raw:
        if not isinstance(rule, dict):
            raise ValueError('规则格式有误')
        keyword, actor, reply, image = (str(rule.get(field) or '').strip() for field in ('keyword', 'actor', 'reply', 'image'))
        words = [part.strip() for part in re.split(r'[,，、;；]', keyword) if part.strip()]
        keys = {normalize(word) for word in words}
        if not 1 <= len(words) <= 20 or any(len(word)>50 for word in words):
            raise ValueError('每条规则可填 1–20 个关键词，每个最多 50 字')
        if len(keys)!=len(words) or keys & seen:
            raise ValueError('关键词不可重复')
        if image:
            if not re.fullmatch(r'[0-9a-f]{16}\.jpg', image):
                raise ValueError('配图无效，请重新上传')
            if not (Path((_data_home() + '/school/assets/keyword')) / str(circle) / image).is_file():
                raise ValueError('配图已不存在，请重新上传')
        if not reply and not image:
            raise ValueError('回复文字和配图至少填一个')
        if len(reply) > 300:
            raise ValueError('回复最多 300 字')
        if blocked_reply(reply, con, circle):
            raise ValueError('检测到内容违规，无法保存，请修改回复内容后重试。')
        if actor != 'admin':
            if actor not in ids:
                raise ValueError('请选择当前圈子的管理员或填充账号')
        seen.update(keys)
        saved = next((old for old in previous['rules'] if previous['enabled'] and
                      (rule_terms(old), old['actor'], old['reply']) == (words, actor, reply)), None)
        rules.append({'keyword': '、'.join(words), 'keywords': words, 'actor': actor,
                      'reply': reply, 'image': image, 'start': saved['start'] if saved else now + 1})
    value = {'enabled': enabled, 'rules': rules}
    con.execute('INSERT INTO settings(circle,scope,value) VALUES(?,?,?) '
                'ON CONFLICT(circle,scope) DO UPDATE SET value=excluded.value',
                (circle, SCOPE, json.dumps(value, ensure_ascii=False)))
    con.commit()
    return value


def toggle(con, circle, enabled, now=None):
    value = config(con, circle)
    if enabled and not value['rules']:
        raise ValueError('请先设置至少一条关键词规则')
    if value['enabled'] != enabled:
        value['enabled'] = enabled
        if enabled:
            start = int(time.time() if now is None else now) + 1
            for rule in value['rules']:
                rule['start'] = start
        con.execute('UPDATE settings SET value=? WHERE circle=? AND scope=?',
                    (json.dumps(value, ensure_ascii=False), circle, SCOPE))
        con.commit()
    return value


def tick(session, con, circle, now, send, record, clock_gap, verify):
    value = config(con, circle)
    if not value['enabled'] or not value['rules']:
        return None
    # Existing rules may predate the save validator. Keep their settings editable
    # while excluding blocked replies from automatic dispatch.
    active_rules = [rule for rule in value['rules'] if (not fp.PAUSED or rule['actor']=='admin') and not blocked_reply(rule.get('reply'), con, circle)]
    if not active_rules:
        return None
    con.execute('CREATE TABLE IF NOT EXISTS keyword_comment_clock (circle TEXT PRIMARY KEY, next_at INTEGER)')
    con.execute('CREATE TABLE IF NOT EXISTS keyword_comment_attempts (circle TEXT, feed TEXT, at INTEGER, PRIMARY KEY(circle,feed))')
    poll = con.execute('INSERT INTO keyword_comment_clock VALUES(?,?) ON CONFLICT(circle) DO UPDATE '
                       'SET next_at=excluded.next_at WHERE keyword_comment_clock.next_at<=?',
                       (circle, now + 90, now))
    con.commit()
    if not poll.rowcount:
        return None
    # 名单只取一次。勾了「不参与填充评论」的账号在这里就剔掉，后面连规则都不进候选，
    # 不然它会每轮重试同一条帖子，一直撞到 30 分钟窗口过期，还把后面的规则挡住。
    allowed = set()
    if any(rule['actor'] != 'admin' for rule in active_rules):
        try:
            allowed = comment_actors(session, con, circle)
        except Exception:
            allowed = set()
    for item in reversed(move.list_feeds(session, circle, '')['items']):
        feed = str(item['id'])
        stamp = int(item['time'])
        if stamp > 10**12:
            stamp //= 1000
        if feed in own_feeds or (_norm_own_text(item.get('content')) in own_texts):
            continue
        if item['anonymous'] or not feed.isdigit() or not now-MAX_AGE <= stamp <= now:
            continue
        if con.execute('SELECT 1 FROM keyword_comment_attempts WHERE circle=? AND feed=?', (circle, feed)).fetchone():
            continue
        rules = [rule for rule in active_rules if rule['start'] <= stamp
                 and (rule['actor'] == 'admin' or rule['actor'] in allowed)]
        if not rules:
            continue
        snippet = str(item.get('content') or '')
        choices = [(rule, word, normalize(word)) for rule in rules for word in rule_terms(rule)]
        normalized_snippet = normalize(snippet)
        if len(snippet) < 400 and not any(term in normalized_snippet for _, _, term in choices):
            continue
        try:
            full = move._feed(session, circle, feed)
        except ValueError:
            continue
        if full.get('anonymous'):
            continue
        text = normalize(full.get('content'))
        match = next(((rule, word) for rule, word, term in choices if term in text), None)
        if not match:
            continue
        rule, word = match
        target = rule['actor']
        actor = str(session.uid) if target == 'admin' else target
        if target != 'admin' and target not in allowed:
            continue
        if actor == str(full.get('userId') or ''):
            continue
        if config(con, circle) != value:
            return None
        reserve = con.execute('INSERT OR IGNORE INTO keyword_comment_attempts VALUES(?,?,?)', (circle, feed, now))
        if reserve.rowcount:
            con.execute('INSERT OR REPLACE INTO comment_clock VALUES(?,?)', (circle, now + clock_gap))
        con.commit()
        if not reserve.rowcount:
            continue
        detail = '关键词评论 · ' + word
        image = str(rule.get('image') or '')
        if image:
            detail += ' · 配图'
        cid = ''
        stage = '图片准备' if image else '评论发送'
        try:
            pic = ''
            if image:
                import io
                from PIL import Image
                import source_images
                raw = (Path((_data_home() + '/school/assets/keyword')) / str(circle) / image).read_bytes()
                shot = Image.open(io.BytesIO(raw))
                pic = json.dumps([source_images.upload_bytes(session, raw, shot.width, shot.height, 'image/jpeg')])
            stage = '评论发送'
            if pic:
                if target == 'admin':
                    import proxy_pool
                    result = proxy_pool.send_admin_reply_via_proxy(
                        con, circle,
                        lambda _px: session.core('/v8/comment/pic', {
                            'feed_id': feed, 'content': rule['reply'], 'comment_type': 'comment',
                            'tid': str(int(time.time() * 1000)), 'anonymous': '0', 'dynamic_pic': pic,
                        }, post=True, proxy=_px),
                        ref=f"kw_pic:{circle}:{feed}:{rule.get('id','')}",
                        detail={'scene': 'keyword_reply_pic', 'circle': str(circle), 'feed_id': str(feed)},
                    )
                else:
                    result = session.core('/circle/bump/comment/pic/v20', {
                        'circle_id': circle, 'feed_id': feed, 'content': rule['reply'],
                        'comment_type': 'comment', 'user_id': session.uid, 'bump_user_id': actor,
                        'tid': str(int(time.time() * 1000)), 'dynamic_pic': pic,
                    }, post=True)
            elif target == 'admin':
                import proxy_pool
                result = proxy_pool.send_admin_reply_via_proxy(
                    con, circle,
                    lambda _px: session.core('/v8/comment/text', {
                        'feed_id': feed, 'content': rule['reply'], 'comment_type': 'comment',
                        'tid': str(int(time.time() * 1000)), 'anonymous': '0',
                    }, post=True, proxy=_px),
                    ref=f"kw_text:{circle}:{feed}:{rule.get('id','')}",
                    detail={'scene': 'keyword_reply_text', 'circle': str(circle), 'feed_id': str(feed)},
                )
            else:
                result = send(session, circle, feed, actor, rule['reply'])
            status = result.get('status')
            if status != 100000:
                code = str(status or '')
                code = code if re.fullmatch(r'[0-9]{1,12}', code) else '未提供'
                reason = str(result.get('desc') or result.get('message') or '')
                reason = re.sub(r'https?://\S+|[A-Za-z0-9_-]{24,}', '[已省略]', reason)
                reason = ' '.join(reason.split())[:100]
                detail += ' · 平台状态 ' + code + (('：' + reason) if reason else '')
            cid = str((result.get('data') or {}).get('commentId') or '')
            stage = '发送后核对'
            state = 'verified' if result.get('status') == 100000 and cid and verify(session, feed, cid) else (
                'submitted' if result.get('status') == 100000 else 'failed')
        except Exception as error:
            state = 'failed' if stage == '图片准备' else 'uncertain'
            detail += ' · ' + stage + '异常（' + type(error).__name__ + '）'
        # 管理员发的那条跟填充评论一样记 __ADMIN__，记录页才认得出，也不会跟
        # 「同一帖只发一条管理员评论」的去重打架。
        record(con, circle, 'keyword:'+secrets.token_hex(8), feed,
               '__ADMIN__' if target == 'admin' else actor, rule['reply'] or '[图片]', cid, '', '', state, detail)
        return {'sent': int(state == 'verified'), 'keyword': True}
    return None


def _own_published_feeds(con, circle):
    """返回本圈由工具发出的所有帖子 feed_id 集合（含管理员匿名帖、早报、填充帖），禁止任何自动回复。"""
    import re as _re
    feeds = set()
    try:
        for (detail,) in con.execute(
            "SELECT detail FROM events WHERE circle=? AND category='posting' ORDER BY id DESC LIMIT 500",
            (str(circle),),
        ):
            if not detail:
                continue
            for m in _re.findall(r'feedDetail=(\d+)', str(detail)):
                feeds.add(m)
            for m in _re.findall(r'"(?:feed_id|feedId|feed)"\s*:\s*"?(\d+)"?', str(detail)):
                feeds.add(m)
    except Exception:
        pass
    try:
        for (val,) in con.execute(
            "SELECT value FROM posting_queue WHERE circle=? AND state IN ('verified','submitted','sent') ORDER BY rowid DESC LIMIT 500",
            (str(circle),),
        ):
            if not val:
                continue
            for m in _re.findall(r'feedDetail=(\d+)', str(val)):
                feeds.add(m)
            for m in _re.findall(r'"(?:feed_id|feedId|feed)"\s*:\s*"?(\d+)"?', str(val)):
                feeds.add(m)
    except Exception:
        pass
    return feeds


def _norm_own_text(text):
    import re as _re
    s = _re.sub(r'\s+', '', str(text or '')).strip()
    return s[:40] if len(s) >= 8 else ''

def _own_published_texts(con, circle):
    """返回本圈由工具发出/待发的所有帖子正文指纹（含 unknown/断连未拿到 feed_id 的帖子），兜底拦截自评。"""
    import json as _json
    texts = set()
    try:
        for (detail,) in con.execute(
            "SELECT detail FROM events WHERE circle=? AND category='posting' ORDER BY id DESC LIMIT 500",
            (str(circle),),
        ):
            if not detail:
                continue
            try:
                d = _json.loads(detail)
                nt = _norm_own_text(d.get('content'))
                if nt:
                    texts.add(nt)
            except Exception:
                pass
    except Exception:
        pass
    try:
        for (val,) in con.execute(
            "SELECT value FROM posting_queue WHERE circle=? AND state IN ('verified','submitted','sent','unknown','scheduled') ORDER BY rowid DESC LIMIT 500",
            (str(circle),),
        ):
            if not val:
                continue
            try:
                d = _json.loads(val)
                nt = _norm_own_text(d.get('content'))
                if nt:
                    texts.add(nt)
            except Exception:
                pass
    except Exception:
        pass
    return texts
