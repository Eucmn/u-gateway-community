"""AI 问答：按触发条件找提问 → 查本校资料库 → 用圈主指定的账号回复。

口径（2026-11-06 与用户确认）：
- 平时只回「被 @ 的」帖子，开学季可以切到「每条都看」。
- 查不到资料时用圈主自己设的兜底回复（比如留微信），**不编答案**。
- 回复前人工审核默认打开，圈主可以自己关。
- 只处理「新出现的帖子」，第一次运行只建基线不回，避免把历史帖刷一遍。
- 每轮最多回 3 条，每个周期不超过圈主设的每日上限（周期按发帖截止时刻起算 24 小时）。
"""
import filler_pause as fp
import json
import re
import time

import errlog

TRIGGERS = ('mention', 'question', 'all')
MAX_PER_ROUND = 3
MAX_LEN = 200          # 回复长度上限，太长不像人说的
SEEN_KEEP = 3000       # 去重表最多留这么多行，超了从旧到新删

# 判断「这条像在提问」的词。问号单独判，这里只放没有问号的写法。
ASK_WORDS = ('请问', '求问', '想问', '问一下', '请教', '求解答', '求告知', '求推荐',
             '有没有人知道', '有没有知道的', '谁知道', '有人知道', '有没有大佬',
             '怎么办', '怎么弄', '怎么搞', '在哪', '哪里', '几点', '能不能',
             '是不是', '有没有', '如何', '怎么', '为什么', '为啥', '求助', '求个')

PROMPT = '''你在校园社区里替圈主回答同学的问题。

只能用给出的「本校资料」回答，不许用常识补全，不许提别的学校，不许编造地点、时间、电话。
要求：一到两句，口语，像同学在评论区说话。不用「亲」「您好」「感谢提问」这类客服腔，
不加表情，不重复问题，不加「根据资料」这类前缀。
资料不足以回答就返回 {"answer":"","enough":false}；够回答就返回 {"answer":"回答内容","enough":true}。
只返回 JSON。'''


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS qa_jobs('
                'circle TEXT NOT NULL,feed TEXT NOT NULL,question TEXT NOT NULL,'
                "answer TEXT NOT NULL DEFAULT '',state TEXT NOT NULL,"
                "reason TEXT NOT NULL DEFAULT '',actor TEXT NOT NULL DEFAULT '',"
                'created INTEGER NOT NULL,sent_at INTEGER NOT NULL DEFAULT 0,'
                "comment_id TEXT NOT NULL DEFAULT '',PRIMARY KEY(circle,feed))")


def config(con, circle, admin):
    """读这所学校的问答配置，缺的字段按默认值补齐。"""
    import reply_policy
    row = con.execute("SELECT value FROM settings WHERE circle=? AND scope='qa'", (circle,)).fetchone()
    value = json.loads(row[0]) if row else {}
    return reply_policy.qa_config(admin, value)


# ------------------------------------------------------------------ 判定

def is_question(text, mode, alias):
    """这条帖子算不算在提问。"""
    text = str(text or '')
    if not text.strip():
        return False
    if mode == 'mention':
        return bool(alias) and ('@' + alias) in text
    if '?' in text or '？' in text:
        return True
    return any(word in text for word in ASK_WORDS)


def _accounts(session, circle, actor, admin):
    """本圈账号：返回 (需跳过的回复/管理员 id 集合, id → 昵称)。仅跳过 AI 回复账号与管理员，普通填充账号照常参与问答。"""
    mine = {x for x in (str(actor or ''), str(admin or '')) if x}
    names = {}
    try:
        import anonymous_identity
        for u in anonymous_identity.users(session, str(circle), minimum=0):
            uid = str(u.get('userId') or '')
            if not uid:
                continue
            names[uid] = str(u.get('userName') or '')
    except Exception:
        errlog.note('问答引擎读账号列表失败')
    return mine, names


def _cycle(now):
    """当前发帖周期的起止。周期从该校发帖截止时刻起算 24 小时，不是日历天。"""
    import post_schedule
    try:
        return post_schedule.cycle('normal', int(now))
    except Exception:
        return int(now) - 86400, int(now)


