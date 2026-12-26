"""活跃账户：单账号突破每周期 3 条的限制，超出的部分不占学校总名额。

跟「不参与自动发帖」互斥：一个账号不可能既不发帖又是活跃账户。
表里只存勾上的，取消就删行 —— 跟 posting_mutes 一个思路，不留下无意义的默认值。
"""
import json
import time

import post_schedule

DEFAULT_CAP = 10   # 勾上时的默认上限
MIN_CAP = 3        # 低于 3 就跟普通账号没区别了
MAX_CAP = 20       # 再多就不像真人了
BASE_CAP = 3       # 每个账号占学校总名额的条数，第 4 条起不占


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS posting_boosters('
                'circle TEXT NOT NULL,'
                'identity TEXT NOT NULL,'
                'cap INTEGER NOT NULL DEFAULT 10,'
                'created INTEGER NOT NULL,'
                'PRIMARY KEY(circle,identity))')


def all(con, circle):
    return {}


def cap(con, circle, identity):
    return 0


def retire(con, circle):
    schema(con)
    con.execute('CREATE TABLE IF NOT EXISTS retired_boosters(circle TEXT PRIMARY KEY)')
    if con.execute('SELECT 1 FROM retired_boosters WHERE circle=?',(circle,)).fetchone():
        return
    for uid, in con.execute('SELECT identity FROM posting_boosters WHERE circle=?',(circle,)).fetchall():
        trim(con,circle,uid)
    con.execute('INSERT INTO retired_boosters VALUES (?)',(circle,))


def trim(con, circle, identity, now=None):
    """把超出 3 条的待发排期撤掉，素材退回素材库。返回撤了几条。

    已经发出去的算在里面：发了 2 条就只留 1 条待发，而不是再留 3 条。
    """
    import post_schedule
    now = int(now or time.time())
    try:
        begin, end = post_schedule.cycle('normal', now)
    except Exception:
        return 0
    sent = 0
    for (raw,) in con.execute(
            "SELECT value FROM posting_queue WHERE circle=? AND actor=? AND kind='normal' "
            "AND "+post_schedule.QUOTA_SENT_SQL, (circle, identity)):
        try:
            at = post_schedule.quota_stamp(json.loads(raw))
        except Exception:
            at = 0
        if at and begin <= at < end:
            sent += 1
    room = max(0, BASE_CAP - sent)
    waiting = []
    for uid, raw in con.execute(
            "SELECT id,value FROM posting_queue WHERE circle=? AND actor=? AND kind='normal' "
            "AND state IN ('scheduled','pending_review')", (circle, identity)):
        try:
            data = json.loads(raw)
        except Exception:
            continue
        at = int(data.get('scheduled_at') or data.get('planned_slot') or data.get('planned_at') or 0)
        if at and begin <= at < end:
            waiting.append((at, uid))
    waiting.sort()
    dropped = 0
    for _, uid in waiting[room:]:
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?", (circle, uid))
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='content_fingerprints'").fetchone():
            con.execute('DELETE FROM content_fingerprints WHERE id=?',(str(uid),))
        con.execute("UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL "
                    "WHERE circle=? AND state='drafted' AND job=?", (circle, uid))
        dropped += 1
    return dropped


def quota_used(con, circle, day, kind='normal', states=None, exclude_job=None):
    """这个周期已经占掉多少条学校名额。

    每个账号最多算 3 条：活跃账户第 4 条起不占名额，它多发的不能把普通账号的名额挤掉。
    没勾活跃账户的学校，每个账号本来就发不到 3 条以上，算出来跟直接 count 一模一样。

    states 传了就只算这些状态（发布前用「已经真发出去的」），
    不传就算「占着位置的」（生成草稿时用，还没发的也要算，不然会超发）。
    """
    if states:
        marks = ','.join(['?'] * len(states))
        sql = ('SELECT actor,count(*) FROM posting_queue WHERE circle=? AND day=? AND kind=? '
               'AND (state IN (%s) OR %s) GROUP BY actor' % (marks,post_schedule.QUOTA_DELETED_SQL))
        args = (circle, day, kind) + tuple(states)
    else:
        sql = ('SELECT actor,count(*) FROM posting_queue WHERE circle=? AND day=? AND kind=? '
               'AND '+post_schedule.QUOTA_RESERVED_SQL+' GROUP BY actor')
        args = (circle, day, kind)
    if exclude_job is not None:
        sql=sql.replace(' GROUP BY actor',' AND id!=? GROUP BY actor')
        args+= (exclude_job,)
    rows = con.execute(sql, args).fetchall()
    return sum(min(int(n), BASE_CAP) for _, n in rows)


def summary(con, circle, day=None):
    """给前端用：每个活跃账户本周期已经发了几条。"""
    import post_schedule
    now = int(time.time())
    day = day or post_schedule.window('normal', now)[2]
    result = {}
    for identity, cap_value in all(con, circle).items():
        sent = con.execute(
            "SELECT count(*) FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind='normal' "
            "AND "+post_schedule.QUOTA_SENT_SQL,
            (circle, identity, day)).fetchone()[0]
        result[identity] = {'cap': cap_value, 'sent': int(sent)}
    return result
