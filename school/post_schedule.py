"""Legal windows and non-burst timing shared by normal and anonymous queues."""
import datetime,math,secrets,time
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')

# 发帖时段由各学校在后台自设，普通默认 06:00–次日00:00，匿名默认 19:00–次日07:00。
# 每所学校跑独立工作进程，所以模块级变量天然按学校隔离。
# 时段内部统一用「一天里的第几分钟」，0–1439，可以落在半点上。
_NORMAL=(6*60,0)
ANONYMOUS_START=19*60
ANONYMOUS_CLOSE=7*60
ANONYMOUS_DEFAULT_START=ANONYMOUS_START
ANONYMOUS_DEFAULT_END=ANONYMOUS_CLOSE
_ANONYMOUS=(ANONYMOUS_DEFAULT_START,ANONYMOUS_DEFAULT_END)
POST_GAP=30*60
ANON_GAP=8*60

# 普通帖硬下限 10 分钟；匿名帖夜间周期允许 80 条/12h，硬下限降到 8 分钟。
MIN_GAP=10*60
ANONYMOUS_MIN_GAP=ANON_GAP


def anonymous_bounds(start_minute,end_minute):
    """Validate anonymous start/end in night-cycle order: 19:00 -> next 07:00."""
    try:sh=int(start_minute)%1440;eh=int(end_minute)%1440
    except (TypeError,ValueError):raise ValueError('匿名发帖时段无效')
    if sh<ANONYMOUS_START:
        raise ValueError('匿名发帖开始时间不能早于 19:00')
    start_offset=sh-ANONYMOUS_START
    end_offset=eh-ANONYMOUS_START if eh>=ANONYMOUS_START else eh+1440-ANONYMOUS_START
    if end_offset>12*60:
        raise ValueError('匿名发帖结束时间不能晚于次日 07:00')
    if end_offset<=start_offset:
        raise ValueError('匿名发帖结束时间必须晚于开始时间')
    return sh,eh