def sent_this_cycle(con, circle, now=None):
    now = int(now or time.time())
    begin, end = _cycle(now)
    row = con.execute("SELECT count(*) FROM qa_jobs WHERE circle=? AND state='sent' "
                      "AND sent_at>=? AND sent_at<? AND reason IN ('knowledge','fallback')", (circle, begin, end)).fetchone()
    return row[0] if row else 0


# ------------------------------------------------------------------ 生成

def _ask_model(con, circle, key_path, question, sources, guidance, feed_ref=None):
    """只根据候选资料写一句回答。资料不够就返回空。"""
    import model_client
    try:
        policy = PROMPT + ('\n本校补充规则只用于语气和格式，不能改变资料中的事实。' if guidance else '')
        request = {'question': question, 'materials': sources}
        if guidance:
            request['school_style_guidance'] = guidance
        out, meta = model_client.call(con, circle, key_path, policy, request, max_tokens=400, business_ref=model_client.task_ref(con,circle,'qa_engine/0',feed_ref or (question,sources,guidance)))
    except Exception as e:
        errlog.note('AI 问答生成失败', model_client._why_of(e))
        return ''
    if not isinstance(out, dict) or not out.get('enough'):
        return ''
    answer = str(out.get('answer') or '').strip()
    return answer


def compose(con, circle, key_path, question, conf, feed_ref=None):
    """决定回什么。返回 (内容, 依据)。依据是 knowledge / fallback / ''。"""
    import knowledge
    fallback = str(conf.get('fallback') or '').strip()
    guidance = str(conf.get('prompt') or '').strip() if conf.get('style_guidance_enabled') is True else ''
    result = {'state': 'no_evidence', 'answer': '', 'sources': []}
    if (isinstance(question, str) and 2 <= len(question.strip()) <= 500
            and len(knowledge.normalize(question)) >= 2):
        try:
            result = knowledge.preview(con, circle, question)
        except Exception as e:
            errlog.note('AI 问答查资料库失败', type(e).__name__)
    state = str(result.get('state') or '')
    if state == 'matched':
        answer = str(result.get('answer') or '').strip()
        if answer:
            if guidance:
                answer = _ask_model(con, circle, key_path, question,
                                    [{'question': question, 'answer': answer}], guidance,feed_ref=feed_ref) or answer
            return answer, 'knowledge'
    if state == 'candidates':
        sources = [{k: s.get(k) for k in ('question', 'answer', 'source')}
                   for s in (result.get('sources') or [])[:3]]
        answer = _ask_model(con, circle, key_path, question, sources, guidance,feed_ref=feed_ref)
        if answer:
            return answer, 'knowledge'
    return fallback, ('fallback' if fallback else '')


ADMIN_SUFFIX = '\n——内容根据圈子动态及评论总结生成'

def _clean(answer, is_admin=False):
    text = ' '.join(str(answer or '').split())
    if not text:
        return ''
    if text.startswith('AI 回复：') or text.startswith('AI回复：'):
        text = re.sub(r'^AI\s*回复[：:]\s*', '', text)
    if is_admin:
        limit = max(20, MAX_LEN - len(ADMIN_SUFFIX))
        return text[:limit] + ADMIN_SUFFIX
    return text[:MAX_LEN]


# ------------------------------------------------------------------ 发送

def deliver(session, con, circle, admin, feed, content, actor):
    """把一条回复真的发出去，回读确认。返回 (ok, 说明)。"""
    import comments
    try:
        if str(actor) == str(admin):
            import proxy_pool
            if ADMIN_SUFFIX not in str(content or ''):
                content = _clean(content, is_admin=True)
            res = proxy_pool.send_admin_reply_via_proxy(
                con, circle,
                lambda _px: comments._admin_send(session, feed, content, proxy=_px),
                ref=f"qa_reply:{circle}:{feed}",
                detail={'scene': 'qa_reply', 'circle': str(circle), 'feed_id': str(feed)},
            )
        else:
            res = comments._send(session, circle, feed, actor, content)
    except Exception as e:
        errlog.note('AI 问答回复发送出错', type(e).__name__)
        return False, type(e).__name__
    status = res.get('status')
    cid = str((res.get('data') or {}).get('commentId') or '')
    if status != 100000 or not cid:
        return False, '平台返回 %s' % status
    if not comments._verify(session, feed, cid):
        comments._hide(session, circle, cid)
        return False, '回读不到，已撤回'
    return True, cid


