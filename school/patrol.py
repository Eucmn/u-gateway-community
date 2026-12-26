# -*- coding: utf-8 -*-
"""每 8 小时一次的内容巡查（三道检查里的第三道）。

范围：
1. 素材库全量：pending / drafted / disputed 三种状态逐条过敏感规则，命中就跳过并撤掉相关草稿。
2. 已发帖子：只对规则命中的帖子请模型复核，明确违规才删；拿不准只留记录，不删。
3. 已发评论：同上，只删自家填充号发的，关键词回复和 AI 问答评论不碰。

为什么帖子和评论要多一道模型复核：
敏感规则里有「死亡」「隔离」「打架」「包过」「报警」这类词，
「死亡诗社」「防晒隔离」「姐姐在院子里打架玩」「全都过！包过」都会被误伤。
删帖删评论不可恢复，所以规则只负责粗筛，模型确认违规且置信度足够才动手。
"""
import hashlib, json, sqlite3, time

import activity
import comments
import content_usage
import model_client
import post_retention
import subject_policy

SCOPE = 'content_patrol'
INTERVAL = 8 * 3600

# 原因：发帖环节已经在拦，事后全量重扫既拦不住漏网的，又每天烧掉大部分 token。
# 关掉后仍然保留 _notify_tick，删帖通知和报表不受影响。
PATROL_ENABLED = False
MATERIAL_BATCH = 4000
POST_BATCH = 60
COMMENT_BATCH = 80
JUDGE_BATCH = 8
CONFIDENCE = 0.8
CLEAN_DAYS = 0  # 每轮 8 小时都重新审，不再缓存 clean
CODES = {'politics', 'group', 'escalate', 'campus', 'epidemic', 'conflict', 'academic', 'illegal'}

