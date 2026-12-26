"""帖子内容类型：本地判断，不调模型。

圈主反馈：一天全是询问帖，真人一眼看出是假的。
按「本圈当天随机化配额 + 时段分散摊派」重排候选，避免同一类型扎堆或连发。
"""
import hashlib
import json
import sqlite3

TYPES = ('ask', 'share', 'rant', 'exp', 'daily')
NAMES = {'ask': '询问', 'share': '分享', 'rant': '吐槽', 'exp': '经验', 'daily': '日常'}

# 默认配额（占当天条数的上限比例）。询问类最容易扎堆，压到 35%。
DEFAULT_QUOTA = {'ask': 0.35, 'share': 0.35, 'rant': 0.20, 'exp': 0.15, 'daily': 0.35}

ASK = ('吗', '呢', '怎么', '为什么', '为啥', '有没有', '求推荐', '谁知道', '哪个', '什么时候', '多少', '能不能', '要不要', '有人', '请问')
RANT = ('无语', '服了', '离谱', '崩了', '麻了', '烦死', '受不了', '气死', '吐了', '绝了', '真的会谢')
SHARE = ('推荐', '安利', '分享', '记录', '打卡', '终于', '第一次', '今天去', '拍', '好吃', '好看')
EXP = ('建议', '经验', '总结', '避坑', '亲测', '踩坑', '攻略', '注意', '提醒')

# 同一类型尽量避开相邻 90 分钟窗口，并在 4 小时时段块里均匀摊开。
NEAR_WINDOW_SEC = 5400
BLOCK_SEC = 14400


def classify(text):
    t = str(text or '').strip()
    if not t:
        return 'daily'
    tail = t[-6:]
    if t.count('?') + t.count('？') > 0 or tail.endswith(('吗', '呢', '吧')) or any(k in t for k in ASK):
        if not any(k in t for k in SHARE):
            return 'ask'
    if any(k in t for k in RANT):
        return 'rant'
    if any(k in t for k in EXP):
        return 'exp'
    if any(k in t for k in SHARE):
        return 'share'
    return 'daily'


def quota_of(con, circle):
    """圈主可配，没配就用默认。"""
    try:
        row = con.execute("SELECT value FROM settings WHERE circle=? AND scope='post_types'", (circle,)).fetchone()
    except sqlite3.Error:
        return dict(DEFAULT_QUOTA)
    if not row:
        return dict(DEFAULT_QUOTA)
    try:
        cfg = json.loads(row[0]) or {}
    except ValueError:
        return dict(DEFAULT_QUOTA)
    q = dict(DEFAULT_QUOTA)
    for k, v in (cfg.get('quota') or {}).items():
        if k in TYPES:
            try:
                q[k] = max(0.0, min(1.0, float(v)))
            except (TypeError, ValueError):
                pass
    return q


def _unit_hash(seed):
    h = hashlib.sha256(seed.encode('utf-8')).digest()
    return int.from_bytes(h[:4], 'big') / 4294967295.0


def daily_quota(con, circle, day):
    """按「圈子 + 日期」在基准配额附近做 ±20% 有机随机浮动，避免每天千篇一律。"""
    base = quota_of(con, circle)
    out = {}
    for k in TYPES:
        v = float(base.get(k, DEFAULT_QUOTA[k]))
        if v <= 0:
            out[k] = 0.0
            continue
        jitter = 0.8 + 0.4 * _unit_hash(f'quota:{circle}:{day}:{k}')
        val = v * jitter
        if k == 'ask':
            val = min(val, 0.40)
        out[k] = round(max(0.05, min(0.60, val)), 4)
    return out


def today_timeline(con, circle, day):
    """返回当天按计划发帖时间排序的 (counts, timeline[(ts, type)])。"""
    counts = {k: 0 for k in TYPES}
    timeline = []
    try:
        rows = con.execute(
            "SELECT planned_at, created, value FROM posting_queue"
            " WHERE circle=? AND day=? AND state NOT IN ('cancelled','deleted','expired')"
            " ORDER BY COALESCE(planned_at, created), created",
            (circle, day),
        ).fetchall()
    except sqlite3.Error:
        return counts, timeline
    for planned_at, created, raw in rows:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        t = classify(d.get('content'))
        counts[t] = counts.get(t, 0) + 1
        ts = int(planned_at or created or 0)
        timeline.append((ts, t))
    return counts, timeline


def today_counts(con, circle, day):
    """当天已排/已发的各类型条数，以及时间轴上最近一条的类型。"""
    counts, timeline = today_timeline(con, circle, day)
    last = timeline[-1][1] if timeline else ''
    return counts, last


def allow(con, circle, day, text):
    """这条能不能发：类型没超当天随机配额，且不和上一条同类型（除非只有这一条可选）。"""
    t = classify(text)
    counts, last = today_counts(con, circle, day)
    total = sum(counts.values())
    q = daily_quota(con, circle, day)
    if total >= 3:
        cap = max(1, int(round(total * q.get(t, 1.0))))
        if counts.get(t, 0) >= cap and counts.get(t, 0) >= 1:
            return False, '今天%s类已经够多了' % NAMES.get(t, t)
    if last and t == last and counts.get(t, 0) >= 2:
        return False, '上一条也是%s类，换一种' % NAMES.get(t, t)
    return True, ''


def prefer(con, circle, day, ranked, planned_at=None):
    """按「时段分散摊派 + 当天随机化配额」重排候选；只调顺序，绝不淘汰素材。"""
    if not ranked or len(ranked) <= 1:
        return list(ranked or [])
    counts, timeline = today_timeline(con, circle, day)
    q = daily_quota(con, circle, day)
    total = sum(counts.values()) + 1

    target_ts = int(planned_at or 0)
    prev_type = ''
    next_type = ''
    near_counts = {k: 0 for k in TYPES}
    block_counts = {k: 0 for k in TYPES}
    if target_ts > 0 and timeline:
        target_block = target_ts // BLOCK_SEC
        for ts, t in timeline:
            if ts <= target_ts:
                prev_type = t
            elif not next_type:
                next_type = t
            if abs(ts - target_ts) <= NEAR_WINDOW_SEC:
                near_counts[t] = near_counts.get(t, 0) + 1
            if ts // BLOCK_SEC == target_block:
                block_counts[t] = block_counts.get(t, 0) + 1
    elif timeline:
        prev_type = timeline[-1][1]

    # 当天微扰顺序，打破 0 计数时永远固定按 ask/share/rant/exp/daily 排序的机械感
    tie_jitter = {k: _unit_hash(f'order:{circle}:{day}:{target_ts}:{k}') for k in TYPES}
    indexed = list(enumerate(ranked))

    def key(pair):
        idx, item = pair
        t = classify(item.get('content'))
        adj_same = 1 if (t == prev_type or (next_type and t == next_type)) else 0
        near_same = near_counts.get(t, 0)
        quota_val = max(0.05, float(q.get(t, DEFAULT_QUOTA.get(t, 0.25))))
        cap = max(1, int(round(total * quota_val)))
        over_quota = 1 if (total >= 3 and counts.get(t, 0) >= cap) else 0
        same_block = block_counts.get(t, 0)
        fill_ratio = round(counts.get(t, 0) / quota_val, 3)
        return (adj_same, near_same, over_quota, same_block, fill_ratio, round(tie_jitter.get(t, 0.0), 3), idx)

    return [item for _, item in sorted(indexed, key=key)]
