"""Persistent manual material requests, scoped to the currently bound circle."""


def schema(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS manual_material_schedule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            circle TEXT NOT NULL,
            material TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('normal','anonymous')),
            earliest_cycle TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'waiting'
                CHECK(state IN ('waiting','assigned','unconfirmed')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts IN (0,1)),
            queue_id TEXT,
            UNIQUE(circle,material),
            UNIQUE(circle,queue_id)
        )
    """)
    columns={row[1] for row in con.execute('PRAGMA table_info(manual_material_schedule)')}
    if 'selected_comments' not in columns:
        con.execute("ALTER TABLE manual_material_schedule ADD COLUMN selected_comments TEXT NOT NULL DEFAULT '{}'")
    if 'requested_at' not in columns:
        con.execute('ALTER TABLE manual_material_schedule ADD COLUMN requested_at INTEGER NOT NULL DEFAULT 0')
    if 'force_confirmed' not in columns:
        con.execute('ALTER TABLE manual_material_schedule ADD COLUMN force_confirmed INTEGER NOT NULL DEFAULT 0')
    if 'position' not in columns:
        con.execute('ALTER TABLE manual_material_schedule ADD COLUMN position INTEGER')
    con.execute("""
        CREATE INDEX IF NOT EXISTS manual_material_schedule_ready
        ON manual_material_schedule(circle,kind,state,earliest_cycle,attempts,id)
    """)


LEAD_SECONDS = 5 * 60


def enqueue(con, circle, material, kind, cycle, selected=None, requested_at=0, *, force=False):
    """Reserve a pending material once. cycle is the target window day (current or next)."""
    import json
    if kind!='anonymous':raise ValueError('单校版仅支持匿名排期')
    cycle=str(cycle or '')
    if not cycle:
        raise ValueError('缺少目标排期周期')
    cursor = con.execute("""
        INSERT INTO manual_material_schedule(circle,material,kind,earliest_cycle,selected_comments,requested_at,force_confirmed)
        SELECT circle,CAST(id AS TEXT),kind,?,?,?,? FROM material_catalog
        WHERE circle=? AND id=? AND kind=? AND state='pending' AND COALESCE(job,'')='' AND COALESCE(published,0)=0
        ON CONFLICT(circle,material) DO NOTHING
    """, (cycle, json.dumps(selected or {}), requested_at, int(force is True), circle, material, kind))
    return cursor.rowcount == 1


def ready(con, circle, kind, cycle, limit):
    if kind!='anonymous':return []
    return con.execute("""
        SELECT id,material,attempts FROM manual_material_schedule
        WHERE circle=? AND kind=? AND state='waiting' AND earliest_cycle<=?
        ORDER BY attempts DESC,COALESCE(position,id),id
        LIMIT ?
    """, (circle, kind, cycle, max(0, limit))).fetchall()


def ready_sources(con, circle, kind, cycle, limit, slot_at=None, include_digest=False, request_id=None, *, include_force=False):
    """Expose only currently eligible source IDs to the existing publisher."""
    if kind!='anonymous':return []
    rows=con.execute("""
        SELECT r.id,m.source,r.attempts,m.digest,r.force_confirmed
        FROM manual_material_schedule AS r
        JOIN material_catalog AS m ON m.circle=r.circle AND m.id=r.material
        WHERE r.circle=? AND r.kind=? AND r.state='waiting'
          AND r.earliest_cycle<=? AND m.kind=r.kind
          AND (? IS NULL OR r.id=?)
          AND (? IS NULL OR (r.requested_at=0 OR r.requested_at<=?))
          AND m.state='pending' AND COALESCE(m.job,'')=''
        ORDER BY r.attempts DESC,COALESCE(r.position,r.id),r.id
        LIMIT ?
    """, (circle, kind, cycle, request_id,request_id,slot_at, None if slot_at is None else slot_at-LEAD_SECONDS, max(0, limit))).fetchall()


    return rows if include_force else [row[:4 if include_digest else 3] for row in rows]


def assign(con, circle, request, queue_id):
    cursor = con.execute("""
        UPDATE manual_material_schedule SET queue_id=?,state='assigned'
        WHERE circle=? AND id=? AND state='waiting'
          AND EXISTS(
              SELECT 1 FROM posting_queue AS q
              JOIN material_catalog AS m ON m.circle=q.circle AND m.job=q.id
              WHERE q.circle=? AND q.id=? AND q.state='scheduled'
                AND q.kind='anonymous' AND q.kind=manual_material_schedule.kind AND m.kind=q.kind
                AND CAST(m.id AS TEXT)=manual_material_schedule.material
          )
    """, (queue_id, circle, request, circle, queue_id))
    return cursor.rowcount == 1


def settle(con, circle, queue_id, outcome, next_cycle):
    """Apply a publisher outcome once using the original queue job binding."""
    request = con.execute("""
        SELECT id,attempts FROM manual_material_schedule
        WHERE circle=? AND kind='anonymous' AND queue_id=? AND state IN ('assigned','unconfirmed')
    """, (circle, queue_id)).fetchone()
    if not request:
        return 'ignored'
    request_id, attempts = request
    if outcome in ('unknown', 'submitting'):
        con.execute("""
            UPDATE manual_material_schedule SET state='unconfirmed' WHERE id=?
        """, (request_id,))
        return 'reconcile'
    if outcome == 'rejected' and attempts == 0:
        con.execute("""
            UPDATE manual_material_schedule
            SET state='waiting',attempts=1,earliest_cycle=?,queue_id=NULL WHERE id=?
        """, (next_cycle, request_id))
        return 'retry_next_cycle'
    if outcome in ('verified','submitted','rejected'):
        con.execute('DELETE FROM manual_material_schedule WHERE id=?', (request_id,))
        return 'record_published' if outcome != 'rejected' else 'return_material'
    return 'keep_pending'


def settle_publisher_result(con, circle, queue_id, next_cycle):
    """Keep the manual transition and local material release in one transaction.

    Invoke after persisting a final platform response and before the automatic
    rejection branch changes the material to rejected. The caller handles
    releasing the shared cross-school reservation after commit.
    """
    row = con.execute("""
        SELECT state FROM posting_queue WHERE circle=? AND id=?
    """, (circle, queue_id)).fetchone()
    if row is None:
        return 'ignored'
    action = settle(con, circle, queue_id, row[0], next_cycle)
    if action in ('retry_next_cycle', 'return_material'):
        con.execute("""
            UPDATE material_catalog
            SET state='pending',job=NULL,scheduled=NULL
            WHERE circle=? AND job=? AND state='drafted'
        """, (circle, queue_id))
        if con.execute("""
            SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_fingerprints'
        """).fetchone():
            con.execute('DELETE FROM content_fingerprints WHERE id=?', (queue_id,))
    return action




def reserved_sources(con, circle, kind):
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_material_schedule'"
    ).fetchone():
        return set()
    return {str(row[0]) for row in con.execute("""
        SELECT m.source FROM manual_material_schedule r
        JOIN material_catalog m ON m.circle=r.circle AND m.id=r.material
        WHERE r.circle=? AND r.kind=? AND r.state='waiting'
    """, (circle, kind))}


def lock_waiting(con, circle, request, kind, source):
    if kind!='anonymous':return False
    return con.execute("""
        UPDATE manual_material_schedule SET state='waiting'
        WHERE id=? AND circle=? AND kind=? AND state='waiting'
          AND EXISTS(SELECT 1 FROM material_catalog m
                     WHERE m.circle=? AND m.id=manual_material_schedule.material
                       AND m.source=? AND m.kind=? AND m.state='pending')
    """, (request, circle, kind, circle, source, kind)).rowcount == 1


def reconcile(con, circle):
    con.execute("""
        UPDATE manual_material_schedule SET state='unconfirmed'
        WHERE circle=? AND kind='anonymous' AND state='assigned' AND queue_id IN (
            SELECT id FROM posting_queue WHERE circle=? AND state IN ('unknown','submitting')
        )
    """, (circle, circle))
    # Expiry counts as a failed attempt. A rule-blocked material leaves the schedule.
    expired=con.execute("""
        SELECT q.id,q.day FROM posting_queue q
        JOIN manual_material_schedule r ON r.circle=q.circle AND r.queue_id=q.id
        WHERE q.circle=? AND q.kind='anonymous' AND q.kind=r.kind AND q.state='expired' AND r.state='assigned'
    """,(circle,)).fetchall()
    import datetime
    for uid,day in expired:
        next_day=(datetime.date.fromisoformat(day)+datetime.timedelta(days=1)).isoformat()
        settle(con,circle,uid,'rejected',next_day)
    con.execute("""
        UPDATE manual_material_schedule SET state='waiting',queue_id=NULL
        WHERE circle=? AND kind='anonymous' AND state='assigned' AND queue_id IN (
            SELECT id FROM posting_queue WHERE circle=? AND state='cancelled'
        )
    """, (circle, circle))
    con.execute("""
        DELETE FROM manual_material_schedule AS r WHERE r.circle=? AND r.kind='anonymous' AND r.state!='unconfirmed'
        AND EXISTS (
            SELECT 1 FROM material_catalog m WHERE m.circle=r.circle AND m.id=r.material
              AND (m.kind!=r.kind OR m.state IN ('published','skipped','rejected','disputed'))
        )
    """,(circle,))


def move_before(con, circle, request, target):
    """Reorder waiting requests within a circle, timeline and retry priority."""
    con.execute("""
        UPDATE manual_material_schedule SET position=position
        WHERE circle=? AND id=? AND kind='anonymous' AND state='waiting'
    """, (circle, request))
    group=con.execute("""
        SELECT kind,attempts FROM manual_material_schedule
        WHERE circle=? AND id=? AND kind='anonymous' AND state='waiting'
    """, (circle, request)).fetchone()
    if group is None:
        raise ValueError('这条排期已进入发布流程，请刷新')
    ids=[row[0] for row in con.execute("""
        SELECT id FROM manual_material_schedule
        WHERE circle=? AND state='waiting' AND kind=? AND attempts=?
        ORDER BY COALESCE(position,id),id
    """, (circle,*group))]
    if target not in ids or request == target:
        raise ValueError('只能调整同一发帖类型和优先级的候补排期')
    ids.remove(request)
    ids.insert(ids.index(target),request)
    # Reuse the existing IDs as rank values so a newly added request joins the tail.
    con.executemany("""
        UPDATE manual_material_schedule SET position=? WHERE circle=? AND id=?
    """, ((position,circle,item) for position,item in zip(sorted(ids),ids)))


def scheduled_jobs(con, circle, ids, now):
    # Acquire the write lock before reading; the publisher claims the same row.
    con.execute("UPDATE posting_queue SET state=state WHERE circle=? AND id=?", (circle, ids[0]))
    jobs = {}
    for uid in ids:
        row = con.execute("""
            SELECT q.kind,q.day,q.value,r.id,q.actor
            FROM posting_queue q
            JOIN manual_material_schedule r ON r.circle=q.circle AND r.queue_id=q.id
            WHERE q.circle=? AND q.id=? AND q.kind='anonymous' AND r.kind=q.kind AND q.state='scheduled'
              AND r.state='assigned' AND json_extract(q.value,'$.scheduled_at')>?
        """, (circle, uid, now)).fetchone()
        if row is None:
            raise ValueError('只能调整尚未到点的手动排期，请刷新')
        jobs[uid]=row
    return jobs


def swap_scheduled(con, circle, first, second, now):
    """Swap two future scheduled slots (manual or automatic) within the same kind and cycle."""
    import json
    if first == second:
        raise ValueError('请选择不同的排期')
    con.execute("UPDATE posting_queue SET state=state WHERE circle=? AND id=?", (circle, first))
    jobs = {}
    for uid in (first, second):
        row = con.execute("""
            SELECT kind, day, value, actor
            FROM posting_queue
            WHERE circle=? AND id=? AND kind='anonymous' AND state='scheduled'
              AND json_extract(value,'$.scheduled_at')>?
        """, (circle, uid, now)).fetchone()
        if row is None:
            raise ValueError('只能调整尚未到点的排期，请刷新')
        jobs[uid] = row
    kind, day, left_raw, left_actor = jobs[first]
    if jobs[second][:2] != (kind, day):
        raise ValueError('只能调整同一发帖类型和周期的排期')
    left = json.loads(left_raw)
    right = json.loads(jobs[second][2])
    left.setdefault('planned_actor', left_actor)
    right.setdefault('planned_actor', jobs[second][3])
    for key in ('scheduled_at', 'planned_slot', 'planned_at', 'planned_actor'):
        left[key], right[key] = right.get(key), left.get(key)
    for uid, data in ((first, left), (second, right)):
        con.execute("UPDATE posting_queue SET value=? WHERE circle=? AND id=?",
                    (json.dumps(data, ensure_ascii=False), circle, uid))
        con.execute("UPDATE material_catalog SET scheduled=? WHERE circle=? AND job=?",
                    (data['scheduled_at'], circle, uid))


def cancel_scheduled(con, circle, uid, now):
    _,_,_,request,_=scheduled_jobs(con,circle,(uid,),now)[uid]
    con.execute("UPDATE posting_queue SET state='cancelled',value=json_set(value,'$.displaced',1) WHERE circle=? AND id=?",
                (circle,uid))
    # 手动取消也要把时点腾出来给补位用：标 refill=1，并把原定时间记成 planned_slot，
    # 排期时 refill_slots 会把这个点重新发出去，保证「设了几条就发几条」。
    con.execute("UPDATE posting_queue SET value=json_set("
                "value,'$.refill',1,'$.planned_slot',"
                "COALESCE(json_extract(value,'$.planned_slot'),json_extract(value,'$.scheduled_at'))) "
                "WHERE circle=? AND id=?", (circle, uid))
    con.execute("UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL WHERE circle=? AND job=? AND state='drafted'",
                (circle,uid))
    con.execute("DELETE FROM manual_material_schedule WHERE circle=? AND id=?", (circle,request))
    import material_store
    material_store.drop_fingerprint(con,uid)


def replaceable(con, circle, queue_id, actor, kind, at, now):
    if kind!='anonymous' or at is None or at <= now:
        return False
    return con.execute("""
        SELECT 1 FROM posting_queue
        WHERE circle=? AND id=? AND actor=? AND kind=? AND state='scheduled'
          AND json_extract(value,'$.auto_schedule')=1
          AND json_extract(value,'$.scheduled_at')=?
    """, (circle, queue_id, actor, kind, at)).fetchone() is not None


def displace_auto(con, circle, queue_id):
    """Release the local draft in the same transaction that schedules its replacement."""
    con.execute("""
        UPDATE posting_queue SET state='cancelled',value=json_set(value,'$.displaced',1)
        WHERE circle=? AND id=?
    """, (circle, queue_id))
    con.execute("""
        UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL
        WHERE circle=? AND job=? AND state='drafted'
    """, (circle, queue_id))
    import material_store
    material_store.drop_fingerprint(con,queue_id)