def _log(con, circle, detail):
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle, 'qa', int(time.time()), json.dumps(detail, ensure_ascii=False)))


def _trim(con, circle):
    total = con.execute('SELECT count(*) FROM qa_jobs WHERE circle=?', (circle,)).fetchone()[0]
    if total <= SEEN_KEEP:
        return
    con.execute("DELETE FROM qa_jobs WHERE circle=? AND state IN ('seen','skipped') AND rowid IN "
                "(SELECT rowid FROM qa_jobs WHERE circle=? AND state IN ('seen','skipped') "
                'ORDER BY created LIMIT ?)', (circle, circle, total - SEEN_KEEP))


# ------------------------------------------------------------------ 主流程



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

def run(session, con, circle, admin, key_path, limit=MAX_PER_ROUND):
    """跑一轮。返回这一轮做了什么，给日志和自检看。"""
    schema(con)
    conf = config(con, circle, admin)
    if not conf.get('enabled') or not conf.get('auto'):
        return {'state': 'off'}
    mode = str(conf.get('mode') or 'mention')
    if mode not in TRIGGERS:
        mode = 'mention'
    actor = str(conf.get('actor') or '')
    if fp.PAUSED and not fp.admin(session,actor):return {'state':'no_actor'}
    if not actor:

        return {'state': 'no_actor'}
    now = int(time.time())

    import collector
    try:
        posts = collector.collect(session, con, circle)
    except Exception as e:
        errlog.note('AI 问答读帖失败', type(e).__name__)
        return {'state': 'read_failed'}

    known = {r[0] for r in con.execute('SELECT feed FROM qa_jobs WHERE circle=?', (circle,))}
    if not known:
        # 第一次跑：只把当前这批帖子标成基线，一条都不回。
        marked = 0
        for item in posts:
            feed = str(item.get('id') or '')
            if not feed:
                continue
            con.execute('INSERT OR REPLACE INTO qa_jobs(circle,feed,question,state,reason,created) '
                        'VALUES(?,?,?,?,?,?)',
                        (circle, feed, str(item.get('content') or '')[:500], 'seen', '基线', now))
            marked += 1
        con.commit()
        return {'state': 'baseline', 'marked': marked}

    review = bool(conf.get('review', True))
    left = limit if review else int(conf.get('daily_limit') or 10) - sent_this_cycle(con, circle, now)
    if left <= 0:
        return {'state': 'limited'}

    mine, names = _accounts(session, circle, actor, admin)
    own_feeds = _own_published_feeds(con, circle)
    own_texts = _own_published_texts(con, circle)
    alias = names.get(str(actor), '') if mode == 'mention' else ''
    who = names.get(str(actor)) or ('管理员' if str(actor) == str(admin) else '')
    asked = answered = 0
    for item in posts:
        if answered >= min(limit, left):
            break
        feed = str(item.get('id') or '')
        if not feed or feed in known:
            continue
        if str(item.get('author') or '') in mine:
            continue
        if feed in own_feeds or (_norm_own_text(item.get('content')) in own_texts):
            continue
        text = str(item.get('content') or '')
        if not is_question(text, mode, alias):
            continue
        asked += 1
        content, basis = compose(con, circle, key_path, text, conf, feed_ref=feed)
        content = _clean(content)
        if not content:
            con.execute('INSERT OR REPLACE INTO qa_jobs(circle,feed,question,answer,state,reason,'
                        'actor,created) VALUES(?,?,?,?,?,?,?,?)',
                        (circle, feed, text[:500], '', 'skipped', '没有可用的资料', actor, now))
            _log(con, circle, {'action': 'AI 问答', 'feed': feed, 'question': text[:120],
                               'result': '未回复', 'reason': '没有可用的资料',
                               'actor': who, 'actor_id': actor})
            con.commit()
            continue
        if review:
            con.execute('INSERT OR REPLACE INTO qa_jobs(circle,feed,question,answer,state,reason,'
                        'actor,created) VALUES(?,?,?,?,?,?,?,?)',
                        (circle, feed, text[:500], content, 'pending', basis, actor, now))
            _log(con, circle, {'action': 'AI 问答', 'feed': feed, 'question': text[:120],
                               'answer': content[:200], 'result': '待审核', 'basis': basis,
                               'actor': who, 'actor_id': actor})
            con.commit()
            answered += 1
            continue
        _claim = con.execute('INSERT OR IGNORE INTO qa_jobs(circle,feed,question,answer,state,reason,'
                             'actor,created,sent_at,comment_id) VALUES(?,?,?,?,?,?,?,?,?,?)',
                             (circle, feed, text[:500], content, 'sending', basis, actor, now, 0, ''))
        con.commit()
        if not _claim.rowcount:
            continue
        ok, why = deliver(session, con, circle, admin, feed, content, actor)
        con.execute('UPDATE qa_jobs SET state=?,reason=?,sent_at=?,comment_id=? WHERE circle=? AND feed=?',
                    ('sent' if ok else 'failed', basis if ok else why, now if ok else 0,
                     why if ok else '', circle, feed))
        _log(con, circle, {'action': 'AI 问答', 'feed': feed, 'question': text[:120],
                           'answer': content[:200], 'result': '已回复' if ok else '失败',
                           'basis': basis, 'reason': '' if ok else why,
                           'actor': who, 'actor_id': actor})
        con.commit()
        answered += 1

    _trim(con, circle)
    con.commit()
    return {'state': 'ok', 'asked': asked, 'handled': answered, 'review': review}


