"""Read-only schedule view over the existing school posting settings and queue."""

import json
import time

import activity
import anonymous_rotation
import post_schedule


def _load_timeline(con, circle, kind):
    row = con.execute("SELECT value FROM settings WHERE circle=? AND scope=?",
                      (circle, 'material_timeline_' + kind)).fetchone()
    if not row:
        return {}
    try:
        data = json.loads(row[0])
    except Exception:
        return {}
    if isinstance(data, dict) and 'days' in data and isinstance(data['days'], dict):
        return data['days']
    # 兼容旧单周期格式
    if isinstance(data, dict) and data.get('day'):
        return {str(data['day']): {'settings': data.get('settings', ''), 'points': data.get('points') or []}}
    return {}


def remember_plan(con, circle, kind, day, settings, slots):
    """Record full-day time points per cycle day (retains current + next cycles)."""
    signature = json.dumps(settings, sort_keys=True)
    if not slots:
        return
    points = {int(slot['at']) for slot in slots}
    days = _load_timeline(con, circle, kind)
    old = days.get(str(day))
    if isinstance(old, dict) and old.get('settings') == signature:
        points |= {int(x) for x in (old.get('points') or [])}
    days[str(day)] = {'settings': signature, 'points': sorted(points)}
    # 只保留最近 3 个 day，防止 settings 膨胀
    for stale in sorted(days.keys())[:-3]:
        days.pop(stale, None)
    data = json.dumps({'day': str(day), 'settings': signature, 'points': sorted(points), 'days': days})
    scope = 'material_timeline_' + kind
    con.execute("INSERT INTO settings(circle,scope,value) VALUES(?,?,?) "
                "ON CONFLICT(circle,scope) DO UPDATE SET value=excluded.value "
                "WHERE settings.value!=excluded.value", (circle, scope, data))


def planned_points(con, circle, kind, settings, now, cycle_offset=0):
    days = _load_timeline(con, circle, kind)
    if not days:
        return []
    if int(cycle_offset) == 1:
        begin, end, day = post_schedule.next_window(kind, now)
    else:
        begin, end, day = post_schedule.window(kind, now)
    entry = days.get(str(day))
    if not isinstance(entry, dict) or entry.get('settings') != json.dumps(settings, sort_keys=True):
        return []
    floor = begin if int(cycle_offset) >= 1 else max(now, begin)
    return [int(at) for at in (entry.get('points') or []) if floor <= int(at) < end]


def available_manual_points(con, circle, kind, settings, now, points=None, cycle_offset=0):
    import manual_schedule
    if int(cycle_offset) == 1:
        begin, end, day = post_schedule.next_window(kind, now)
    else:
        begin, end, day = post_schedule.window(kind, now)
    if points is None:
        points = planned_points(con, circle, kind, settings, now, cycle_offset=cycle_offset)
    floor = max(begin, now + manual_schedule.LEAD_SECONDS)
    return [at for at in points if floor <= at < end
            and not post_schedule.slot_occupant(con, circle, kind, day, at)]


def skipped_before_open(con, circle, kind, now):
    opened = activity.posting_opened(con, circle, kind, now)
    if not opened:
        return 0
    table = 'posting_daily_plans' if kind == 'normal' else 'anonymous_plans'
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        return 0
    day = post_schedule.window(kind, now)[2]
    row = con.execute(f"SELECT value FROM {table} WHERE circle=? AND day=?", (circle, day)).fetchone()
    if not row:
        return 0
    return sum(int(slot['at']) < opened for slot in json.loads(row[0])['slots'])