def target_gap(begin,end,count,minimum=None):
    """今天这个配额，两条之间该隔多久。窗口放不下就少发，不硬挤。"""
    span=max(0,int(end)-int(begin))
    floor=MIN_GAP if minimum is None else max(1,int(minimum))
    if count<=1:return max(floor,span)
    return max(floor,span//int(count))

def safe_capacity(begin,end,minimum=None,jitter=0.0):
    """Maximum points that still keep the minimum gap after jitter is applied."""
    span=max(0,int(end)-int(begin))
    floor=MIN_GAP if minimum is None else max(1,int(minimum))
    if span<floor:
        return 0
    if jitter>0:
        safe_gap=max(floor,int(math.ceil(floor/max(0.01,1.0-float(jitter)))))
    else:
        safe_gap=floor
    fit=span//safe_gap
    return max(1,fit) if span>=floor else 0

def last_submission(con,circle,kind):
    row=con.execute(
        f"SELECT MAX({_SUBMISSION_STAMP}) FROM posting_queue WHERE circle=? AND kind=? AND "+QUOTA_SENT_SQL,
        (circle,kind)).fetchone()
    return int(row[0] or 0)

def reserve_submission(con,circle,kind,uid,raw,now,*,actor=None):
    if kind!='anonymous' or not actor:return False
    # Perform the spacing check and claim in one write so overlapping senders cannot both pass.
    gap=ANONYMOUS_MIN_GAP
    return con.execute(f"""UPDATE posting_queue SET state='submitting',value=json_set(value,'$.submitted_at',?)
        WHERE circle=? AND id=? AND kind=? AND actor=? AND state='scheduled' AND value=?
        AND json_extract(value,'$.kind')='anonymous' AND task='default:anonymous:'||actor
        AND NOT EXISTS (SELECT 1 FROM posting_queue WHERE circle=? AND kind=? AND
            ({QUOTA_SENT_SQL}) AND {_SUBMISSION_STAMP}>?)""",
        (now,circle,uid,kind,actor,raw,circle,kind,now-gap)).rowcount==1


def to_minute(value,default=0):
    """兼容两种输入：0–23 当小时（老数据），24 及以上当分钟。"""
    try:number=int(value)
    except (TypeError,ValueError):return default
    if number<0:return default
    if number<=23:return number*60
    return min(number,1439)

def _clean(start_minute,end_minute,fallback):
    try:sh=int(start_minute)%1440;eh=int(end_minute)%1440
    except (TypeError,ValueError):return fallback
    if sh==eh:return fallback
    return (sh,eh)

def set_normal_window(start_minute,end_minute):
    global _NORMAL
    _NORMAL=_clean(to_minute(start_minute,360),to_minute(end_minute,0),_NORMAL);return _NORMAL

def get_normal_window():
    return _NORMAL

def set_anonymous_window(start_minute,end_minute):
    """Anonymous window is editable inside 19:00 -> next 07:00, in cycle order."""
    global _ANONYMOUS
    try:sh,eh=anonymous_bounds(to_minute(start_minute,ANONYMOUS_DEFAULT_START),
                               to_minute(end_minute,ANONYMOUS_DEFAULT_END))
    except ValueError:
        sh,eh=_ANONYMOUS
    _ANONYMOUS=(sh,eh);return _ANONYMOUS

def get_anonymous_window():
    return _ANONYMOUS

def cycle(kind,now=None):
    """Anonymous cycle is the current night window; normal keeps the 24h cutoff cycle."""
    now=int(time.time() if now is None else now)
    if kind=='anonymous':
        begin,end,_=window('anonymous',now)
        return begin,end
    sh,eh=_NORMAL
    dt=datetime.datetime.fromtimestamp(now,TZ)
    start=datetime.datetime.combine(dt.date(),datetime.time(eh//60,eh%60),TZ)
    if start>dt:start-=datetime.timedelta(days=1)
    return int(start.timestamp()),int((start+datetime.timedelta(days=1)).timestamp())

def next_cycle(kind,now=None):
    """Return the next cycle (begin,end). Anonymous is the next night window."""
    if kind=='anonymous':
        begin,end,_=next_window('anonymous',now)
        return begin,end
    _,end=cycle(kind,now)
    return end,end+86400

def next_window(kind,now=None):
    """返回下一周期的发帖窗口 (begin, end, day)。"""
    if kind=='anonymous':
        _,end,_=window('anonymous',int(time.time() if now is None else now))
        return window('anonymous',end+1)
    _,end=cycle(kind,now)
    return window(kind,end+60)

# A deleted record still occupies quota when it has a platform post ID.
QUOTA_DELETED_SQL = "(state='deleted' AND COALESCE(json_extract(value,'$.feed_id'),'')!='')"
QUOTA_SENT_SQL = "(state IN ('submitted','verified','unknown','submitting') OR "+QUOTA_DELETED_SQL+")"
_SUBMISSION_STAMP="MAX(COALESCE(CAST(json_extract(value,'$.published_at') AS INTEGER),0),\n       COALESCE(CAST(json_extract(value,'$.submitted_at') AS INTEGER),0),\n       CASE WHEN json_extract(value,'$.published_at') IS NULL AND json_extract(value,'$.submitted_at') IS NULL\n            THEN COALESCE(CAST(json_extract(value,'$.scheduled_at') AS INTEGER),created) ELSE 0 END)"
SLOT_ACTIVE_SQL = ("(state IN ('submitting','submitted','verified','unknown') OR "
                   "(state='scheduled' AND COALESCE(json_extract(value,'$.displaced'),0)=0) OR "
                   +QUOTA_DELETED_SQL+")")


def slot_occupant(con,circle,kind,day,at,exclude='',replace=''):
    return con.execute(
        "SELECT id FROM posting_queue WHERE circle=? AND kind=? AND id NOT IN (?,?) AND "
        +SLOT_ACTIVE_SQL+" AND ((day=? AND json_extract(value,'$.planned_slot')=?) OR "
        "(json_extract(value,'$.scheduled_at')>? AND json_extract(value,'$.scheduled_at')<?)) "
        "ORDER BY (day=? AND json_extract(value,'$.planned_slot')=?) DESC LIMIT 1",
        (circle,kind,exclude,replace,day,at,at-90,at+90,day,at)).fetchone()


QUOTA_RESERVED_SQL = "(state NOT IN ('rejected','expired','cancelled','deleted') OR "+QUOTA_DELETED_SQL+")"


def quota_stamp(data):
    return int(data.get('published_at') or data.get('submitted_at') or data.get('scheduled_at') or 0)


def cycle_sent(con,circle,kind,now=None):
    """本周期内已经发出去的帖子时间戳。周期跟着圈主设的截止时刻走，改了就按新周期算。"""
    import json
    begin,end=cycle(kind,now)
    try:rows=con.execute("SELECT value FROM posting_queue WHERE circle=? AND kind=? AND "+QUOTA_SENT_SQL,(circle,kind)).fetchall()
    except Exception:rows=[]
    stamps=[]
    for row in rows:
        try:at=quota_stamp(json.loads(row[0]))
        except Exception:at=0
        if at and begin<=at<end:stamps.append(at)
    return sorted(stamps)

def cycle_display(con,circle,kind,now=None):
    """Display confirmed sends and unsuccessful points independently of quota reservations."""
    import json
    begin,end=cycle(kind,now)
    sent=[];missed={}
    rows=con.execute(
        "SELECT state,value FROM posting_queue WHERE circle=? AND kind=? AND "
        "(state IN ('verified','submitted','unknown','rejected','expired') OR "+QUOTA_DELETED_SQL+")",
        (circle,kind))
    for state,raw in rows:
        try:
            data=json.loads(raw)
            at=quota_stamp(data)
        except (ValueError,TypeError):
            continue
        if not begin<=at<end:
            continue
        if state in ('verified','submitted','deleted') and data.get('feed_id'):
            sent.append(at)
            continue
        reason=str(data.get('send_detail') or '')
        if 'Tunnel connection failed: 517 ' in reason:
            label='未发布：代理隧道建立失败（517）'
        elif state in ('unknown','verified','submitted'):
            label='发布结果待核对'
        elif state=='expired':
            label='未发布：时点已过期'
        else:
            label='发布失败（详见发帖记录）'
        planned=int(data.get('planned_slot') or 0)
        point=planned if planned and begin<=planned<end else at
        missed[point]={'at':point,'label':label}
    return sorted(sent),list(missed.values())


def window_label(kind='normal'):
    sh,eh=_ANONYMOUS if kind=='anonymous' else _NORMAL
    return '%02d:%02d–%s%02d:%02d'%(sh//60,sh%60,'次日' if eh<=sh else '',eh//60,eh%60)

def window(kind,now):
    dt=datetime.datetime.fromtimestamp(now,TZ)
    if kind=='anonymous':
        sh,eh=_ANONYMOUS
        clock=lambda m:datetime.time(m//60,m%60)
        span=(eh-sh)%1440 or 1440
        candidates=[]
        for delta in (-1,0,1,2):
            day=dt.date()+datetime.timedelta(days=delta)
            begin=datetime.datetime.combine(day,clock(sh),TZ)
            candidates.append((begin,begin+datetime.timedelta(minutes=span)))
        for begin,end in candidates:
            if begin<=dt<end:
                return int(begin.timestamp()),int(end.timestamp()),begin.date().isoformat()
        begin,end=next((pair for pair in candidates if pair[0]>dt),candidates[-1])
        return int(begin.timestamp()),int(end.timestamp()),begin.date().isoformat()
    date=dt.date();sh,eh=_NORMAL
    clock=lambda m:datetime.time(m//60,m%60)
    if eh>sh:
        begin=datetime.datetime.combine(date,clock(sh),TZ)
        end=datetime.datetime.combine(date,clock(eh),TZ)
        if dt<begin:
            begin-=datetime.timedelta(days=1);end-=datetime.timedelta(days=1)
    else:
        start=date-datetime.timedelta(days=1) if dt.hour*60+dt.minute<eh else date
        begin=datetime.datetime.combine(start,clock(sh),TZ)
        end=begin+datetime.timedelta(minutes=(eh-sh)%1440)
    return int(begin.timestamp()),int(end.timestamp()),begin.date().isoformat()

def even_spread(begin,end,count,gap,jitter=0.0):
    """把 count 个点均匀摊在 [begin,end) 里，相邻至少隔 gap 秒。
    剩余时间放不下就少放几个，宁可少发，也不把几条挤在同一分钟里。

    jitter>0 时每个间隔在 ±jitter 之间随机浮动（圈主要求「28 分、31 分都行」，
    不要每个间隔都一模一样）。总长度仍压在窗口内。"""
    begin=int(begin);end=int(end);count=max(0,int(count));gap=max(1,int(gap))
    span=max(0,end-begin)
    if count<=0 or span<=0:return []
    fit=min(count,((span-1)//gap+1))
    if fit<=0:
        return []
    if fit==1:
        return [begin]
    extra=span-1-(fit-1)*gap
    if extra<0:
        return []
    if jitter>0:
        rnd=secrets.SystemRandom()
        weights=[1.0+jitter*(2*rnd.random()-1) for _ in range(fit-1)]
        total=max(1e-9,sum(weights))
        gaps=[max(gap,int(gap+extra*w/total)) for w in weights]
    else:
        gaps=[gap+extra//(fit-1)]*(fit-1)
    pts=[begin]
    for g in gaps:
        pts.append(pts[-1]+g)
    return [at for at in pts if at<end]


QUIET_HOURS_START = 2   # 凌晨 02:00
QUIET_HOURS_END = 5     # 凌晨 05:00
QUIET_HOURS_MAX = 5     # 02:00-05:00 最多发 5 条

def spread_with_quiet_hours(begin, end, count, gap, jitter=0.0, quiet_max=QUIET_HOURS_MAX):
    """在 [begin, end) 内排点：若跨凌晨 02:00-05:00，该低活跃时段最多排 quiet_max 条，
    其余名额分配到 02:00 前和 05:00 后的活跃时段，并全程保持 >= gap 秒硬间隔。"""
    begin = int(begin); end = int(end); count = max(0, int(count)); gap = max(1, int(gap))
    if count <= 0 or end <= begin:
        return []
    # 找到落在 [begin, end) 内的 02:00-05:00 窗口
    b_dt = datetime.datetime.fromtimestamp(begin, TZ)
    q_begin = q_end = None
    for d_off in (0, 1):
        d = b_dt.date() + datetime.timedelta(days=d_off)
        qb = int(datetime.datetime(d.year, d.month, d.day, QUIET_HOURS_START, 0, tzinfo=TZ).timestamp())
        qe = int(datetime.datetime(d.year, d.month, d.day, QUIET_HOURS_END, 0, tzinfo=TZ).timestamp())
        ob = max(begin, qb); oe = min(end, qe)
        if oe > ob:
            q_begin, q_end = ob, oe
            break
    if q_begin is None:
        return even_spread(begin, end, count, gap, jitter=jitter)

    pre_span = max(0, q_begin - begin)
    post_span = max(0, end - q_end)
    q_span = max(0, q_end - q_begin)
    pre_cap = safe_capacity(begin, q_begin, gap, jitter=jitter) if pre_span > 0 else 0
    post_cap = safe_capacity(q_end, end, gap, jitter=jitter) if post_span > 0 else 0
    q_cap = min(int(quiet_max), safe_capacity(q_begin, q_end, gap, jitter=jitter)) if q_span > 0 else 0

    # 凌晨 02:00-05:00 按比例缩减，上限 quiet_max=5
    if pre_cap + post_cap == 0:
        q_n = min(count, q_cap)
        pre_n = post_n = 0
    else:
        q_n = min(q_cap, max(1, round(count * 0.14))) if count >= 6 else min(q_cap, count)
        rem = max(0, count - q_n)
        active_span = max(1, pre_span + post_span)
        pre_n = min(pre_cap, round(rem * pre_span / active_span))
        post_n = min(post_cap, rem - pre_n)
        leftover = rem - pre_n - post_n
        if leftover > 0 and pre_n < pre_cap:
            add = min(leftover, pre_cap - pre_n)
            pre_n += add; leftover -= add
        if leftover > 0 and post_n < post_cap:
            add = min(leftover, post_cap - post_n)
            post_n += add; leftover -= add

    pts = []
    pre_hi = max(begin + 1, q_begin - gap) if q_n > 0 and pre_span > gap else q_begin
    q_hi = max(q_begin + 1, q_end - gap) if post_n > 0 and q_span > gap else q_end
    if pre_n > 0:
        pts.extend(even_spread(begin, pre_hi, pre_n, gap, jitter=jitter))
    if q_n > 0:
        qb_pad = min(q_hi - 60, q_begin + 300) if (q_hi - q_begin) > 1800 else q_begin
        pts.extend(even_spread(qb_pad, q_hi, q_n, gap, jitter=jitter))
    if post_n > 0:
        pts.extend(even_spread(q_end, end, post_n, gap, jitter=jitter))

    out = []
    for at in sorted(pts):
        if begin <= at < end and (not out or at - out[-1] >= gap):
            out.append(at)
    return out

def thin(slots,gap):
    """按时间排好后强制最小间隔，挤在一起的丢掉。"""
    out=[]
    for slot in sorted(slots,key=lambda x:x['at']):
        if not out or slot['at']-out[-1]['at']>=int(gap):out.append(slot)
    return out

def next_time(kind,now,last=0):
    begin,end,day=window(kind,now)
    at=max(now+secrets.randbelow(181)+90,begin+secrets.randbelow(301)+30,last+90)
    if at>=end:
        begin,end,day=next_window(kind,now)
        at=begin+secrets.randbelow(601)+90
    return at,day

def _weighted_pick(ids,weight,count):
    """按权重不放回抽签：权重高的先被选中，权重低的也有机会，不会被彻底排除。"""
    pool=[str(x) for x in ids];picked=[]
    count=max(0,min(int(count),len(pool)))
    while len(picked)<count and pool:
        total=0.0
        for actor in pool:total+=max(0.01,float(weight(actor)))
        point=secrets.randbelow(1000000)/1000000.0*total
        acc=0.0;chosen=pool[-1]
        for actor in pool:
            acc+=max(0.01,float(weight(actor)))
            if point<=acc:chosen=actor;break
        pool.remove(chosen);picked.append(chosen)
    return picked


def anonymous_plan(con,circle,users,limit,now,*,full_window=False,area_hint=None):
    import json,anonymous_rotation
    begin,end,day=window('anonymous',now)
    con.execute('CREATE TABLE IF NOT EXISTS anonymous_plans(circle TEXT,day TEXT,value TEXT,PRIMARY KEY(circle,day))')
    ids=list(dict.fromkeys(str(x['userId']) for x in users))
    cap=anonymous_rotation.MAX_PER_NIGHT if ids else 0
    # 「最近发过」只降权，不排除：连着两天选到同一个号是允许的，只是概率低。
    # 今天发过 0.15、昨天 0.35、前天 0.6、三天及以上或没发过 1.0。
    history={}
    try:
        since=(datetime.date.fromisoformat(day)-datetime.timedelta(days=3)).isoformat()
        for actor,last in con.execute("SELECT actor,MAX(day) FROM posting_queue WHERE circle=? AND kind='anonymous' AND day>=? AND "+QUOTA_SENT_SQL+" GROUP BY actor",(circle,since)):
            history[str(actor)]=str(last)
    except Exception:
        history={}
    def weight(actor):
        last=history.get(str(actor))
        if not last:return 1.0
        try:gap=(datetime.date.fromisoformat(day)-datetime.date.fromisoformat(last)).days
        except Exception:return 1.0
        if gap<=0:return 0.15
        if gap==1:return 0.35
        if gap==2:return 0.6
        return 1.0
    row=con.execute('SELECT value FROM anonymous_plans WHERE circle=? AND day=?',(circle,day)).fetchone()
    value=json.loads(row[0]) if row else None
    # 改了条数或时段要重排；但当期已经排好的时间线保持稳定，下一期才用最新配置。
    signature={'limit':int(limit),'window':list(get_anonymous_window()),'rule':8,'pool':sorted(ids)}
    current_day=window('anonymous',now)[2]
    frozen=bool(value and day==current_day and value.get('signature')!=signature)
    if not value or (value.get('signature')!=signature and not frozen):
        # 中途重排时从「现在」往后铺，不能把名额铺到已经过去的时间段里
        left=begin if full_window else max(begin,min(now,end-60))
        capacity=safe_capacity(left,end,ANONYMOUS_MIN_GAP,jitter=0.1)
        count=max(0,min(cap,int(limit),capacity))
        chosen=[]
        while len(chosen)<count and ids:
            chosen.extend(_weighted_pick(ids,weight,min(len(ids),count-len(chosen))))
        # 按窗口和配额尽量均匀铺开，留自然抖动，不机械等距。
        marks=spread_with_quiet_hours(left,end,len(chosen),ANONYMOUS_MIN_GAP,jitter=0.1)
        chosen=chosen[:len(marks)]
        slots=[{'actor':actor,'kind':'anonymous','at':at} for actor,at in zip(chosen,marks)]
        value={'pool':ids,'signature':signature,'limit':count,'capacity':capacity,'slots':slots}
        con.execute('INSERT OR REPLACE INTO anonymous_plans VALUES(?,?,?)',(circle,day,json.dumps(value)))
    # 已发多少按「本周期」算，跟页面上的进度数字用同一把尺子
    used=len(cycle_sent(con,circle,'anonymous',now))
    plan_limit=int(value.get('limit',limit)) if frozen else int(limit)
    need=max(0,min(cap,plan_limit)-int(used or 0))
    # Frozen plans created by older rules could carry sub-8-minute bursts;
    # thinning keeps the current cycle while restoring the hard anti-burst gap.
    full_slots=thin(value['slots'],ANONYMOUS_MIN_GAP)
    left_slots=[s for s in full_slots if s['at']>=now-60]
    left_slots.sort(key=lambda s:s['at'])
    return {'slots':left_slots[:need],'full_slots':full_slots,'date':day}
