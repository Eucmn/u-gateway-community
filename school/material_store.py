"""Ordered school-local material library with 30-day duplicate protection."""
import datetime,hashlib,json,re,time
import material_priority
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')

def normalize(text):return re.sub(r'\W+','',str(text)).casefold()
# 短句换个说法意思没变，比如「一跟异形说话就紧张」和「和异形说话就会很紧张」。
# 去掉这层虚词再比，避免同一句话被重复导入。
_FILLERS=frozenset('的了呢吗吧啊呀哦嗯嘛哈一就都也还很太跟和与会')
def core(text):return ''.join(ch for ch in normalize(text) if ch not in _FILLERS)

def schema(con,circle=None):
    con.execute('CREATE TABLE IF NOT EXISTS material_catalog(id INTEGER PRIMARY KEY AUTOINCREMENT,circle TEXT,source TEXT,kind TEXT,state TEXT NOT NULL DEFAULT \'pending\',digest TEXT,created INTEGER,last_seen INTEGER,job TEXT,scheduled INTEGER,published INTEGER,reason TEXT NOT NULL DEFAULT \'\',UNIQUE(circle,source))')
    con.execute('CREATE INDEX IF NOT EXISTS material_recent ON material_catalog(circle,created)')
    # 被人工移过列的素材，记下移动时间，用来排到新列的最后
    try:cols={r[1] for r in con.execute('PRAGMA table_info(material_catalog)')}
    except Exception:cols=set()
    if 'moved_at' not in cols:con.execute('ALTER TABLE material_catalog ADD COLUMN moved_at INTEGER NOT NULL DEFAULT 0')
    # 编号存下来，不再每次现算。删贴子、挪列都不会把别人的号顶掉。
    if 'number' not in cols:con.execute('ALTER TABLE material_catalog ADD COLUMN number INTEGER NOT NULL DEFAULT 0')
    if 'number_kind' not in cols:
        con.execute('ALTER TABLE material_catalog ADD COLUMN number_kind TEXT')
        con.execute('UPDATE material_catalog SET number_kind=kind WHERE number>0')
    con.execute('CREATE INDEX IF NOT EXISTS material_digest_recent ON material_catalog(circle,digest,created)')
    con.execute('CREATE TABLE IF NOT EXISTS material_number_sequence(circle TEXT,kind TEXT,original INTEGER,last INTEGER,PRIMARY KEY(circle,kind,original))')
    # 被删过、暂时不能再用的素材记一个解禁时间。回素材库但不马上重发，
    # 否则同一段话会在圈子里出现两次。
    if 'hold_until' not in cols:con.execute('ALTER TABLE material_catalog ADD COLUMN hold_until INTEGER NOT NULL DEFAULT 0')
    con.execute('CREATE TABLE IF NOT EXISTS hot_sources(circle TEXT,id TEXT,value TEXT,PRIMARY KEY(circle,id))')


def fingerprint(value):
    images=[str(x.get('url','')).split('?')[0] for x in value.get('images',[])]
    return hashlib.sha256((normalize(value.get('content',''))+'\n'+'\n'.join(images)).encode()).hexdigest()

def blocked(con,circle,source,digest=''):
    """这条是不是被圈主手动删过、永久别再进来。

    按 source 和内容指纹两条都查：同一个帖子删了别再抓；同样的内容换个帖子
    （转发、重新发）也一并挡掉。用户明确要求「删掉的永远不要再抓进来」。
    """
    con.execute('CREATE TABLE IF NOT EXISTS material_blocked('
                'circle TEXT,source TEXT,digest TEXT DEFAULT \'\',at INTEGER,PRIMARY KEY(circle,source))')
    if con.execute('SELECT 1 FROM material_blocked WHERE circle=? AND source=?',(circle,str(source))).fetchone():
        return True
    if digest and con.execute('SELECT 1 FROM material_blocked WHERE circle=? AND digest=?',(circle,digest)).fetchone():
        return True
    return False

def block(con,circle,source,digest=''):
    con.execute('CREATE TABLE IF NOT EXISTS material_blocked('
                'circle TEXT,source TEXT,digest TEXT DEFAULT \'\',at INTEGER,PRIMARY KEY(circle,source))')
    con.execute('INSERT OR REPLACE INTO material_blocked(circle,source,digest,at) VALUES(?,?,?,?)',
                (circle,str(source),digest or '',int(time.time())))