def snapshot(con, circle, now=None):
    now = int(time.time() if now is None else now)
    settings = activity.cfg(con, circle, 'posting')
    queues = {}
    for kind, enabled_key, limit_key, default in (
        ('normal', 'enabled', 'normal_daily_limit', 30),
        ('anonymous', 'anonymous_enabled', 'anonymous_daily_limit', anonymous_rotation.DEFAULT_PER_NIGHT),
    ):
        begin, end = post_schedule.cycle(kind, now)
        next_begin, next_end = post_schedule.next_cycle(kind, now)
        try:
            limit = int(settings.get(limit_key, default))
        except (TypeError, ValueError):
            limit = default
        if kind == 'normal':
            limit = min(limit, 30)
        else:
            limit = min(limit, anonymous_rotation.MAX_PER_NIGHT)
        queues[kind] = {
            'enabled': bool(settings.get(enabled_key)),
            'limit': max(0, limit),
            'skipped_before_open': skipped_before_open(con, circle, kind, now) if settings.get(enabled_key) else 0,
            'published': 0,
            'unconfirmed': 0,
            'window': post_schedule.window_label(kind),
            'cycle_start': begin,
            'cycle_end': end,
            'next_cycle_start': next_begin,
            'next_cycle_end': next_end,
            'scheduled': [],
            'later': [],
            'points': planned_points(con, circle, kind, settings, now, cycle_offset=0) if settings.get(enabled_key) else [],
            'next_points': planned_points(con, circle, kind, settings, now, cycle_offset=1) if settings.get(enabled_key) else [],
        }
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='posting_queue'").fetchone():
        return queues
    for kind, queue in queues.items():
        _, _, day = post_schedule.window(kind, now)
        hidden = {row[0] for row in con.execute(
            "SELECT json_extract(value,'$.planned_slot') FROM posting_queue "
            "WHERE circle=? AND day=? AND kind=? AND state='cancelled' AND json_extract(value,'$.hide_vacancy')=1",
            (circle, day, kind))}
        queue['points'] = available_manual_points(
            con, circle, kind, settings, now,
            [at for at in queue['points'] if at not in hidden], cycle_offset=0)
        _, _, next_day = post_schedule.next_window(kind, now)
        next_hidden = {row[0] for row in con.execute(
            "SELECT json_extract(value,'$.planned_slot') FROM posting_queue "
            "WHERE circle=? AND day=? AND kind=? AND state='cancelled' AND json_extract(value,'$.hide_vacancy')=1",
            (circle, next_day, kind))}
        queue['next_points'] = available_manual_points(
            con, circle, kind, settings, now,
            [at for at in queue['next_points'] if at not in next_hidden], cycle_offset=1)
    records = con.execute(
        "SELECT id,kind,state,value FROM posting_queue WHERE circle=? "
        "AND state IN ('scheduled','submitted','verified','deleted','submitting','unknown')",
        (circle,),
    )
    for uid, kind, state, raw in records:
        if kind not in queues:
            continue
        queue = queues[kind]
        data = json.loads(raw)
        scheduled = int(data.get('scheduled_at') or 0)
        published = int(data.get('published_at') or 0)
        accepted = bool(data.get('feed_id'))
        if state == 'scheduled':
            if scheduled < queue['cycle_end']:
                target = 'scheduled'
            elif scheduled < queue['next_cycle_end']:
                target = 'later'
            else:
                # The following cycle is generated ahead of time but is not one
                # of the two selectable periods yet; hide it until it becomes next.
                continue
            queue[target].append({
                'id': uid,
                'manual_request': data.get('manual_schedule_id'),
                'scheduled_at': scheduled,
                'planned_slot': int(data.get('planned_slot') or 0),
                'content': str(data.get('content') or ''),
                'material_source': data.get('material_source'),
            })
        elif accepted and state in ('submitted', 'verified', 'deleted'):
            if queue['cycle_start'] <= post_schedule.quota_stamp(data) < queue['cycle_end']:
                queue['published'] += 1
        elif state in ('submitting', 'unknown'):
            attempted = int(data.get('submitted_at') or published or scheduled)
            if queue['cycle_start'] <= attempted < queue['cycle_end']:
                queue['unconfirmed'] += 1
    for queue in queues.values():
        for key in ('scheduled', 'later'):
            queue[key].sort(key=lambda item: (item['scheduled_at'], item['id']))
    return queues
