"""自动切换人设：到周期就把这个填充号的历史帖删干净，再换头像和昵称。

和旧的 post_retention 的区别：
- days 是「切换周期」（多久换一次人设），不是「帖子保留几天」
- 删的是这个号在 posting_queue 里全部已发帖，不是只删到期那批
- 删完才换人设；有删不掉的会累计轮数，超过上限标 stuck 等人处理
- 只在发帖周期结束后到次日发帖开始前执行（默认 00:00–06:00）
"""
import filler_pause as fp
import datetime
import json
import random
import secrets
import threading
import time
from zoneinfo import ZoneInfo

import activity
import monitor_feed
import actor_preferences
import anonymous_identity
import avatar_batch as av
import nickname_batch as nk
import post_retention as pr
import post_schedule

TZ = ZoneInfo('Asia/Shanghai')
SCOPE = 'auto_identity'
LOCK = threading.Lock()
MIN_DAYS, MAX_DAYS = 0, 7
BATCH = 25          # 每轮最多删多少条
BUDGET = 40         # 每轮最多花多少秒
FEED_SNAPSHOTS = {}
PLAN_SCOPE = 'auto_identity_cycle_plan'
FEED_RETRY_LIMIT = 3
FEED_RETRY_DELAY = 900
FEED_RECHECK_DELAY = 7 * 86400


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS auto_identity_state(
      circle TEXT, actor TEXT, last_switch INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
      phase TEXT DEFAULT '', total INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0,
      failed INTEGER DEFAULT 0, rounds INTEGER DEFAULT 0, last_error TEXT DEFAULT '',
      retry_at INTEGER DEFAULT 0, updated INTEGER, PRIMARY KEY(circle, actor))""")
    con.execute("""CREATE TABLE IF NOT EXISTS auto_identity_done(
      circle TEXT, feed TEXT, at INTEGER, PRIMARY KEY(circle, feed))""")
    con.execute("""CREATE TABLE IF NOT EXISTS auto_identity_feed_retry(
      circle TEXT NOT NULL, actor TEXT NOT NULL, feed TEXT NOT NULL,
      attempts INTEGER NOT NULL, next_at INTEGER NOT NULL,
      verify_only INTEGER NOT NULL, deferred INTEGER NOT NULL,
      code TEXT NOT NULL, detail TEXT NOT NULL, updated INTEGER NOT NULL,
      PRIMARY KEY(circle,actor,feed))""")
    columns = {row[1] for row in con.execute('PRAGMA table_info(auto_identity_state)')}
    if 'retry_at' not in columns:
        con.execute('ALTER TABLE auto_identity_state ADD COLUMN retry_at INTEGER DEFAULT 0')
    for name, decl in (('retry_count', 'INTEGER DEFAULT 0'), ('retry_kind', "TEXT DEFAULT ''"),
                       ('partial_step', "TEXT DEFAULT ''")):
        if name not in columns:
            con.execute('ALTER TABLE auto_identity_state ADD COLUMN %s %s' % (name, decl))
    con.execute("""CREATE TABLE IF NOT EXISTS auto_identity_log(
      circle TEXT, actor TEXT, at INTEGER, name TEXT DEFAULT '', total INTEGER DEFAULT 0,
      deleted INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, result TEXT DEFAULT '',
      reason TEXT DEFAULT '', PRIMARY KEY(circle, actor, at))""")


def config(con, circle):
    value = activity.cfg(con, circle, SCOPE)
    days = value.get('days', 0)
    if isinstance(days, bool) or not isinstance(days, int) or not MIN_DAYS <= days <= MAX_DAYS:
        days = 0
    return {'enabled': value.get('enabled', True) is True, 'days': days}


def window(con, circle, now=None):
    """执行窗口 = 最近一次发帖周期结束 → 次日发帖开始前。返回 (起点, 终点) 时间戳。"""
    now = int(time.time() if now is None else now)
    start_minute, end_minute = post_schedule.get_normal_window()
    dt = datetime.datetime.fromtimestamp(now, TZ)
    end = datetime.datetime.combine(dt.date(), datetime.time(end_minute // 60 % 24, end_minute % 60), TZ)
    if end > dt:
        end -= datetime.timedelta(days=1)
    begin = int(end.timestamp())
    length = ((start_minute - end_minute) % 1440) or 60
    return begin, begin + length * 60


def next_due(con, circle, now, days):
    """下一次切换落在下一个发帖窗口开始，不把周期时间落在白天。"""
    begin, end = window(con, circle, now)
    start = begin if now < begin else begin + 86400
    if days > 1:
        start += (days - 1) * 86400
    return int(start)


def actors(session, con, circle):
    """本圈填充号，排除管理员和勾了长期人设的号。"""
    try:
        users = anonymous_identity.users(session, circle)
    except Exception:
        return []
    protected = actor_preferences.long_term(con, circle)
    out = []
    for user in users:
        uid = str(user.get('userId') or '')
        if not uid.isdigit() or uid == str(session.uid) or uid in protected:
            continue
        out.append((uid, str(user.get('userName') or '')))
    return out


def switch_window(now=None):
    return 1 <= datetime.datetime.fromtimestamp(time.time() if now is None else now, TZ).hour < 5


def switch_day(now):
    return int(datetime.datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def active_actor(session, con, circle, actor):
    if actor == str(session.uid) or actor in actor_preferences.long_term(con, circle):
        return False
    return any(str(user.get('userId') or '') == actor
               for user in anonymous_identity.users(session, circle))


def cycle_plan(con, circle, names, cycle):
    actor_preferences.schema(con)
    plan = activity.cfg(con, circle, PLAN_SCOPE)
    if plan.get('cycle') == cycle:
        return plan.get('actors', {})
    genders = dict(con.execute("SELECT identity,gender FROM actor_genders WHERE circle=?", (circle,)))
    selected = {}
    rng = random.SystemRandom()
    for gender, replacement in (('男', '女'), ('女', '男')):
        group = [actor for actor in names if genders.get(actor) == gender]
        for actor in rng.sample(group, min(10, len(group))):
            selected[actor] = replacement
    con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                (circle, PLAN_SCOPE, json.dumps({'cycle': cycle, 'actors': selected}, ensure_ascii=False)))
    con.commit()
    return selected


def published_before_cycle(con, circle, actor, cutoff):
    result = set()
    for raw, state in con.execute(
        "SELECT value,state FROM posting_queue WHERE circle=? AND actor=? "
        "AND kind IN ('normal','anonymous') AND state IN ('submitted','verified','unknown','submitting')",
        (circle, actor),
    ):
        value = json.loads(raw)
        stamp = int(value.get('published_at') or value.get('scheduled_at') or 0)
        if stamp and stamp >= cutoff:
            continue
        if not str(value.get('feed_id') or '').isdigit():
            raise ValueError('旧发布记录无法核实帖子编号')
        result.add(str(value['feed_id']))
    return result


def platform_history(session, circle, cycle):
    key = (str(circle), cycle)
    if key not in FEED_SNAPSHOTS:
        records = {}
        for post in monitor_feed.posts_since(session, circle, 0):
            if post['created_ms'] < cycle * 1000:
                records.setdefault(str(post.get('author_id') or ''), set()).add(str(post['id']))
        FEED_SNAPSHOTS.clear()
        FEED_SNAPSHOTS[key] = records
    return FEED_SNAPSHOTS[key]


def feeds(con, circle, actor):
    """这个号还没删过的帖子；普通帖和匿名帖都算，删干净再切人设。"""
    done = {row[0] for row in con.execute("SELECT feed FROM auto_identity_done WHERE circle=?", (circle,))}
    out = []
    for raw, in con.execute("SELECT value FROM posting_queue WHERE circle=? AND actor=? AND kind IN ('normal','anonymous') AND state IN ('submitted','verified','unknown','submitting')", (circle, actor)):
        try:
            value = json.loads(raw)
        except Exception:
            continue
        feed = str(value.get('feed_id') or '')
        if feed.isdigit() and feed not in done:
            out.append(feed)
    return sorted(set(out))


class FeedBlocked(ValueError):
    def __init__(self, code, detail, *, verify_only=False):
        super().__init__(detail)
        self.code = code
        self.verify_only = verify_only


def drop(session, circle, feed, actor=None, *, from_queue=False, verify_only=False, before_delete=None):
    """删一条并回读确认。返回 deleted / gone。"""
    if actor is not None and str(actor)==str(session.uid):
        raise FeedBlocked('admin_protected', '管理员账号受保护，未删除')
    before = pr.detail(session, feed)
    if before.get('_missing') or pr.gone(before):
        return 'gone'
    if verify_only:
        raise FeedBlocked('delete_unconfirmed', '删除后仅回读，平台仍显示旧帖', verify_only=True)
    owner = str((before.get('circle') or {}).get('circleId') or before.get('circleId') or '')
    same_actor = bool(actor and str(before.get('userId') or '') == str(actor))
    # 部分帖子详情不返回圈子字段。仅在本圈发布记录与平台作者都吻合时补证。
    if owner != str(circle) and (owner or not (from_queue and same_actor)):
        raise FeedBlocked('other_circle' if owner else 'ownership_missing', '无法确认帖子属于本圈，未删除')
    if actor and not same_actor and not (from_queue and before.get('anonymous') is True):
        raise FeedBlocked('actor_unverified', '无法确认帖子属于该填充账号，未删除')
    if before_delete:
        before_delete()
    try:
        response = session.core(pr.DELETE, {'circle_id': str(circle), 'feed_id': str(feed)}, post=True)
    except Exception as error:
        raise FeedBlocked('delete_transport_unknown', '删除提交结果不明：'+type(error).__name__, verify_only=True) from error
    status = response.get('status') if isinstance(response, dict) else None
    if status == 301003:
        return 'gone'
    if status not in (None, 100000):
        raise FeedBlocked('delete_rejected', '平台删除未接受，状态 %s' % status)
    try:
        after = pr.detail(session, feed)
    except Exception as error:
        raise FeedBlocked('delete_readback_error', '删除后回读失败：'+str(error)[:120], verify_only=True) from error
    if after.get('_missing') or pr.gone(after):
        return 'deleted'
    raise FeedBlocked('delete_unconfirmed', '平台删除状态 %s，回读未确认' % status, verify_only=True)


def record_feed_failure(con,circle,actor,feed,now,error,prior=None):
    attempts = (prior[0] if prior else 0) + 1
    verify_only = bool((prior and prior[2]) or getattr(error,'verify_only',False))
    code = getattr(error,'code','readback_error')
    detail = str(error)[:200]
    deferred = attempts >= FEED_RETRY_LIMIT
    if prior and prior[3]:
        deferred = True
    next_at = now + (FEED_RECHECK_DELAY if deferred else FEED_RETRY_DELAY)
    con.execute("""INSERT OR REPLACE INTO auto_identity_feed_retry
        (circle,actor,feed,attempts,next_at,verify_only,deferred,code,detail,updated)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (circle,actor,feed,attempts,next_at,int(verify_only),int(deferred),code,detail,now))
    if deferred and not (prior and prior[3]):
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',now,json.dumps(
            {'action':'切换人设旧帖隔离待复核','actor':actor,'feed_id':feed,'code':code,'reason':detail,
             'attempts':attempts,'next_at':next_at},ensure_ascii=False)))
    return next_at