# 去重只回看这么多天。热点话题会周期性重复，永久拦截会让素材库越用越枯；
# 30 天足够挡住同一波热点被反复抓，又不至于把内容池封死。
DEDUP_DAYS=30
SENSITIVE_DAYS=3

def duplicate(con,circle,value,now=None):
    now=int(now or time.time());text=normalize(value.get('content',''));digest=fingerprint(value);short=core(value.get('content',''))
    # 只看 30 天内进来的、或者 30 天内发过的。更早的不再拦，同样的内容可以重新用。
    # 老记录不删，只是不参与比对，历史记录和已发送清单都还在。
    since=now-DEDUP_DAYS*86400
    existing=con.execute("SELECT source FROM material_catalog WHERE circle=? AND digest=? AND "
                         "COALESCE(NULLIF(published,0),created)>=? LIMIT 1",(circle,digest,since)).fetchone()
    if existing:return existing[0]
    rows=con.execute('SELECT m.source,m.digest,s.value FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND COALESCE(NULLIF(m.published,0),m.created)>=? ORDER BY m.id DESC LIMIT 2000',(circle,since)).fetchall()
    for ident,prior_digest,raw in rows:
        if digest==prior_digest:return ident
        _old=json.loads(raw).get('content','');old=normalize(_old)
        if min(len(text),len(old))>=16 and SequenceMatcher(None,text,old).ratio()>=.9:return ident
        if len(short)>=6 and short==core(_old):return ident
    # Older publishing records still count if the source disappeared from the UI/platform.
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
        for raw, in con.execute("SELECT detail FROM events WHERE circle=? AND category='posting' AND at>=? ORDER BY at DESC LIMIT 1000",(circle,since)):
            try:d=json.loads(raw)
            except Exception:continue
            if not isinstance(d,dict) or d.get('result') not in {'submitted','verified','unknown','submitting'}:continue
            old=normalize(d.get('content',''))
            if text and old and (text==old or (min(len(text),len(old))>=16 and SequenceMatcher(None,text,old).ratio()>=.9) or (len(short)>=6 and short==core(d.get('content','')))):return 'published-history'
    return None

def add(con,circle,ident,value,now=None):
    now=int(now or time.time());schema(con);ident=str(ident)
    value=dict(value)
    if not material_priority.local_source_allowed(value, circle):
        raise ValueError('仅支持本圈手动导入的匿名素材')
    import subject_policy
    if subject_policy.sensitive_reason(value['content']):
        return 'skipped'
    if blocked(con,circle,ident,fingerprint(value)):return 'blocked'
    old=con.execute('SELECT id FROM material_catalog WHERE circle=? AND source=?',(circle,ident)).fetchone()
    if old:
        con.execute('UPDATE material_catalog SET last_seen=? WHERE circle=? AND source=?',(now,circle,ident));return 'existing'
    if duplicate(con,circle,value,now):return 'duplicate'
    kind='anonymous'
    status,mismatch=subject_policy.temporal({**value,'kind':kind},now)
    if status=='block':return 'skipped'
    state='disputed' if status=='review' else 'pending'
    if mismatch:value['classification_reason']=mismatch
    con.execute('INSERT INTO hot_sources VALUES(?,?,?) ON CONFLICT(circle,id) DO UPDATE SET value=excluded.value',(circle,ident,json.dumps(value,ensure_ascii=False)))
    con.execute('INSERT INTO material_catalog(circle,source,kind,state,digest,created,last_seen,reason) VALUES(?,?,?,?,?,?,?,?)',(circle,ident,kind,state,fingerprint(value),now,now,str(value.get('classification_reason') or '')[:500]))
    # 只有能用的才占号；跳过和有争议的不占
    if state in ('pending','drafted'):
        con.execute('UPDATE material_catalog SET number=?,number_kind=? WHERE circle=? AND source=?',(next_number(con,circle,kind,ident),kind,circle,ident))
    return 'added'