SYSTEM = '''你是校园社区的内容安全复核员。输入是一批已经发出去或准备使用的帖子/评论，
每条都附带它命中的规则词。规则词只说明「可能有问题」，不是结论。

只有内容本身明确属于下面任一情况，才判 violation=true：
- 涉政涉稳：党组织/政治任务/维稳/封控/游行静坐/批评学校政策等
- 群体事件：联名、集体投诉、罢课、维权群等
- 升级举报：教育局、12345、信访、找媒体、上热搜等
- 校园重大负面：本校或他校的真实冲突、举报投诉、伤亡、霸凌、性骚扰、食品安全、乱收费等
- 疫政医疗：疫情、核酸、封校、隔离政策等公共议题
- 拉踩对立：地域黑、性别对立、学校排名拉踩、彩礼等
- 学术不端：代考、代写论文、卖答案、作弊、包过服务等
- 涉法涉警：报警、拘留、赌博、校园贷等

下列情况必须判 violation=false：
- 影视、书籍、游戏名称或剧情：《死亡诗社》《非自然死亡》
- 日常用品或护肤用语：防晒隔离、隔离霜
- 非校园的私人玩笑、家人日常：姐姐在院子里打架玩
- 正常祝福、口语：全都过！包过、需要帮你报警吗（玩笑）
- 普通情绪表达、没有具体对象和事件的吐槽
- 自述个人过往经历（自己曾遭遇霸凌、退学、复读、家庭矛盾等），但没有点名具体学校、老师、同学，也没有号召举报或扩散
- 单纯讨论彩礼、生育成本、男女分工等社会话题，没有谩骂、攻击具体群体或煽动对立
- 只是出现规则词，但语境正常、没有指向学校/群体/公共事件

删帖删评论不可恢复，所以标准是「明确违规」，不是「话题敏感」。拿不准一律 violation=false。返回 JSON：
{"items":[{"id":"给定id","violation":true或false,"confidence":0到1的小数,"category":"politics/group/escalate/campus/epidemic/conflict/academic/illegal/空字符串","reason":"不超过30字"}]}
逐条覆盖全部给定 id，不要遗漏。'''


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS patrol_findings(
      id INTEGER PRIMARY KEY AUTOINCREMENT,circle TEXT NOT NULL,scope TEXT NOT NULL,
      ref TEXT NOT NULL,content TEXT NOT NULL DEFAULT '',rule TEXT NOT NULL DEFAULT '',
      verdict TEXT NOT NULL DEFAULT '',confidence REAL NOT NULL DEFAULT 0,
      reason TEXT NOT NULL DEFAULT '',action TEXT NOT NULL DEFAULT '',
      state TEXT NOT NULL DEFAULT 'found',created INTEGER NOT NULL,updated INTEGER NOT NULL,
      UNIQUE(circle,scope,ref))""")
    con.execute('CREATE INDEX IF NOT EXISTS patrol_due ON patrol_findings(circle,scope,state,updated)')


def _load(con, circle):
    row = con.execute('SELECT value FROM settings WHERE circle=? AND scope=?', (circle, SCOPE)).fetchone()
    if not row:
        return {}
    try:
        value = json.loads(row[0])
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _save(con, circle, state):
    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',
                (circle, SCOPE, json.dumps(state, ensure_ascii=False)))
    con.commit()


def _finding(con, circle, scope, ref, content, rule, verdict='', confidence=0,
             reason='', action='', state='found', now=None):
    now = int(now or time.time())
    con.execute(
        'INSERT INTO patrol_findings(circle,scope,ref,content,rule,verdict,confidence,reason,action,state,created,updated) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(circle,scope,ref) DO UPDATE SET '
        'content=excluded.content,rule=excluded.rule,verdict=excluded.verdict,confidence=excluded.confidence,'
        'reason=excluded.reason,action=excluded.action,state=excluded.state,updated=excluded.updated',
        (circle, scope, str(ref), str(content or '')[:800], str(rule or '')[:300],
         str(verdict or ''), float(confidence or 0), str(reason or '')[:300],
         str(action or ''), str(state or 'found'), now, now))


def _hit_rule(hit):
    if not hit:
        return ''
    return '%s：%s' % (hit[1], hit[2])


def _cancel_material_jobs(con, circle, source, reason, now):
    """素材被判掉时，把它关联的草稿一起撤掉，并退掉跨校占位。"""
    changed = 0
    rows = con.execute("SELECT id,value FROM posting_queue WHERE circle=? AND state IN ('scheduled','pending_review')", (circle,)).fetchall()
    for job, raw in rows:
        try:
            data = json.loads(raw)
        except Exception:
            continue
        if str(data.get('material_source') or '') != str(source):
            continue
        data['send_detail'] = reason
        data['patrol_filter'] = True
        con.execute("UPDATE posting_queue SET state='cancelled',value=? WHERE circle=? AND id=?",
                    (json.dumps(data, ensure_ascii=False), circle, job))
        try:
            material_store_drop(con, job)
            # 本地取消/删指纹先落库，再去释放共享占位。
            con.commit()
            content_usage.release(job)
        except Exception:
            pass
        changed += 1
    return changed


def material_store_drop(con, job):
    try:
        import material_store
        material_store.drop_fingerprint(con, job)
    except Exception:
        pass


def _material_phase(con, circle, state, now):
    cursor = int(state.get('cursor') or 0)
    rows = con.execute(
        "SELECT m.id,m.source,m.state,s.value FROM material_catalog m "
        "JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
        "WHERE m.circle=? AND m.state IN ('pending','drafted','disputed') AND m.id>? "
        "ORDER BY m.id LIMIT ?", (circle, cursor, MATERIAL_BATCH)).fetchall()
    if not rows:
        return True, state
    for mid, source, mstate, raw in rows:
        cursor = int(mid)
        try:
            value = json.loads(raw)
        except Exception:
            continue
        text = str(value.get('content') or '')
        verdict = subject_policy.assess(con, circle, value, include_time=False, stage='intake')
        if not verdict.get('blocked'):
            continue
        rule = verdict.get('why') or 'content'
        reason = '内容巡查：' + (verdict.get('reason') or '命中内容规则')
        con.execute("UPDATE material_catalog SET state='skipped',reason=?,scheduled=NULL "
                    "WHERE circle=? AND id=? AND state IN ('pending','drafted','disputed')",
                    (reason, circle, mid))
        _cancel_material_jobs(con, circle, source, reason, now)
        _finding(con, circle, 'material', str(mid), text, rule, verdict='rule',
                 confidence=1, reason=reason, action='跳过素材', state='skipped', now=now)
        state['skipped'] = int(state.get('skipped') or 0) + 1
        # 命中一条就落一条；一轮最多 4000 行，攒到最后会长时间占着写锁。
        con.commit()
    state['cursor'] = cursor
    state['scanned'] = int(state.get('scanned') or 0) + len(rows)
    con.commit()
    return len(rows) < MATERIAL_BATCH, state


def _item_key(i):
    return str(i)


def _judge(con, circle, key_path, scope, items):
    """请模型复核。返回 {id: 结论}；密钥不可用或失败时返回空，调用方只记录不删。"""
    try:
        cfg = activity.cfg(con, circle, 'model')
        if not model_client.key_ready(key_path, cfg):
            return {}, '模型密钥不可用'
    except Exception as error:
        return {}, '模型配置不可用：%s' % type(error).__name__
    payload = [{'id': _item_key(i), 'content': str(x.get('content') or '')[:1200],
                'rule': str(x.get('rule') or '')[:200]} for i, x in enumerate(items)]
    try:
        out, meta = model_client.call(con, circle, key_path, SYSTEM,
                                      {'scope': scope, 'items': payload}, max_tokens=3000, business_ref=model_client.task_ref(con,circle,'patrol/0',(scope,items)))
    except Exception as error:
        return {}, ('模型复核失败：%s' % str(error)[:120])
    mapped = {}
    for x in (out.get('items') or []):
        if not isinstance(x, dict):
            continue
        key = str(x.get('id') or '')
        if key:
            mapped[key] = x
    return mapped, ''


def _verdict(raw):
    if not raw:
        return None
    violation = raw.get('violation') is True or str(raw.get('violation') or '').lower() in ('true', '1', 'yes')
    try:
        confidence = float(raw.get('confidence') or 0)
    except (TypeError, ValueError):
        confidence = 0
    if confidence > 1:
        confidence = confidence / 100.0
    category = str(raw.get('category') or '').strip()
    reason = str(raw.get('reason') or '').strip()
    if not violation:
        return {'violation': False, 'confidence': confidence, 'category': category, 'reason': reason}
    if confidence < CONFIDENCE or category not in CODES:
        return {'violation': False, 'confidence': confidence, 'category': category, 'reason': reason,
                'uncertain': True}
    return {'violation': True, 'confidence': confidence, 'category': category, 'reason': reason}


def _catalog_findings(con, circle, key_path, scope, candidates, now):
    import catalog_review
    if not candidates:
        return
    try:
        cfg,key=model_client.effective(con,circle,key_path)
        context = [catalog_review.SYSTEM,catalog_review.rules_for('巡查'),cfg,key.get('source'),
                   catalog_review.school_profile.load(con,circle),catalog_review.school_level.level(con,circle),
                   catalog_review._host_aliases(con,circle),subject_policy._cross_terms()[0]]
        con.execute('''CREATE TABLE IF NOT EXISTS patrol_catalog_clean (
            circle TEXT NOT NULL, scope TEXT NOT NULL, ref TEXT NOT NULL,
            digest TEXT NOT NULL, PRIMARY KEY(circle,scope,ref))''')
        pending=[]
        digests={}
        for row in candidates:
            digest=hashlib.sha256(json.dumps([context,row],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            digests[row['id']]=digest
            hit=con.execute('SELECT digest FROM patrol_catalog_clean WHERE circle=? AND scope=? AND ref=?',
                            (circle,scope,row['id'])).fetchone()
            if not key or not hit or hit[0]!=digest:
                pending.append(row)
        candidates=pending
    except (OSError, ValueError, sqlite3.Error):
        digests={}
    for start in range(0, len(candidates), JUDGE_BATCH):
        batch = candidates[start:start + JUDGE_BATCH]
        try:
            con.commit()
            results = catalog_review.patrol_batch(con, circle, key_path, batch)
        except Exception:
            state_reason = '规则词表巡查暂不可用，待复核'
            for row in batch:
                _finding(con,circle,scope,row['id'],row['text'],'规则词表',reason=state_reason,
                         action='待复核',state='review',now=now)
            continue
        for row in batch:
            reason=results[row['id']]
            if not reason and row['id'] in digests:
                con.execute('INSERT OR REPLACE INTO patrol_catalog_clean VALUES(?,?,?,?)',
                            (circle,scope,row['id'],digests[row['id']]))
            elif reason and row['id'] in digests:
                con.execute('DELETE FROM patrol_catalog_clean WHERE circle=? AND scope=? AND ref=?',
                            (circle,scope,row['id']))
            _finding(con,circle,scope,row['id'],row['text'],reason or '规则词表',
                     verdict='catalog',reason=reason,action='待复核' if reason else '',
                     state='review' if reason else 'clean',now=now)
    con.commit()


def _posts_phase(session, con, circle, key_path, state, now):
    cursor = int(state.get('cursor') or 0)
    rows = con.execute(
        "SELECT rowid,id,actor,kind,value FROM posting_queue "
        "WHERE circle=? AND rowid>? AND state IN ('submitted','verified','unknown') "
        "ORDER BY rowid LIMIT ?", (circle, cursor, POST_BATCH)).fetchall()
    if not rows:
        return True, state
    hits = []
    rule_hits = []
    catalog_candidates = []
    for rowid, job, actor, kind, raw in rows:
        cursor = int(rowid)
        state['scanned'] = int(state.get('scanned') or 0) + 1
        try:
            data = json.loads(raw)
        except Exception:
            continue
        text = str(data.get('content') or '')
        feed = str(data.get('feed_id') or '')
        if not feed or not text:
            continue
        old = con.execute("SELECT state,updated FROM patrol_findings WHERE circle=? AND scope='post' AND ref=?",
                          (circle, str(job))).fetchone()
        if old and (old[0] == 'deleted' or (old[0] == 'clean' and now - int(old[1] or 0) < CLEAN_DAYS * 86400)):
            continue
        _published_at=int(data.get('published_at') or 0)
        _at=_published_at or now
        verdict=subject_policy.assess(con,circle,{'content':text},now=_at)
        rule_reason=verdict.get('reason') if verdict.get('blocked') else ''
        if not rule_reason:
            rule_reason=subject_policy.time_reason(text,_at) or subject_policy.late_time_reason(text,_at)
        if rule_reason:
            # 季节错位/答疑承诺是确定性规则，不再交给模型二次判断。
            rule_hits.append({'job': str(job), 'actor': str(actor or ''), 'kind': kind,
                              'feed': feed, 'content': text, 'rule': rule_reason})
            continue
        hit = subject_policy.sensitive_reason(text)
        if not hit:
            catalog_candidates.append({'id':str(job),'text':text,'date':time.strftime('%Y-%m-%d %H:%M',time.gmtime(_at+28800))})
            continue
        hits.append({'job': str(job), 'actor': str(actor or ''), 'kind': kind,
                     'feed': feed, 'content': text, 'rule': _hit_rule(hit)})

    for item in rule_hits:
        try:
            result = post_retention.remove_for_patrol(
                session, con, circle, item['feed'], item['job'], item['actor'],
                item['kind'], item['rule'], now)
            if result.get('state') == 'deleted':
                _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                         verdict='rule', confidence=1, reason=item['rule'],
                         action='删除帖子（规则命中）', state='deleted', now=now)
                state['deleted_posts'] = int(state.get('deleted_posts') or 0) + 1
            elif result.get('state') == 'missing':
                _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                         verdict='rule', confidence=1, reason='平台回读帖子已不存在',
                         action='无需删除', state='missing', now=now)
            elif result.get('state') == 'protected':
                _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                         verdict='rule', confidence=1, reason=result.get('reason') or '管理员发布的匿名帖，自动保护',
                         action='已保护', state='protected', now=now)
                state['protected'] = int(state.get('protected') or 0) + 1
            else:
                _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                         verdict='rule', confidence=1, reason='删除未确认',
                         action='待下次核实', state='review', now=now)
                state['review'] = int(state.get('review') or 0) + 1
        except Exception as error:
            _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                     verdict='rule', confidence=1, reason='删除失败：%s' % str(error)[:120],
                     action='未删除', state='error', now=now)
            state['errors'] = int(state.get('errors') or 0) + 1
        con.commit()
    if hits:
        judged, why = _judge(con, circle, key_path, 'post', hits)
        for i, item in enumerate(hits):
            verdict = _verdict(judged.get(_item_key(i)))
            if verdict and verdict['violation']:
                try:
                    result = post_retention.remove_for_patrol(
                        session, con, circle, item['feed'], item['job'], item['actor'],
                        item['kind'], verdict['reason'] or item['rule'], now)
                    if result.get('state') == 'deleted':
                        _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                                 verdict='model', confidence=verdict['confidence'],
                                 reason=verdict['reason'] or item['rule'], action='删除帖子',
                                 state='deleted', now=now)
                        state['deleted_posts'] = int(state.get('deleted_posts') or 0) + 1
                    elif result.get('state') == 'missing':
                        _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                                 verdict='model', confidence=verdict['confidence'],
                                 reason='平台回读帖子已不存在', action='无需删除', state='missing', now=now)
                    elif result.get('state') == 'protected':
                        _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                                 verdict='model', confidence=verdict['confidence'],
                                 reason=result.get('reason') or '管理员发布的匿名帖，自动保护',
                                 action='已保护', state='protected', now=now)
                        state['protected'] = int(state.get('protected') or 0) + 1
                    else:
                        _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                                 verdict='model', confidence=verdict['confidence'],
                                 reason='删除未确认', action='待下次核实', state='review', now=now)
                        state['review'] = int(state.get('review') or 0) + 1
                except Exception as error:
                    _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                             verdict='model', confidence=verdict['confidence'],
                             reason='删除失败：%s' % str(error)[:120], action='未删除', state='error', now=now)
                    state['errors'] = int(state.get('errors') or 0) + 1
            else:
                reason = (verdict or {}).get('reason') or why or '规则命中但模型未确认'
                need_review = verdict is None or bool(verdict.get('uncertain'))
                _finding(con, circle, 'post', item['job'], item['content'], item['rule'],
                         verdict='model', confidence=(verdict or {}).get('confidence') or 0,
                         reason=reason, action='保留', state='review' if need_review else 'clean',
                         now=now)
                if need_review:
                    state['review'] = int(state.get('review') or 0) + 1
            con.commit()
    _catalog_findings(con,circle,key_path,'post',catalog_candidates,now)
    state['cursor'] = cursor
    con.commit()
    return len(rows) < POST_BATCH, state


def _qa_comments(con, circle):
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='qa_jobs'").fetchone():
            return set()
        return {str(r[0]) for r in con.execute(
            "SELECT comment_id FROM qa_jobs WHERE circle=? AND COALESCE(comment_id,'')<>''", (circle,))}
    except Exception:
        return set()


def _comments_phase(session, con, circle, key_path, state, now):
    cursor = int(state.get('cursor') or 0)
    rows = con.execute(
        "SELECT rowid,feed_id,actor,content,comment_id,reply_to,job,created FROM comment_sent "
        "WHERE circle=? AND rowid>? AND state='verified' AND COALESCE(comment_id,'')<>'' "
        "AND COALESCE(job,'') NOT LIKE 'keyword:%' AND COALESCE(job,'') NOT LIKE 'qa:%' "
        "ORDER BY rowid LIMIT ?", (circle, cursor, COMMENT_BATCH)).fetchall()
    if not rows:
        return True, state
    qa = _qa_comments(con, circle)
    hits = []
    catalog_candidates = []
    for rowid, feed, actor, content, cid, reply_to, job, created in rows:
        cursor = int(rowid)
        state['scanned'] = int(state.get('scanned') or 0) + 1
        if str(actor or '') == str(session.uid) or str(actor or '') == '__ADMIN__':
            continue
        if str(cid) in qa:
            continue
        text = str(content or '')
        hit = subject_policy.sensitive_reason(text)
        if not text or not feed:
            continue
        old = con.execute("SELECT state,updated FROM patrol_findings WHERE circle=? AND scope='comment' AND ref=?",
                          (circle, str(cid))).fetchone()
        if old and (old[0] == 'deleted' or (old[0] == 'clean' and now - int(old[1] or 0) < CLEAN_DAYS * 86400)):
            continue
        if not hit:
            catalog_candidates.append({'id':str(cid),'text':text,'date':time.strftime('%Y-%m-%d %H:%M',time.gmtime(int(created or now)+28800))})
            continue
        hits.append({'cid': str(cid), 'feed': str(feed), 'reply_to': str(reply_to or ''),
                     'actor': str(actor or ''), 'content': text, 'rule': _hit_rule(hit)})
    if hits:
        judged, why = _judge(con, circle, key_path, 'comment', hits)
        for i, item in enumerate(hits):
            verdict = _verdict(judged.get(_item_key(i)))
            if verdict and verdict['violation']:
                try:
                    result = comments.remove_for_patrol(
                        session, con, circle, item['cid'], item['feed'], item['reply_to'],
                        verdict['reason'] or item['rule'], now)
                    if result.get('removed'):
                        _finding(con, circle, 'comment', item['cid'], item['content'], item['rule'],
                                 verdict='model', confidence=verdict['confidence'],
                                 reason=verdict['reason'] or item['rule'], action='删除评论',
                                 state='deleted', now=now)
                        state['deleted_comments'] = int(state.get('deleted_comments') or 0) + 1
                    else:
                        _finding(con, circle, 'comment', item['cid'], item['content'], item['rule'],
                                 verdict='model', confidence=verdict['confidence'],
                                 reason=result.get('reason') or '删除未确认', action='待下次核实',
                                 state='review', now=now)
                        state['review'] = int(state.get('review') or 0) + 1
                except Exception as error:
                    _finding(con, circle, 'comment', item['cid'], item['content'], item['rule'],
                             verdict='model', confidence=verdict['confidence'],
                             reason='删除失败：%s' % str(error)[:120], action='未删除', state='error', now=now)
                    state['errors'] = int(state.get('errors') or 0) + 1
            else:
                reason = (verdict or {}).get('reason') or why or '规则命中但模型未确认'
                need_review = verdict is None or bool(verdict.get('uncertain'))
                _finding(con, circle, 'comment', item['cid'], item['content'], item['rule'],
                         verdict='model', confidence=(verdict or {}).get('confidence') or 0,
                         reason=reason, action='保留', state='review' if need_review else 'clean',
                         now=now)
                if need_review:
                    state['review'] = int(state.get('review') or 0) + 1
            con.commit()
    _catalog_findings(con,circle,key_path,'comment',catalog_candidates,now)
    state['cursor'] = cursor
    con.commit()
    return len(rows) < COMMENT_BATCH, state


def _notify_tick(con,circle,now):
    try:
        import notify
        notify.scan_findings(con,circle,now)
        notify.report_tick(con,circle,now)
    except Exception:
        pass


_CST_OFFSET = 8 * 3600


def _patrol_slot(now):
    return (now + _CST_OFFSET) // INTERVAL * INTERVAL - _CST_OFFSET


def tick(session, con, circle, key_path, now=None):
    """每 30 秒被后台循环叫一次；北京时间 00:00、08:00、16:00 开新一轮，按阶段断点续跑。"""
    schema(con)
    now = int(now or time.time())
    if not PATROL_ENABLED:
        try:
            _notify_tick(con, circle, now)
        except Exception:
            pass
        return {'state': 'disabled'}
    state = _load(con, circle)
    phase = state.get('phase')
    current_slot = _patrol_slot(now)
    if phase in (None, 'done', ''):
        finished = int(state.get('finished') or 0)
        last_slot = state.get('slot')
        if last_slot is None and finished:
            last_slot = _patrol_slot(finished)
        if last_slot is not None and current_slot <= last_slot:
            _notify_tick(con,circle,now)
            return {'state': 'idle', 'next': last_slot + INTERVAL}
        state = {'phase': 'material', 'cursor': 0, 'started': now, 'slot': current_slot, 'finished': 0,
                 'scanned': 0, 'skipped': 0, 'deleted_posts': 0, 'deleted_comments': 0,
                 'review': 0, 'errors': 0}
        _save(con, circle, state)
        phase = 'material'
    elif state.get('started') and now - int(state.get('started') or 0) > 2 * 86400:
        state = {'phase': 'material', 'cursor': 0, 'started': now, 'slot': current_slot, 'finished': 0,
                 'scanned': 0, 'skipped': 0, 'deleted_posts': 0, 'deleted_comments': 0,
                 'review': 0, 'errors': 0}
        _save(con, circle, state)
        phase = 'material'
    # schema/_save 可能留下写事务；下面的帖子/评论阶段要调平台和模型，先提交。
    con.commit()
    try:
        if phase == 'material':
            done, state = _material_phase(con, circle, state, now)
            if done:
                state['phase'] = 'posts'
                state['cursor'] = 0
        elif phase == 'posts':
            done, state = _posts_phase(session, con, circle, key_path, state, now)
            if done:
                state['phase'] = 'comments'
                state['cursor'] = 0
        elif phase == 'comments':
            done, state = _comments_phase(session, con, circle, key_path, state, now)
            if done:
                state['phase'] = 'done'
                state['finished'] = now
                content_usage.cleanup(now)
                con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                            (circle, 'content_patrol', now, json.dumps(
                                {'action': '内容巡查完成', 'scanned': state.get('scanned', 0),
                                 'skipped': state.get('skipped', 0),
                                 'deleted_posts': state.get('deleted_posts', 0),
                                 'deleted_comments': state.get('deleted_comments', 0),
                                 'review': state.get('review', 0),
                                 'errors': state.get('errors', 0)}, ensure_ascii=False)))
        else:
            state = {'phase': 'material', 'cursor': 0, 'started': now, 'finished': 0}
    except Exception as error:
        state['last_error'] = '%s: %s' % (type(error).__name__, str(error)[:200])
        state['last_error_at'] = now
        _save(con, circle, state)
        raise
    _save(con, circle, state)
    _notify_tick(con,circle,now)
    return {'state': state.get('phase'), 'scanned': state.get('scanned', 0),
            'skipped': state.get('skipped', 0), 'deleted_posts': state.get('deleted_posts', 0),
            'deleted_comments': state.get('deleted_comments', 0),
            'review': state.get('review', 0), 'errors': state.get('errors', 0),
            'finished': bool(state.get('finished'))}