def feed_work(con,circle,actor,feeds,now):
    entries = {r[0]:r[1:] for r in con.execute(
        'SELECT feed,attempts,next_at,verify_only,deferred FROM auto_identity_feed_retry WHERE circle=? AND actor=?',
        (circle,actor))}
    eligible=[]; waiting=[]
    for feed in feeds:
        entry = entries.get(feed)
        if not entry or entry[1]<=now:
            eligible.append((feed,entry))
        elif not entry[3]:
            waiting.append(entry[1])
    return eligible,waiting



def mark_done(con, circle, feed, now):
    con.execute("INSERT OR IGNORE INTO auto_identity_done(circle,feed,at) VALUES(?,?,?)", (circle, feed, now))


def log(con, circle, actor, name, now, total, deleted, failed, result, reason):
    con.execute(
        "INSERT OR REPLACE INTO auto_identity_log(circle,actor,at,name,total,deleted,failed,result,reason) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (circle, actor, now, name, total, deleted, failed, result, reason[:240]))
    con.execute(
        "INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
        (circle, 'configuration', now, json.dumps(
            {'action': '自动切换人设', 'actor': actor, 'result': result, 'reason': reason[:240],
             'deleted': deleted, 'failed': failed}, ensure_ascii=False)))




def _day_key(now):
    return datetime.datetime.fromtimestamp(int(now), TZ).date().isoformat()


def _next_midnight(now):
    day = datetime.datetime.fromtimestamp(int(now), TZ).date() + datetime.timedelta(days=1)
    return int(datetime.datetime.combine(day, datetime.time.min, TZ).timestamp())


def _period(days):
    return 86400 if int(days or 0) <= 0 else int(days) * 86400


def _cycle_retry(con, circle, actor, now, last_switch, days):
    base = int(last_switch or 0) + _period(days)
    if base <= int(now):
        base = next_due(con, circle, int(now), days)
    return int(base)


def _nick_snapshot(con, circle, actor, now):
    day = _day_key(now)
    out = {'state': '', 'detail': '', 'used': False, 'success': False}
    try:
        row = con.execute('SELECT state,detail FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=?',
                          (circle, str(actor), day)).fetchone()
        if row:
            out['state'] = str(row[0] or '')
            out['detail'] = str(row[1] or '')
            out['used'] = out['state'] in ('verified', 'applying', 'unknown')
            out['success'] = out['state'] == 'verified'
    except Exception:
        pass
    try:
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
            row = con.execute("SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field='nickname'",
                              (circle, str(actor), day)).fetchone()
            if row:
                st = str(row[0] or '')
                out['used'] = out['used'] or st in ('verified', 'pending', 'applying', 'unknown')
                out['success'] = out['success'] or st == 'verified'
    except Exception:
        pass
    return out


def _avatar_snapshot(con, circle, actor, now):
    day = _day_key(now)
    out = {'state': '', 'detail': '', 'used': False, 'success': False}
    try:
        row = con.execute('SELECT state,detail FROM avatar_batch_attempts WHERE circle=? AND actor=? AND day=?',
                          (circle, str(actor), day)).fetchone()
        if row:
            out['state'] = str(row[0] or '')
            out['detail'] = str(row[1] or '')
            out['used'] = out['state'] in ('verified', 'applying', 'unknown')
            out['success'] = out['state'] == 'verified'
    except Exception:
        pass
    try:
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='profile_custom_attempts'").fetchone():
            row = con.execute("SELECT state FROM profile_custom_attempts WHERE circle=? AND actor=? AND day=? AND field='avatar'",
                              (circle, str(actor), day)).fetchone()
            if row:
                st = str(row[0] or '')
                out['used'] = out['used'] or st in ('verified', 'pending', 'applying', 'unknown')
                out['success'] = out['success'] or st == 'verified'
    except Exception:
        pass
    # Older avatar batches recorded success as an event only.
    try:
        start = int(datetime.datetime.combine(
            datetime.datetime.fromtimestamp(int(now), TZ).date(), datetime.time.min, TZ).timestamp())
        for raw, in con.execute("SELECT detail FROM events WHERE circle=? AND category='configuration' AND at>=? AND json_valid(detail)",
                                (circle, start)):
            d = json.loads(raw)
            if (isinstance(d, dict) and d.get('action') == '更换头像'
                    and str(d.get('actor') or d.get('actor_id') or '') == str(actor)
                    and d.get('result') == '完成'):
                out['used'] = True
                out['success'] = True
    except Exception:
        pass
    return out


def _auto_attempts(con, circle, actor, now):
    try:
        return int(nk.auto_attempt_history(con, circle, str(actor), _day_key(now))[0] or 0)
    except Exception:
        return 0


def _partial_step(con, circle, actor, now):
    nick = _nick_snapshot(con, circle, actor, now)
    avatar = _avatar_snapshot(con, circle, actor, now)
    if nick['success'] and not avatar['success']:
        return 'nickname_done'
    if avatar['success'] and not nick['success']:
        return 'avatar_done'
    if nick['used'] and not nick['success']:
        return 'nickname_pending'
    if avatar['used'] and not avatar['success']:
        return 'avatar_pending'
    return ''


def _result_kind(reason):
    text = str(reason or '')
    if any(x in text for x in ('本周期', '下个周期', '周期上限', '周期内')):
        return 'cycle'
    if any(x in text for x in ('今日', '明天', '次日', '当天')):
        return 'daily'
    if any(x in text for x in ('头像池为空', '没有可用', '没有可用的不重复头像')):
        return 'cycle'
    return 'temporary'


def _retry_plan(kind, con, circle, actor, now, count, last_switch, days):
    if kind == 'daily':
        return _next_midnight(now), 0, 'daily'
    if kind == 'cycle':
        return _cycle_retry(con, circle, actor, now, last_switch, days), 0, 'cycle'
    n = int(count or 0) + 1
    if n >= 4:
        return _next_midnight(now), n, 'daily'
    return int(now) + min(6 * 3600, 900 * (2 ** (n - 1))), n, 'temporary'


def _set_retry(con, circle, actor, now, kind, reason, last_switch, days, count, partial_step=''):
    at, new_count, new_kind = _retry_plan(kind, con, circle, actor, now, count, last_switch, days)
    if not partial_step:
        partial_step = _partial_step(con, circle, actor, now)
    con.execute("""UPDATE auto_identity_state SET phase='switching',retry_at=?,retry_count=?,retry_kind=?,
        partial_step=?,last_error=?,updated=? WHERE circle=? AND actor=?""",
                (at, new_count, new_kind, partial_step, str(reason or '')[:240], int(now), circle, str(actor)))
    return at, new_kind, new_count


def _finish(con, circle, actor, now, days, plan_value):
    con.execute('INSERT OR REPLACE INTO actor_genders VALUES (?,?,?)', (circle, str(actor), plan_value))
    try:
        import persona_lock
        persona_lock.reset(con, circle, str(actor), now)
    except Exception:
        import errlog
        errlog.note('切换人设后重置渐进锚点失败', str(actor))
    con.execute("""UPDATE auto_identity_state SET last_switch=?,due=?,phase='done',retry_at=0,
        retry_count=0,retry_kind='',partial_step='',last_error='',updated=? WHERE circle=? AND actor=?""",
                (int(now), next_due(con, circle, int(now), days), int(now), circle, str(actor)))


def _preflight(con, circle, actor, now, phase, last_switch, days, retry_count, retry_kind, partial_step):
    nick = _nick_snapshot(con, circle, actor, now)
    avatar = _avatar_snapshot(con, circle, actor, now)
    attempts = _auto_attempts(con, circle, actor, now)
    if nick['success'] and avatar['success']:
        return {'action': 'done'}
    if nick['success']:
        if avatar['used'] and not avatar['success']:
            return {'action': 'defer', 'kind': 'temporary', 'reason': '头像待核对，不重复提交',
                    'partial_step': 'nickname_done'}
        return {'action': 'switching', 'partial_step': 'nickname_done'}
    if nick['state'] in ('applying', 'unknown'):
        return {'action': 'defer', 'kind': 'temporary', 'reason': '昵称结果待核对，不重复提交',
                'partial_step': 'nickname_pending'}
    if '本周期' in nick['detail'] or '下个周期' in nick['detail']:
        return {'action': 'defer', 'kind': 'cycle', 'reason': nick['detail'],
                'partial_step': 'nickname_pending'}
    if attempts >= nk.AUTO_DAILY_ATTEMPTS:
        return {'action': 'defer', 'kind': 'daily', 'reason': '今日自动改名已达上限，明天再试',
                'partial_step': 'nickname_pending'}
    if nick['used'] and not nick['success']:
        return {'action': 'defer', 'kind': 'temporary', 'reason': '昵称尚未完成',
                'partial_step': 'nickname_pending'}
    if avatar['used'] and not avatar['success']:
        return {'action': 'defer', 'kind': 'temporary', 'reason': '头像待核对，不重复提交',
                'partial_step': 'avatar_pending'}
    if avatar['success'] and not nick['success']:
        return {'action': 'switching', 'partial_step': 'avatar_done'}
    if phase == 'switching' or partial_step or retry_kind:
        return {'action': 'switching'}
    return {'action': 'proceed'}


def switch(session, con, circle, actor, check, now):
    """删完之后的换人设。昵称成功头像失败时只补头像，不重复改名/删帖。"""
    nick = _nick_snapshot(con, circle, actor, now)
    avatar = _avatar_snapshot(con, circle, actor, now)
    nick_used, nick_success = nick['used'], nick['success']
    avatar_used, avatar_success = avatar['used'], avatar['success']
    if nick_success and avatar_success:
        return 'ok', '昵称和头像都已更换'
    if nick_used and not nick_success:
        return 'partial', '昵称待核对，未更换头像'
    if avatar_used and not avatar_success:
        return 'partial', '头像待核对，不重复提交'
    if not check() or actor == str(session.uid) or actor in actor_preferences.long_term(con, circle):
        return 'skipped', '授权或账号状态已变化'
    users = anonymous_identity.users(session, circle)
    current = next((u for u in users if str(u.get('userId')) == str(actor)), None)
    if current is None:
        return 'skipped', '不属于本圈填充账号'
    before_name = str(current.get('userName') or '')
    before_avatar = str(current.get('avatar') or '')
    images = av.pool() if not avatar_used else {}
    if not avatar_used and not images:
        return 'failed', '头像池为空，无法更换头像'
    codes = av.available_codes(con, circle, users, actor, images) if not avatar_used else []
    if not avatar_used and not codes:
        return 'failed', '本圈没有可用的不重复头像'
    code = random.choice(codes) if not avatar_used else ''
    existing = {str(u.get('userName') or '') for u in users}
    try:
        recent = [row[0] for row in con.execute(
            "SELECT name FROM auto_identity_log WHERE circle=? AND name<>'' ORDER BY at DESC LIMIT 80",
            (circle,)) if row[0]]
    except Exception:
        recent = []
    proposed = nk.name(existing, avoid=[*existing, *recent]) if not nick_used else ''
    plan = {'id': 'auto' + secrets.token_hex(6), 'day': av.day(), 'admin': str(session.uid),
            'created': int(time.time()), 'state': 'started'}
    if not avatar_used:
        con.execute(
            "INSERT OR REPLACE INTO avatar_batch_attempts(circle,actor,day,plan,code,before,state,attempted,updated) "
            "VALUES(?,?,?,?,?,?,'queued',0,?)",
            (circle, actor, plan['day'], plan['id'], code, before_avatar, now))
    if not nick_used:
        con.execute(
            "INSERT OR REPLACE INTO nickname_batch_attempts(circle,actor,day,plan,before,proposed,state,attempted,updated) "
            "VALUES(?,?,?,?,?,?,'queued',0,?)",
            (circle, actor, plan['day'], plan['id'], before_name, proposed, now))
    con.commit()
    nickname_item = {'actor': actor, 'proposed': proposed, 'before': before_name}
    avatar_item = {'actor': actor, 'code': code, 'before': before_avatar}
    if not nick_used:
        try:
            nk.apply_one(session, con, circle, plan, nickname_item, check)
        except Exception as error:
            return 'failed', '昵称提交异常：%s' % str(error)[:120]
        row = con.execute(
            "SELECT state,detail FROM nickname_batch_attempts WHERE circle=? AND actor=? AND day=? AND plan=?",
            (circle, actor, plan['day'], plan['id'])).fetchone()
        state = row[0] if row else 'unknown'
        detail = (row[1] if row else '') or ''
        if state != 'verified':
            if not avatar_used:
                av.record(con, circle, plan, avatar_item, 'skipped', '昵称未完成，未更换头像')
                con.commit()
            return 'partial', '昵称未完成（%s）%s' % (state, detail[:80])
    if avatar_success:
        return 'ok', '昵称已更换（头像今日已换过）' if not nick_used else '昵称和头像都已更换'
    try:
        av.apply_one(session, con, circle, plan, avatar_item, check)
    except Exception as error:
        return 'partial', '头像提交异常：%s' % str(error)[:120]
    row = con.execute(
        "SELECT state,detail FROM avatar_batch_attempts WHERE circle=? AND actor=? AND day=? AND plan=?",
        (circle, actor, plan['day'], plan['id'])).fetchone()
    state = row[0] if row else 'unknown'
    if state == 'verified':
        return 'ok', '昵称和头像都已更换' if not nick_used else '头像已更换（昵称今日已换过）'
    return 'partial', '头像未完成（%s）' % state


def tick(session, con, circle, now=None, check=None):
    if fp.PAUSED:return {'state':'paused'}
    """每轮处理一个账号；退避账号由 retry_at 排除，后续账号继续。"""
    now = int(time.time() if now is None else now)
    cfg = config(con, circle)
    if not cfg.get('enabled'):
        return {'skipped': 'off'}
    if not switch_window(now):
        return {'skipped': 'window'}
    if not LOCK.acquire(blocking=False):
        return {'busy': True}
    try:
        schema(con)
        con.commit()
        days = int(cfg.get('days', 0))
        period = 86400 if days <= 0 else days * 86400
        for _actor, _last in con.execute(
                "SELECT actor,last_switch FROM auto_identity_state WHERE circle=? AND phase='done'", (circle,)).fetchall():
            if int(_last or 0) > 0:
                con.execute("UPDATE auto_identity_state SET due=? WHERE circle=? AND actor=?",
                            (next_due(con, circle, int(_last), days), circle, _actor))
        con.execute("UPDATE auto_identity_state SET phase='' WHERE circle=? AND phase='done' AND due<=?",
                    (circle, now))
        con.execute("UPDATE auto_identity_state SET phase='',last_error='' "
                    "WHERE circle=? AND phase='stuck' AND updated<=?", (circle, now - 86400))
        con.commit()
        people = actors(session, con, circle)
        if not people:
            return {'skipped': 'no-actor'}
        names = dict(people)
        cutoff = switch_day(now)
        plan = cycle_plan(con, circle, names, cutoff)
        eligible_ids = sorted(set(names) & set(plan))
        if not eligible_ids:
            return {'skipped': 'no-eligible-actor'}
        marks = ','.join('?' for _ in eligible_ids)
        for uid in names:
            con.execute(
                "INSERT OR IGNORE INTO auto_identity_state(circle,actor,last_switch,due,phase,updated) "
                "VALUES(?,?,0,0,'',?)", (circle, uid, now))
        con.commit()
        row = con.execute(
            "SELECT actor,last_switch,due,phase,total,deleted,failed,rounds,retry_count,retry_kind,partial_step "
            "FROM auto_identity_state WHERE circle=? AND actor IN (%s) AND phase NOT IN ('done','stuck') "
            "AND retry_at<=? ORDER BY due,actor LIMIT 1" % marks, (circle, *eligible_ids, now)).fetchone()
        if not row:
            return {'deleted': 0}
        actor, last_switch, due, phase, total, deleted, failed, rounds, retry_count, retry_kind, partial_step = row
        actor = str(actor)
        if check is None or not check() or not active_actor(session, con, circle, actor):
            return {'skipped': 'protected'}
        if phase == '':
            if last_switch and now < int(last_switch) + period:
                con.execute("UPDATE auto_identity_state SET due=?,updated=? WHERE circle=? AND actor=?",
                            (int(last_switch) + period, now, circle, actor))
                con.commit()
                return {'deleted': 0, 'waiting': actor}

        pre = _preflight(con, circle, actor, now, phase, last_switch, days,
                         retry_count, retry_kind, partial_step)
        if pre['action'] == 'done':
            _finish(con, circle, actor, now, days, plan.get(actor, ''))
            log(con, circle, actor, names.get(actor, ''), now, int(total or 0), int(deleted or 0),
                int(failed or 0), 'ok', '昵称和头像已完成，状态确认')
            con.commit()
            return {'switch': 'ok', 'reason': '昵称和头像已完成', 'actor': actor}
        if pre['action'] == 'defer':
            _set_retry(con, circle, actor, now, pre.get('kind', 'temporary'), pre.get('reason', ''),
                       last_switch, days, int(retry_count or 0), pre.get('partial_step', ''))
            con.commit()
            return {'switch': 'deferred', 'reason': pre.get('reason', ''), 'actor': actor}
        skip_delete = pre['action'] == 'switching' or phase == 'switching'
        if skip_delete and phase != 'switching':
            con.execute("UPDATE auto_identity_state SET phase='switching',updated=? WHERE circle=? AND actor=?",
                        (now, circle, actor))
            con.commit()
            phase = 'switching'
        if phase == '':
            con.execute("UPDATE auto_identity_state SET phase='deleting',total=0,deleted=0,failed=0,rounds=0,retry_at=0,updated=? "
                        "WHERE circle=? AND actor=?", (now, circle, actor))
            con.commit()
            phase = 'deleting'

        if not skip_delete:
            try:
                queue_feeds = published_before_cycle(con, circle, actor, cutoff)
                visible = platform_history(session, circle, cutoff).get(actor, set())
                confirmed = {str(row[0]) for row in con.execute(
                    "SELECT feed FROM auto_identity_done WHERE circle=?", (circle,))}
                protected = pr.protected_anonymous_feeds(con, circle, session.uid)
                todo = sorted(feed for feed in (queue_feeds | visible) - confirmed - protected if feed.isdigit())
            except Exception as error:
                con.execute("UPDATE auto_identity_state SET retry_at=?,last_error=? WHERE circle=? AND actor=?",
                            (now + 900, str(error)[:160], circle, actor))
                con.commit()
                return {'skipped': 'history-unverified', 'actor': actor}
            eligible, waiting = feed_work(con, circle, actor, todo, now)
            if waiting and not eligible:
                con.execute("UPDATE auto_identity_state SET phase='deleting',retry_at=? WHERE circle=? AND actor=?",
                            (min(waiting), circle, actor))
                con.commit()
                return {'waiting': actor, 'reason': '旧帖待回读'}
            todo = [feed for feed, _ in eligible]
            if phase == 'deleting':
                if not todo:
                    con.execute("UPDATE auto_identity_state SET phase='switching',updated=? WHERE circle=? AND actor=?",
                                (now, circle, actor))
                    con.commit()
                    phase = 'switching'
                else:
                    if int(rounds or 0) == 0 and int(total or 0) != len(todo):
                        con.execute("UPDATE auto_identity_state SET total=? WHERE circle=? AND actor=?",
                                    (len(todo), circle, actor))
                        con.commit()
                        total = len(todo)
                    deleted_now = 0
                    failed_now = 0
                    last_error = ''
                    started = time.monotonic()
                    for feed, prior in eligible:
                        if deleted_now + failed_now >= BATCH or time.monotonic() - started > BUDGET:
                            break
                        try:
                            if not switch_window() or not check() or not active_actor(session, con, circle, actor):
                                return {'skipped': 'protected'}

                            def reserve_delete():
                                con.execute("""INSERT OR REPLACE INTO auto_identity_feed_retry
                                  (circle,actor,feed,attempts,next_at,verify_only,deferred,code,detail,updated)
                                  VALUES(?,?,?,?,?,1,?,'delete_in_flight','已登记删除请求，待回读',?)""",
                                  (circle, actor, feed, prior[0] if prior else 0, now + FEED_RETRY_DELAY,
                                   prior[3] if prior else 0, now))
                                con.commit()
                            drop(session, circle, feed, actor, from_queue=feed in queue_feeds,
                                 verify_only=bool(prior and prior[2]), before_delete=reserve_delete)
                            mark_done(con, circle, feed, now)
                            con.execute('DELETE FROM auto_identity_feed_retry WHERE circle=? AND actor=? AND feed=?',
                                        (circle, actor, feed))
                            deleted_now += 1
                            con.commit()
                        except Exception as error:
                            failed_now += 1
                            last_error = str(error)[:160]
                            record_feed_failure(con, circle, actor, feed, now, error, prior)
                            con.commit()
                    con.commit()
                    con.execute(
                        "UPDATE auto_identity_state SET deleted=deleted+?,failed=?,last_error=?,rounds=rounds+1,updated=? "
                        "WHERE circle=? AND actor=?",
                        (deleted_now, failed_now, last_error, now, circle, actor))
                    con.commit()
                    return {'deleted': deleted_now, 'failed': failed_now, 'actor': actor}

        if phase == 'switching':
            if check is None:
                return {'skipped': 'no-check'}

            def still_allowed():
                return switch_window() and check() and active_actor(session, con, circle, actor)

            if not still_allowed():
                return {'skipped': 'protected'}
            result, reason = switch(session, con, circle, actor, still_allowed, now)
            row = con.execute("SELECT total,deleted,failed FROM auto_identity_state WHERE circle=? AND actor=?",
                              (circle, actor)).fetchone()
            total, deleted, failed = (row or (0, 0, 0))
            if result == 'ok':
                _finish(con, circle, actor, now, days, plan.get(actor, ''))
            elif result == 'skipped' and any(x in reason for x in ('授权', '长期', '不属于')):
                con.execute("UPDATE auto_identity_state SET phase='',retry_at=0,retry_count=0,retry_kind='',partial_step='',last_error=?,updated=? WHERE circle=? AND actor=?",
                            (reason[:240], now, circle, actor))
            else:
                _set_retry(con, circle, actor, now, _result_kind(reason), reason, last_switch, days,
                           int(retry_count or 0))
            log(con, circle, actor, names.get(actor, ''), now, int(total or 0), int(deleted or 0),
                int(failed or 0), result, reason)
            con.commit()
            return {'switch': result, 'reason': reason, 'actor': actor}
        return {'deleted': 0}
    finally:
        LOCK.release()


def reset(con, circle):
    """开关关掉或周期改了，把没跑完的状态清掉，下次重新算。"""
    con.execute("UPDATE auto_identity_state SET phase='',rounds=0,failed=0,last_error='',retry_at=0,retry_count=0,retry_kind='',partial_step='',updated=? WHERE circle=? AND phase NOT IN ('done')",
                (int(time.time()), circle))


def handle(con, circle, body):
    schema(con)
    action = body.get('action', 'list')
    if action == 'save':
        enabled = body.get('enabled')
        days = body.get('days')
        if not isinstance(enabled, bool) or isinstance(days, bool) or not isinstance(days, int) \
                or not MIN_DAYS <= days <= MAX_DAYS:
            raise ValueError('切换周期须为 0～7 天的整数')
        con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                    (circle, SCOPE, json.dumps({'enabled': enabled, 'days': days}, ensure_ascii=False)))
        con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
                    (circle, 'configuration', int(time.time()), json.dumps(
                        {'action': '保存自动切换人设设置', 'enabled': enabled, 'days': days}, ensure_ascii=False)))
        reset(con, circle)
    elif action == 'retry':
        actor = str(body.get('actor') or '')
        con.execute("UPDATE auto_identity_state SET phase='',rounds=0,failed=0,last_error='',retry_at=0,retry_count=0,retry_kind='',partial_step='',updated=? "
                    "WHERE circle=? AND actor=?", (int(time.time()), circle, actor))
    elif action != 'list':
        raise ValueError('操作无效')
    cfg = config(con, circle)
    begin, end = window(con, circle)
    rows = []
    for row in con.execute(
            "SELECT actor,last_switch,due,phase,total,deleted,failed,rounds,last_error FROM auto_identity_state "
            "WHERE circle=? ORDER BY updated DESC LIMIT 60", (circle,)):
        rows.append(dict(zip(['actor', 'last_switch', 'due', 'phase', 'total', 'deleted', 'failed',
                              'rounds', 'last_error'], row)))
    logs = []
    for row in con.execute(
            "SELECT actor,name,at,total,deleted,failed,result,reason FROM auto_identity_log "
            "WHERE circle=? ORDER BY at DESC LIMIT 40", (circle,)):
        logs.append(dict(zip(['actor', 'name', 'at', 'total', 'deleted', 'failed', 'result', 'reason'], row)))
    pending = con.execute(
        "SELECT count(*) FROM auto_identity_state WHERE circle=? AND phase NOT IN ('done','stuck')",
        (circle,)).fetchone()[0]
    return {'enabled': bool(cfg.get('enabled')), 'days': int(cfg.get('days', 0)),
            'window': {'begin': begin, 'end': end}, 'open': begin <= int(time.time()) < end,
            'items': rows, 'logs': logs, 'pending': pending}