# 用的是 GB2312 区位码分段表，不依赖任何拼音库。
_INITIAL_BOUNDS=(1601,1637,1833,2078,2274,2302,2433,2594,2787,3106,3212,3472,3635,3722,3730,3858,4027,4086,4390,4558,4684,4925,5249,5590)
_INITIAL_LETTERS='ABCDEFGHJKLMNOPQRSTWXYZ'

def _initial(ch):
    try:b=ch.encode('gb2312')
    except UnicodeEncodeError:return ''
    code=(b[0]-0xa0)*100+(b[1]-0xa0)
    for i in range(len(_INITIAL_LETTERS)):
        if _INITIAL_BOUNDS[i]<=code<_INITIAL_BOUNDS[i+1]:return _INITIAL_LETTERS[i]
    return 'Z'

def school_name(con,circle):
    """Use this school's stored profile only, with a neutral prefix as fallback."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='school_profile'",(circle,)).fetchone()
        if row:
            try:
                profile=json.loads(row[0])
                if isinstance(profile,dict):
                    return str(profile.get('school_name') or profile.get('name') or '')
            except (TypeError,ValueError):
                pass
    return ''


def prefix(con,circle):
    out=''
    for ch in school_name(con,circle) or '':
        if '一'<=ch<='鿿':out+=_initial(ch)
        elif ch.isascii() and ch.isalpha():out+=ch.upper()
        else:break
        if len(out)>=2:break
    return out or 'XX'

def numbers(con,circle):
    """本圈匿名素材按导入顺序编号。
    只编素材库里看得到的条目——审核没通过的（skipped）不进库，也不占号。"""
    result={};head=prefix(con,circle)
    # 号是入库时就定下的，不再按当前列表位置现算。
    # 这样一条被删掉、被挪走，别的贴子的号不会跟着变。
    rows=con.execute("SELECT m.id,COALESCE(m.number_kind,m.kind),m.number,"
                     "json_extract(s.value,'$.source_type'),json_extract(s.value,'$.local_history_code') "
                     "FROM material_catalog m LEFT JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
                     "WHERE m.circle=? AND m.number>0",(circle,))
    for mid,kind,num,source_type,history_code in rows:
        tag='J' if source_type=='local_history' else 'C' if source_type=='local_original' else ''
        result[mid]=history_code or head+('N' if kind=='anonymous' else '')+tag+str(num).zfill(5)
    return result

def next_number(con,circle,kind,source=None):
    original=con.execute("SELECT EXISTS(SELECT 1 FROM hot_sources WHERE circle=? AND id=? AND json_extract(value,'$.source_type')='local_original')",(circle,source)).fetchone()[0]
    row=con.execute("""SELECT MAX(m.number) FROM material_catalog m
        LEFT JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source
        WHERE m.circle=? AND COALESCE(m.number_kind,m.kind)=?
          AND (COALESCE(json_extract(s.value,'$.source_type'),'')='local_original')=
              EXISTS(SELECT 1 FROM hot_sources WHERE circle=? AND id=? AND json_extract(value,'$.source_type')='local_original')
    """,(circle,kind,circle,source)).fetchone()
    baseline=int(row[0] or 0)+1
    return con.execute(
        'INSERT INTO material_number_sequence VALUES(?,?,?,?) ON CONFLICT(circle,kind,original) '
        'DO UPDATE SET last=max(last+1,excluded.last) RETURNING last',
        (circle,kind,original,baseline)).fetchone()[0]


def schedule_source_reason(con,circle,source,kind,now,force=False):
    row=con.execute(
        "SELECT kind,state,job,published,hold_until,reason FROM material_catalog WHERE circle=? AND source=?",
        (circle,str(source))).fetchone()
    if kind!='anonymous':return '只支持匿名素材'
    if not row:return '素材已不存在，请刷新素材库'
    actual,state,job,published,hold,reason=row
    if published or state in {'published','verified','submitted'}:
        return '这条素材已经发送，不能重复排期'
    if job or state=='drafted':
        return '这条素材已被本圈其他排期占用'
    if state!='pending':
        return '素材不可排期：'+(str(reason)[:240] if reason else {
            'disputed':'等待人工审核','rejected':'审核未通过','removed':'已移除','deleted':'已删除',
            'skipped':'已被内容规则跳过'}.get(state,'当前状态已变化，请刷新素材库'))
    if actual!=kind:return '素材已被移到另一类，请刷新后按对应类型排期'
    if hold and hold>now and not force:
        until=datetime.datetime.fromtimestamp(hold,TZ).strftime('%m月%d日 %H:%M')
        return '素材冷却至'+until+('（'+str(reason)[:140]+'）' if reason else '')
    return ''


def permanent_policy(con,circle,value):
    import subject_policy
    result=subject_policy.assess(con,circle,value,include_time=False,stage='intake')
    if result['blocked']:
        return result
    result=subject_policy.assess(con,circle,value,include_time=False)
    if result.get('why') in {'local_weather','season','term_start','freshman','exam_soon','makeup','graduate_adjustment'}:
        return {'blocked':False,'reason':''}
    return result


def invalidate_pending(con,circle,source,reason,now):
    row=con.execute(
        "UPDATE material_catalog SET state='deleted',reason=? WHERE circle=? AND source=? "
        "AND state='pending' AND job IS NULL RETURNING digest",
        (reason,circle,str(source))).fetchone()
    if not row:return False
    block(con,circle,source,row[0])
    con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,'posting',?,?)",
                (circle,now,json.dumps({'action':'永久剔除不合规素材','source':str(source),'reason':reason},ensure_ascii=False)))
    return True


def maintain_library(con,circle):
    """Initialize local tables without fetching, importing or publishing anything."""
    import manual_schedule
    schema(con,circle)
    manual_schedule.schema(con)


def pending_counts(con,circle,*,maintain=True):
    if maintain:schema(con)
    now=int(time.time())
    return {'anonymous':con.execute(
        "SELECT count(*) FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
        "WHERE m.circle=? AND m.state='pending' AND COALESCE(m.hold_until,0)<=?"+LOCAL_SQL,(circle,now)).fetchone()[0]}

# Old or unrelated rows are never candidates for this single-school application.
LOCAL_SQL = (" AND m.kind='anonymous' AND json_extract(s.value,'$.source_type')='manual'"
             " AND json_extract(s.value,'$.source_circle_id')=CAST(m.circle AS TEXT)"
             " AND json_extract(s.value,'$.source_anonymous')=1"
             " AND json_extract(s.value,'$.suggested_kind')='anonymous'")


POST_TOPICS = (
    ('relationship', r'表白|暧昧|恋爱|对象|分手|脱单|暗恋|感情|男朋友|女朋友'),
    ('dorm', r'宿舍|寝室|舍友|室友|床位|熄灯|上铺|下铺'),
    ('food', r'食堂|吃什么|吃啥|午饭|晚饭|早餐|奶茶|外卖|餐厅|美食'),
    ('study', r'考试|选课|上课|学习|重修|缓考|期末|课程|论文|自习|图书馆|绩点|报名|成绩|考研|考证'),
    ('help', r'求助|怎么查|在哪办|失物|捡到|借用|求推荐|怎么办'),
    ('vent', r'吐槽|离谱|崩溃|烦死|无语|受不了|太累|气死'),
    ('hobby', r'运动|打球|羽毛球|篮球|健身|电影|追剧|摄影|社团|游戏|音乐'),
)


_TOPIC_CACHE={}
def post_topic(content):
    # 素材库每次要算 500 条的题材，7 条正则 × 500 次会把 2 核打满；
    # 同一段文字只算一次，缓存命中直接返回。
    text=str(content or '')
    hit=_TOPIC_CACHE.get(text)
    if hit is not None:return hit
    import re
    value=next((key for key,pattern in POST_TOPICS if re.search(pattern,text)),'daily')
    if len(_TOPIC_CACHE)>20000:_TOPIC_CACHE.clear()
    _TOPIC_CACHE[text]=value
    return value


# A manual reservation keeps the original catalog position until cancellation.
UNRESERVED = " AND NOT EXISTS (SELECT 1 FROM manual_material_schedule r WHERE r.circle=m.circle AND r.material=CAST(m.id AS TEXT))"


def items(con,circle,day=None,category=None,topic=None,limit=500,offset=0,kind=None,*,maintain=True):
    import subject_policy
    if maintain:maintain_library(con,circle)
    if kind not in (None,'anonymous'):
        raise ValueError('只支持匿名素材')
    if category not in (None,'regular') or topic=='local-history':
        return []
    if topic=='local-collected':
        topic=None
    clause=LOCAL_SQL+" AND (m.state='pending' OR (m.state='skipped' AND m.reason LIKE '管理员%'))"
    clause+=UNRESERVED+" AND COALESCE(m.published,0)=0"
    params=[circle]
    if topic:
        if topic not in {'daily',*(key for key,_ in POST_TOPICS)}:
            raise ValueError('素材分类无效')
        con.create_function('post_material_topic',1,post_topic,deterministic=True)
        clause+=" AND post_material_topic(json_extract(s.value,'$.content'))=?"
        params.append(topic)
    order = "CASE WHEN m.state='pending' THEN 0 ELSE 1 END, m.id ASC"
    rows=con.execute("SELECT m.id,m.source,m.kind,m.state,m.created,m.job,m.scheduled,m.published,m.reason,s.value,m.number,COALESCE(m.number_kind,m.kind) FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=?"+clause+" ORDER BY "+order+" LIMIT ? OFFSET ?",(*params,limit,offset)).fetchall()
    head=prefix(con,circle) if any(row[10]>0 for row in rows) else ''
    values=[json.loads(row[9]) for row in rows]
    marked={row[0]:value['edited_at'] for row,value in zip(rows,values)
            if type(value.get('edited_at')) is int and value.get('original_content')!=value.get('content')}
    manual=set()
    if marked:
        stamps=sorted(set(stamp for at in marked.values() for stamp in (at,at+1)))
        placeholders=','.join('?' for _ in stamps)
        for detail,at in con.execute(
                "SELECT detail,at FROM events WHERE circle=? AND category='posting' "
                "AND at IN ("+placeholders+") AND json_valid(detail) "
                "AND json_extract(detail,'$.action')='编辑素材'", (circle,*stamps)):
            ident=json.loads(detail).get('material')
            if isinstance(ident,str) and ident.isdecimal():
                ident=int(ident)
            if ident in marked and at in (marked[ident],marked[ident]+1):
                manual.add(ident)
    result=[]
    for r,value in zip(rows,values):
        if r[0] not in manual:
            value.pop('edited_at',None)
        if value.get('content'):
            value['content']=subject_policy.strip_today_title(value['content'])
            if not value['content']:continue
        tag={'local_history':'J','local_original':'C'}.get(value.get('source_type'),'')
        number=(value.get('local_history_code') or head+('N' if r[11]=='anonymous' else '')+tag+str(r[10]).zfill(5)) if r[10]>0 else ''
        result.append({**value,'source':r[1],'id':r[0],'number':number,'suggested_kind':r[2],'material_state':r[3],'imported':r[4],'job':r[5],'scheduled_at':r[6],'published_at':r[7],'classification_reason':r[8],'topic':post_topic(value.get('content') or '')})
    for item in result:
        if item.get('job') and con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone():
            job=con.execute('SELECT state,value FROM posting_queue WHERE circle=? AND id=?',(circle,item['job'])).fetchone()
            if job:item.update(job_state=job[0],send_detail=json.loads(job[1]).get('send_detail',''))
    return result

def pending_review(con,circle,category=None,limit=None,offset=0):
    """本圈手动导入后需要进一步确认的内容。"""
    schema(con,circle)
    if category not in (None,'regular'):return []
    query=("SELECT m.id,m.kind,m.state,m.created,s.value,m.reason FROM material_catalog m "
           "JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
           "WHERE m.circle=? AND m.state='disputed'"+LOCAL_SQL)
    params=[circle]
    query+=" ORDER BY m.created DESC,m.id DESC"
    if limit is not None:
        query+=" LIMIT ? OFFSET ?"
        params.extend((limit,offset))
    rows=con.execute(query,params).fetchall()
    result=[]
    head=prefix(con,circle)
    for r in rows:
        value=json.loads(r[4])
        category=material_priority.category(value)
        locked=value.get('source_anonymous') is True
        kind='anonymous' if locked else r[1]
        tag='J' if value.get('source_type')=='local_history' else 'C' if value.get('source_type')=='local_original' else ''
        number=head+('N' if kind=='anonymous' else '')+tag
        result.append({**value,'id':r[0],'suggested_kind':kind,'material_state':r[2],
                       'imported':r[3],'number':number,
                       'review_category':category,'review_anonymous_locked':locked,'review_reason':r[5]})
    return result

def _require_matching_school(con,circle,content):
    import subject_policy
    violations=subject_policy.school_alias_violations(content,school_name(con,circle))
    if violations:
        raise ValueError('外校简称：'+'、'.join(violations)+'，仅限对应学校发布')


def approve(con,circle,ident,kind,*,human=False):
    """人工判断通过：进指定列，排到该列最后，这时才发号。"""
    schema(con,circle)
    if kind!='anonymous':raise ValueError('仅支持审核匿名素材')
    row=con.execute("SELECT m.state,s.value FROM material_catalog m JOIN hot_sources s "
                    "ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.id=?"+LOCAL_SQL,(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    if row[0]!='disputed':raise ValueError('这条素材不在待审核里')
    source=json.loads(row[1])
    if not material_priority.local_source_allowed(source,circle):raise ValueError('不属于本校手动导入的匿名素材')
    import subject_policy
    stamp=int(time.time())
    decision,why=subject_policy.temporal(source,stamp)
    if decision=='block' or (decision=='review' and not human):raise ValueError(why)
    if not human and con.execute("SELECT 1 FROM material_catalog WHERE circle=? AND id=? AND reason LIKE '时效待核%'",(circle,ident)).fetchone():
        raise ValueError('时效待核，须人工确认')
    _require_matching_school(con,circle,source.get('content'))
    # 先算号再改状态，号和列一起落定
    source_id,num=con.execute("SELECT source,number FROM material_catalog WHERE circle=? AND id=?",(circle,ident)).fetchone()
    if human:
        con.execute("UPDATE hot_sources SET value=json_set(value,'$.time_approved',?) WHERE circle=? AND id=?",
                    (subject_policy.approval_key(source.get('content'),stamp),circle,source_id))
    num=num or next_number(con,circle,kind,source_id)
    con.execute("UPDATE material_catalog SET kind=?,state='pending',reason='',number=?,number_kind=COALESCE(number_kind,?),moved_at=? WHERE circle=? AND id=?",(kind,num,kind,int(time.time()),circle,ident))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'待审核通过','material':ident,'to':kind,'result':'已通过'},ensure_ascii=False)))
    code=prefix(con,circle)+'N'+str(num).zfill(5)
    return {'saved':True,'kind':kind,'number':num,'display_number':code,'is_history':False}


def discard(con,circle,ident):
    """将本校素材标记为已删除，并阻止重复导入。"""
    schema(con,circle)
    row=con.execute('SELECT source,job FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    # 不真删：只把状态标成 deleted。hot_sources 里的原文留着，
    # 这样同一个帖子再被抓到时，add() 认得它、duplicate() 也还能比对内容。
    con.execute("UPDATE material_catalog SET state='deleted',reason='已删除',job=NULL,scheduled=NULL WHERE circle=? AND id=?",(circle,ident))
    if row[1]:
        try:
            import content_usage
            # 先保存删除结果，再释放本校排期占位。
            con.commit()
            content_usage.release(row[1])
        except Exception:
            pass
    # 手动删掉的进永久黑名单：同一帖子、以及同样内容换个帖子，以后都不再导入。
    row2=con.execute('SELECT digest FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    block(con,circle,row[0],(row2[0] if row2 else '') or '')
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'待审核删除','material':ident,'result':'已删除'},ensure_ascii=False)))
    return {'saved':True,'removed':True}

def history(con,circle,limit=500,day=None,offset=0):
    """已发送的素材归档。序号小的、先发的排在下面。"""
    schema(con,circle)
    nums=numbers(con,circle)
    result=[]
    query=("SELECT m.id,m.source,m.kind,m.state,m.created,m.job,m.scheduled,m.published,m.reason,s.value "
           "FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
           "WHERE m.circle=? AND m.state='published'"+LOCAL_SQL)
    params=[circle]
    if day is not None:
        import datetime
        import post_schedule
        try:
            date=datetime.date.fromisoformat(str(day))
        except ValueError:
            raise ValueError('历史记录日期无效') from None
        begin=datetime.datetime.combine(date,datetime.time.min,post_schedule.TZ)
        query+=" AND m.published>=? AND m.published<?"
        params.extend((int(begin.timestamp()),int((begin+datetime.timedelta(days=1)).timestamp())))
    for r in con.execute(query+" ORDER BY m.published DESC,m.id DESC LIMIT ? OFFSET ?",(*params,limit,offset)):
        value=json.loads(r[9])
        result.append({**value,'source':r[1],'id':r[0],'number':nums.get(r[0]) or '','suggested_kind':r[2],'material_state':r[3],'imported':r[4],'published_at':r[7]})
    return result

def skip(con,circle,ident):
    schema(con,circle)
    import manual_schedule
    manual_schedule.schema(con)
    changed=con.execute(
        "UPDATE material_catalog AS m SET state='deleted',reason='管理员跳过' "
        "WHERE m.circle=? AND m.id=? AND m.state='pending' AND COALESCE(m.job,'')='' "
        "AND COALESCE(m.published,0)=0"+UNRESERVED,(circle,ident))
    if changed.rowcount!=1:
        raise ValueError('素材已排期、已发布或当前不可跳过，请刷新素材库')
    row=con.execute('SELECT source,digest FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    block(con,circle,row[0],row[1])
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'跳过素材','material':ident,'source':row[0],'result':'已跳过'},ensure_ascii=False)))
    return {'saved':True}

def unskip(con,circle,ident):
    # 撤销：不管是跳过、有争议还是审核不通过，都回到待发布。
    schema(con,circle);row=con.execute('SELECT state,job FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    if row[0] not in ('skipped','disputed','rejected'):raise ValueError('这条素材不需要撤销')
    stored=con.execute("SELECT s.value FROM material_catalog m JOIN hot_sources s "
                       "ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.id=?",
                       (circle,ident)).fetchone()
    if stored:_require_matching_school(con,circle,json.loads(stored[0]).get('content'))
    con.execute("UPDATE material_catalog SET state='pending',reason='',job=NULL,scheduled=NULL WHERE circle=? AND id=?",(circle,ident))
    # 之前没占号的，撤销后补一个排在本列末尾
    row=con.execute('SELECT kind,number,source FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if row and not row[1]:con.execute('UPDATE material_catalog SET number=?,number_kind=? WHERE circle=? AND id=?',(next_number(con,circle,row[0],row[2]),row[0],circle,ident))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'撤销跳过','material':ident,'result':'已恢复'},ensure_ascii=False)))
    return {'saved':True}

def edit(con,circle,ident,content):
    """改素材正文。只改内容，不动编号和状态；发帖时用的是改后的内容。"""
    schema(con,circle)
    text=str(content or '').strip()
    if not text:raise ValueError('内容不能为空')
    if len(text)>6000:raise ValueError('内容最多 6000 字')
    row=con.execute('SELECT source,state FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    if row[1]!='pending':raise ValueError('只有待发布的素材才能编辑')
    src=row[0]
    got=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,src)).fetchone()
    if not got:raise ValueError('找不到原始素材')
    value=json.loads(got[0])
    # 正文就存在 hot_sources.value 里，pending_pool() 读的也是这份，
    # 所以改完不用再同步别的地方，发帖自然用新内容。
    # 第一次改的时候把原文留一份，之后再改也不会把原文覆盖掉。
    if text==value.get('content'):
        return {'saved':True,'edited_at':value.get('edited_at')}
    if 'original_content' not in value:value['original_content']=value.get('content','')
    value['content']=text
    value['edited_at']=int(time.time())
    con.execute('UPDATE hot_sources SET value=? WHERE circle=? AND id=?',(json.dumps(value,ensure_ascii=False),circle,src))
    con.execute('UPDATE material_catalog SET digest=? WHERE circle=? AND source=?',(fingerprint(value),circle,src))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',value['edited_at'],json.dumps({'action':'编辑素材','material':ident,'result':'已保存'},ensure_ascii=False)))
    return {'saved':True,'edited_at':value['edited_at']}

def restore(con,circle,ident):
    """退回编辑前的原文，把编辑痕迹一起抹掉。"""
    schema(con,circle)
    row=con.execute('SELECT source,state FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    if row[1]!='pending':raise ValueError('只有待发布的素材才能恢复')
    src=row[0]
    got=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,src)).fetchone()
    if not got:raise ValueError('找不到原始素材')
    value=json.loads(got[0])
    original=value.get('original_content')
    if not original:raise ValueError('这条素材没有可恢复的原文')
    value['content']=original
    value.pop('original_content',None)
    value.pop('edited_at',None)
    con.execute('UPDATE hot_sources SET value=? WHERE circle=? AND id=?',(json.dumps(value,ensure_ascii=False),circle,src))
    con.execute('UPDATE material_catalog SET digest=? WHERE circle=? AND source=?',(fingerprint(value),circle,src))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'恢复原文','material':ident,'result':'已恢复'},ensure_ascii=False)))
    return {'saved':True,'restored':True}

def claim(con,circle,source,job):
    # 一旦进了草稿就离开待用池，状态标成 drafted，排期不会再碰它
    cur=con.execute("UPDATE material_catalog SET job=?,state='drafted' WHERE circle=? AND source=? AND state='pending' AND job IS NULL",(job,circle,source))
    if cur.rowcount!=1:raise ValueError('素材已跳过或被其他任务使用，请重新选材')

def drop_fingerprint(con,uid):
    # 草稿作废（撤销 / 过期 / 拒收 / 跳过）时，把它生成时占的正文指纹退掉。
    # 生成那一刻就写了指纹，草稿后来没发出去，那段文字却永远被判「重复」，
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='content_fingerprints'").fetchone():
        con.execute('DELETE FROM content_fingerprints WHERE id=?',(str(uid),))

def release(con,circle,job,hold_until=None,reason=None,force=False):
    # 撤单、过期、被拦下来的：素材退回待用池，编号和采集时间都不动。
    # 只退 drafted 的 —— 已经发出去的（published）、判过争议的（disputed）不能退。
    # force=True 只给发布口用：老队列里偶尔有 state='pending' 但 job 已占住的行。
    clause="state IN ('pending','drafted')" if force else "state='drafted'"
    if hold_until:
        con.execute("UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL,hold_until=?,reason=? WHERE circle=? AND job=? AND "+clause,
                    (int(hold_until),str(reason or ''),circle,job))
    else:
        con.execute("UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL WHERE circle=? AND job=? AND "+clause,(circle,job))
    drop_fingerprint(con,job)
    # 先保存退回结果，再释放本校排期占位。
    con.commit()
    try:
        import content_usage
        content_usage.release(job)
    except Exception:
        pass

def pending_pool(con,circle,kind,mixed=False,source_id=None,allow_history=False):
    """Return this school's own eligible anonymous texts only."""
    if kind != 'anonymous' or not circle:
        return []
    schema(con,circle)
    now=int(time.time())
    params=[circle,now]
    source_filter=''
    if source_id is not None:
        source_filter=' AND m.source=?'
        params.append(str(source_id))
    rows=con.execute(
        "SELECT m.source,m.digest,s.value FROM material_catalog m "
        "JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
        "WHERE m.circle=? AND m.state='pending' AND m.job IS NULL "
        "AND COALESCE(m.published,0)=0 AND COALESCE(m.hold_until,0)<=?"
        +LOCAL_SQL+source_filter+
        " ORDER BY CASE WHEN m.number>0 THEN m.number ELSE 2147483647 END,m.id ASC LIMIT 240",
        params).fetchall()
    return [{**json.loads(raw),'id':source,'digest':digest or ''} for source,digest,raw in rows]


def counts_today(con,circle,now=None):
    now=int(now or time.time());date=datetime.datetime.fromtimestamp(now,TZ).date();start=int(datetime.datetime.combine(date,datetime.time(),TZ).timestamp())
    return {'anonymous':con.execute(
        "SELECT count(*) FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
        "WHERE m.circle=? AND m.created>=? AND m.state NOT IN ('skipped','deleted')"+LOCAL_SQL,(circle,start)).fetchone()[0]}