def pending(con, circle):
    """待审核的回复。"""
    schema(con)
    rows = con.execute("SELECT feed,question,answer,reason,actor,created FROM qa_jobs "
                       "WHERE circle=? AND state='pending' ORDER BY created", (circle,)).fetchall()
    return [{'feed': r[0], 'question': r[1], 'answer': r[2], 'basis': r[3],
             'actor': r[4], 'created': r[5]} for r in rows]


def approve(session, con, circle, admin, feed):
    """圈主点了通过，把这条发出去。"""
    schema(con)
    row = con.execute("SELECT question,answer,actor FROM qa_jobs "
                      "WHERE circle=? AND feed=? AND state='pending'", (circle, str(feed))).fetchone()
    if not row:
        raise ValueError('这条待审核记录已经处理过了')
    question, content, actor = row
    if not str(actor or '').strip():
        raise ValueError('还没有指定回复账号，先在设置里选一个再通过')
    cur = con.execute("UPDATE qa_jobs SET state='sending' WHERE circle=? AND feed=? AND state='pending'",
                      (circle, str(feed)))
    con.commit()
    if not cur.rowcount:
        raise ValueError('这条待审核记录已经处理过了')
    try:
        ok, why = deliver(session, con, circle, admin, feed, content, actor)
    except Exception as exc:
        con.execute("UPDATE qa_jobs SET state='uncertain',reason=? WHERE circle=? AND feed=? AND state='sending'",
                    (str(exc)[:180], circle, str(feed)))
        con.commit()
        raise
    now = int(time.time())
    con.execute('UPDATE qa_jobs SET state=?,reason=?,sent_at=?,comment_id=? '
                'WHERE circle=? AND feed=?',
                ('sent' if ok else 'failed', '' if ok else why, now if ok else 0,
                 why if ok else '', circle, str(feed)))
    _log(con, circle, {'action': 'AI 问答', 'feed': str(feed), 'question': str(question)[:120],
                       'answer': str(content)[:200], 'result': '已回复' if ok else '失败',
                       'basis': '审核通过', 'reason': '' if ok else why,
                       'actor': '管理员', 'actor_id': admin})
    con.commit()
    return ok, why


def skip(con, circle, feed, reason='圈主没有通过'):
    schema(con)
    con.execute("UPDATE qa_jobs SET state='skipped',reason=? WHERE circle=? AND feed=? "
                "AND state='pending'", (reason, circle, str(feed)))
    _log(con, circle, {'action': 'AI 问答', 'feed': str(feed), 'result': '已忽略', 'reason': reason,
                       'actor': '管理员'})
    con.commit()
