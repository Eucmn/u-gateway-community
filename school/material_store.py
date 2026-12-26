"""Ordered school-local material library with 30-day duplicate protection."""
import datetime,hashlib,json,re,time
import material_priority
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')

def normalize(text):return re.sub(r'\W+','',str(text)).casefold()
# 短句换个说法意思没变，比如「一跟异形说话就紧张」和「和异形说话就会很紧张」。
# 去掉这层虚词再比，能挡住跨圈子重复搬运的同一句话，又不误伤真正不同的问题。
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
    con.execute('CREATE TABLE IF NOT EXISTS material_imports(circle TEXT,day TEXT,value TEXT,PRIMARY KEY(circle,day))')
    con.execute('CREATE TABLE IF NOT EXISTS hot_sources(circle TEXT,id TEXT,value TEXT,PRIMARY KEY(circle,id))')
    if circle:
        import_local_history(con,circle)
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='source_content_reviews'").fetchone():
            # 只挑还没进 hot_sources 的那些：交给 SQL 用主键判重，
            # 不再整表读出来逐条 INSERT OR IGNORE（大库每次几百毫秒）。
            for ident,kind,raw,stamp in con.execute("SELECT r.source,r.kind,r.value,r.updated FROM source_content_reviews r WHERE r.circle=? AND r.decision='user_approved' AND NOT EXISTS(SELECT 1 FROM hot_sources h WHERE h.circle=r.circle AND h.id=r.source)",(circle,)).fetchall():
                value=json.loads(raw);value.update(suggested_kind=kind,preferred_kind=kind,collected=stamp,source_type='huyou',classification_reason='管理员已认可内容')
                con.execute('INSERT OR IGNORE INTO hot_sources VALUES(?,?,?)',(circle,ident,json.dumps(value,ensure_ascii=False)))
        # Preserve old stored material and original provenance, rather than replacing it.
        # 同上：2.4 万条素材里绝大多数早就建过目录行，只把缺的那几条捞出来即可。
        rows=con.execute("SELECT s.id,s.value FROM hot_sources s WHERE s.circle=? AND NOT EXISTS(SELECT 1 FROM material_catalog m WHERE m.circle=s.circle AND m.source=s.id) ORDER BY json_extract(s.value,'$.collected'),s.id",(circle,)).fetchall()
        for ident,raw in rows:
            value=json.loads(raw);kind=value.get('suggested_kind') or value.get('preferred_kind')
            if kind not in {'normal','anonymous'}:kind='anonymous' if value.get('source_anonymous') is True else 'normal'
            stamp=int(value.get('collected') or time.time())
            # 入库即审：老库补目录时也不能绕过敏感内容这一道。
            import subject_policy
            status,reason=subject_policy.temporal(value)
            state={'pass':'pending','review':'disputed','block':'skipped'}[status]
            try:
                import subject_policy
                hit=subject_policy.sensitive_reason(value.get('content',''))
                if hit:state='skipped';reason='敏感内容（%s）：%s'%(hit[1],hit[2])
            except Exception:
                pass
            con.execute('INSERT OR IGNORE INTO material_catalog(circle,source,kind,state,reason,digest,created,last_seen) VALUES(?,?,?,?,?,?,?,?)',(circle,str(ident),kind,state,reason,fingerprint(value),stamp,stamp))

def import_local_history(con,circle):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='history_material_pool'").fetchone():
        return
    con.execute('CREATE TABLE IF NOT EXISTS material_migrations(circle TEXT,name TEXT,PRIMARY KEY(circle,name))')
    rows=con.execute(
        "SELECT h.source_feed,h.kind,h.code,h.content,h.inserted_at,h.source_at_ms "
        "FROM history_material_pool h WHERE h.circle=? AND h.state='staged' "
        "AND NOT EXISTS(SELECT 1 FROM material_migrations m WHERE m.circle=h.circle AND m.name='history-source:'||h.source_feed) "
        "ORDER BY h.source_at_ms,h.serial",(circle,)).fetchall()
    for ident,kind,code,content,stamp,source_at in rows:
        value={'content':content,'suggested_kind':kind,'source_anonymous':kind=='anonymous',
               'source_circle_id':str(circle),'source_type':'local_history','material_review_approved':True,
               'local_history_code':code,'local_history_source_at_ms':source_at,'collected':stamp}
        claimed=con.execute('INSERT OR IGNORE INTO material_migrations VALUES(?,?)',(circle,'history-source:'+ident))
        if claimed.rowcount:add(con,circle,ident,value,now=int(time.time()))


def reconcile_approved(con,circle):
    con.execute('CREATE TABLE IF NOT EXISTS material_migrations(circle TEXT,name TEXT,PRIMARY KEY(circle,name))')
    if con.execute('SELECT 1 FROM material_migrations WHERE circle=? AND name=?',(circle,'approved-initial-import')).fetchone():return
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='source_content_reviews'").fetchone():
        for ident,kind,stamp in con.execute("SELECT source,kind,updated FROM source_content_reviews WHERE circle=? AND decision='user_approved'",(circle,)).fetchall():
            con.execute("UPDATE material_catalog SET kind=?,created=max(created,?),reason='管理员已认可内容' WHERE circle=? AND source=? AND state='pending' AND job IS NULL",(kind,stamp,circle,ident))
    con.execute('INSERT INTO material_migrations VALUES(?,?)',(circle,'approved-initial-import'))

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

# V0.96：敏感来源（尺度较大/瓜等离线包标记的）同圈至少隔这么多天发一条。
# 用户要求两道闸：入库时严格审（离线包已人工审过），发的时候不能天天发。
SENSITIVE_DAYS=3

def duplicate(con,circle,value,now=None):
    now=int(now or time.time());text=normalize(value.get('content',''));digest=fingerprint(value);short=core(value.get('content',''))
    # 只看 30 天内进来的、或者 30 天内发过的。更早的不再拦，同样的内容可以重新用。
    # 老记录不删，只是不参与比对，历史记录和已发送清单都还在。
    since=now-DEDUP_DAYS*86400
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
            if d.get('result') not in {'submitted','verified','unknown','submitting'}:continue
            old=normalize(d.get('content',''))
            if text and old and (text==old or (min(len(text),len(old))>=16 and SequenceMatcher(None,text,old).ratio()>=.9) or (len(short)>=6 and short==core(d.get('content','')))):return 'published-history'
    return None

def add(con,circle,ident,value,now=None,check_dup=True,*,ready_original=False):
    now=int(now or time.time());schema(con);ident=str(ident)
    value=dict(value)
    if value.get('source_type')=='local_channel':
        try:_until=int(value.get('source_valid_until') or 0)
        except (TypeError,ValueError):_until=0
        if _until and now>=_until:return 'expired'
    from subject_policy import strip_today_title
    original_text=value.get('content')
    import club_material
    if club_material.reason(value,circle):return 'blocked'
    clean=strip_today_title(original_text)
    if clean and clean!=str(original_text or '').strip():value['content']=clean
    from subject_policy import region_reason
    region_error = region_reason(con,circle,dict(value, source=ident))
    # 第一道检查：素材进库时就按现有敏感规则过一遍，命中直接不进待用池。
    # 不做永久黑名单，圈主以后想恢复还能在「已跳过」里找回来。
    try:
        import subject_policy
        hit=subject_policy.sensitive_reason(value.get('content',''))
        if hit:
            value['usable']=False
            value['why']=hit[0]
            value['classification_reason']='敏感内容（%s）：%s'%(hit[1],hit[2])
        hard=subject_policy.gaokao_window_reason(value, now) or subject_policy.vocational_tier_reason(con,circle,value)
        if hard:
            value['usable']=False
            value['why']='gaokao_window' if subject_policy.gaokao_window_reason(value, now) else 'level'
            value['classification_reason']=hard
    except Exception:
        pass
    if region_error:
        value.update(usable=False, why='region_mismatch', classification_reason=region_error)
    try:
        import subject_policy
        if subject_policy.generic_material(dict(value, source=ident)):
            building=subject_policy.specific_building_reason(value.get('content',''))
            if building:
                value.update(usable=False, why='specific_building', classification_reason=building)
    except Exception:
        pass
    if blocked(con,circle,ident,fingerprint(value)):return 'blocked'
    old=con.execute('SELECT id FROM material_catalog WHERE circle=? AND source=?',(circle,ident)).fetchone()
    if old:
        con.execute('UPDATE material_catalog SET last_seen=? WHERE circle=? AND source=?',(now,circle,ident));return 'existing'
    # V0.96：check_dup=False 供离线审稿的素材包批量入库用——查重已在离线阶段
    # 做过（跨表去重 + 与现有全量素材比对），30 天窗口的逐条扫描在这里太慢。
    if check_dup and duplicate(con,circle,value,now):return 'duplicate'
    kind=value.get('suggested_kind') or ('anonymous' if value.get('source_anonymous') is True else 'normal')
    # 原帖就是匿名发的，一定走匿名序列，不允许流到普通帖队列
    if value.get('source_anonymous') is True:kind='anonymous'
    # 频道采集第一步只进待审核，不进入可排期池，也不占 J 号。
    from subject_policy import temporal
    status,mismatch=temporal({**value,'kind':kind},now)
    if mismatch and (status=='block' or value.get('usable') is not False):
        state='skipped' if status=='block' else 'disputed'
        value['classification_reason']=mismatch
    elif value.get('source_type')=='local_channel' or value.get('channel_review_required'):
        state='disputed'
        value['material_review_approved']=False
    # 通用素材包（tdoc-/package/huyou）被 AI 判无信息量时直接跳过，不再进人工审核。
    elif value.get('usable') is False:
        generic = str(value.get('source_type') or '') in ('package', 'huyou') or str(ident).startswith('tdoc-')
        state='skipped' if generic else ('disputed' if str(value.get('why') or '')=='other' else 'skipped')
    else:
        state='disputed' if material_priority.category(value)=='original' and not ready_original else 'pending'
        if state=='disputed':value['material_review_approved']=False
    con.execute('INSERT INTO hot_sources VALUES(?,?,?) ON CONFLICT(circle,id) DO UPDATE SET value=excluded.value',(circle,ident,json.dumps(value,ensure_ascii=False)))
    con.execute('INSERT INTO material_catalog(circle,source,kind,state,digest,created,last_seen,reason) VALUES(?,?,?,?,?,?,?,?)',(circle,ident,kind,state,fingerprint(value),now,now,str(value.get('classification_reason') or '')[:500]))
    # 只有能用的才占号；跳过和有争议的不占
    if state in ('pending','drafted'):
        con.execute('UPDATE material_catalog SET number=?,number_kind=? WHERE circle=? AND source=?',(next_number(con,circle,kind,ident),kind,circle,ident))
    return 'skipped' if state=='skipped' else 'added'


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
    """学校名，用来取素材编号前缀。

    本校库里如果有 schools 表就直接读（老学校都有，快）；
    新学校的库里没有这张表，改读登记库，用 tenants.circle 关联 —— circle 不一定等于学校编号。
    两边都取不到就返回空串，前缀退化成 XX。
    """
    try:
        row=con.execute('SELECT name FROM schools WHERE id=?',(circle,)).fetchone()
        if row and row[0]:return row[0]
    except Exception:
        pass
    try:
        import registry
        with registry.connect() as reg:
            row=reg.execute('SELECT s.name FROM schools s JOIN tenants t ON t.school=s.id WHERE t.circle=?',(circle,)).fetchone()
            if not row:row=reg.execute('SELECT name FROM schools WHERE id=?',(circle,)).fetchone()
            if row and row[0]:return row[0]
    except Exception:
        pass
    return ''

def prefix(con,circle):
    """圈子前缀，两个大写字母。优先用登记库固定代码，取不到再按校名首字母兜底。"""
    try:
        import registry
        with registry.connect() as reg:
            row=reg.execute("SELECT code FROM school_material_codes WHERE school=? OR circle=? "
                            "ORDER BY CASE WHEN school=? THEN 0 ELSE 1 END LIMIT 1",
                            (str(circle),str(circle),str(circle))).fetchone()
        if row and re.fullmatch("[A-Z]{2}",str(row[0] or "")):
            return str(row[0])
    except Exception:
        pass
    out=''
    for ch in school_name(con,circle) or '':
        if '一'<=ch<='鿿':out+=_initial(ch)
        elif ch.isascii() and ch.isalpha():out+=ch.upper()
        else:break
        if len(out)>=2:break
    return out or 'XX'

def numbers(con,circle):
    """素材编号：圈子前缀 + 普通 00001 起 / 匿名 N00001 起，各自按采集先后编。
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


def recent_package_duplicate(con,circle,value,now):
    return con.execute(
        "SELECT 1 FROM material_catalog WHERE circle=? AND digest=? AND "
        "(created>=? OR published>=?) LIMIT 1",
        (circle,fingerprint(value),now-30*86400,now-30*86400)).fetchone() is not None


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


def expire_auto_sources(con,circle,now):
    con.execute('''UPDATE material_catalog AS m SET state='skipped',reason='原帖超过 7 天'
        WHERE m.circle=? AND m.state='pending' AND m.job IS NULL AND EXISTS (
            SELECT 1 FROM hot_sources s WHERE s.circle=m.circle AND s.id=m.source
              AND json_extract(s.value,'$.source_published_at') BETWEEN 1 AND ?
        )''',(circle,now-7*86400-1))


def maintain_library(con,circle):
    schema(con,circle)
    reconcile_approved(con,circle)
    import manual_schedule,subject_policy
    manual_schedule.schema(con)
    subject_policy.sweep(con,circle)
    expire_auto_sources(con,circle,int(time.time()))

def pending_counts(con,circle,*,maintain=True):
    if maintain:
        schema(con)
        import subject_policy
        subject_policy.sweep(con,circle)
        expire_auto_sources(con,circle,int(time.time()))
    now=int(time.time())
    return {kind:con.execute("SELECT count(*) FROM material_catalog WHERE circle=? AND kind=? AND state='pending' AND COALESCE(hold_until,0)<=?",(circle,kind,now)).fetchone()[0] for kind in ['normal','anonymous']}

SOURCE_CATEGORY_SQL=("CASE json_extract(s.value,'$.source_type') "
                     "WHEN 'local_history' THEN 'history' WHEN 'local_original' THEN 'original' WHEN 'local_channel' THEN 'channel' ELSE 'regular' END")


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
    if maintain:
        schema(con,circle);reconcile_approved(con,circle)
        import manual_schedule
        manual_schedule.schema(con)
        subject_policy.sweep(con,circle)
    order_history=topic=='local-history'
    order_channel=topic=='local-channel'
    order_collected=topic=='local-collected'
    if order_history:
        clause=(" AND "+SOURCE_CATEGORY_SQL+"='history'"
                " AND COALESCE(m.published,0)=0 AND (m.state IN ('pending','drafted')"
                " OR (m.state='skipped' AND m.reason LIKE '管理员%'))")
        topic=None
    elif order_channel:
        clause=(" AND "+SOURCE_CATEGORY_SQL+"='channel'"
                " AND COALESCE(m.published,0)=0 AND (m.state IN ('pending','drafted')"
                " OR (m.state='skipped' AND m.reason LIKE '管理员%'))")
        topic=None
    elif order_collected:
        clause=(" AND "+SOURCE_CATEGORY_SQL+" IN ('history','channel')"
                " AND m.state='pending' AND COALESCE(m.published,0)=0 AND m.job IS NULL")
        topic=None
    else:
        clause=" AND (m.state='pending' OR (m.state='skipped' AND m.reason LIKE '管理员%'))"
        clause+=UNRESERVED+" AND COALESCE(m.published,0)=0"
    params=[circle]
    if category is not None:
        clause+=' AND '+SOURCE_CATEGORY_SQL+'=?'
        params.append(category)
    if kind in ('normal','anonymous'):
        clause+=' AND m.kind=?'
        params.append(kind)
    if topic:
        if topic not in {'daily',*(key for key,_ in POST_TOPICS)}:
            raise ValueError('素材分类无效')
        con.create_function('post_material_topic',1,post_topic,deterministic=True)
        clause+=" AND post_material_topic(json_extract(s.value,'$.content'))=?"
        params.append(topic)
    order = "m.number ASC,m.id ASC" if category=="original" else "CASE m.state WHEN 'pending' THEN 0 WHEN 'drafted' THEN 1 WHEN 'disputed' THEN 2 WHEN 'rejected' THEN 3 ELSE 4 END, m.id ASC"
    if order_history:order="COALESCE(json_extract(s.value,'$.history_approved_at'),m.moved_at) DESC,m.id DESC"
    elif order_channel:order="COALESCE(json_extract(s.value,'$.source_publish_at'),'') DESC,m.id DESC"
    elif order_collected:order=("CASE WHEN json_extract(s.value,'$.local_history_code') IS NULL THEN 1 ELSE 0 END,"
                                "CAST(substr(json_extract(s.value,'$.local_history_code'),-4) AS INTEGER) ASC,"
                                "json_extract(s.value,'$.local_history_code') ASC,m.id ASC")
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
        if order_history and not item.get('job'):
            item['history_reserved']=bool(con.execute(
                "SELECT 1 FROM manual_material_schedule WHERE circle=? AND material=?",
                (circle,str(item['id']))).fetchone())
        if item.get('job') and con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone():
            job=con.execute('SELECT state,value FROM posting_queue WHERE circle=? AND id=?',(circle,item['job'])).fetchone()
            if job:item.update(job_state=job[0],send_detail=json.loads(job[1]).get('send_detail',''))
    return result

def pending_review(con,circle,category=None,limit=None,offset=0):
    """待审核：自动抓来但判断有争议的素材。不编号、不进队列，等人判断。"""
    schema(con,circle)
    query="SELECT m.id,m.kind,m.state,m.created,s.value,m.reason FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.state='disputed'"
    params=[circle]
    if category is not None:
        query+=" AND "+SOURCE_CATEGORY_SQL+"=?"
        params.append(category)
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
        number='' if value.get('source_type')=='local_channel' else head+('N' if kind=='anonymous' else '')+tag
        result.append({**value,'id':r[0],'suggested_kind':kind,'material_state':r[2],
                       'imported':r[3],'number':number,
                       'review_category':category,'review_anonymous_locked':locked,'review_reason':r[5]})
    return result

def allocate_history_code(con,circle,ident,kind):
    import registry
    with registry.connect() as reg:
        entry=reg.execute("SELECT code FROM school_material_codes WHERE circle=?",(circle,)).fetchone()
    if not entry or not re.fullmatch(r'[A-Z]{2}',str(entry[0])):
        raise ValueError('本圈尚未登记往年素材编号，请联系总后台')
    head=entry[0]+('N' if kind=='anonymous' else '')+'J'
    con.execute("CREATE TABLE IF NOT EXISTS history_code_serials(circle TEXT,kind TEXT,serial INTEGER,PRIMARY KEY(circle,kind))")
    existing=con.execute("SELECT MAX(CAST(substr(json_extract(value,'$.local_history_code'),?) AS INTEGER)) "
                         "FROM hot_sources WHERE circle=? AND json_extract(value,'$.local_history_code') LIKE ?",
                         (len(head)+1,circle,head+'%')).fetchone()[0] or 0
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='history_material_pool'").fetchone():
        reserved=con.execute("SELECT MAX(serial) FROM history_material_pool WHERE circle=? AND kind=?",(circle,kind)).fetchone()[0] or 0
        existing=max(existing,reserved)
    con.execute("INSERT INTO history_code_serials VALUES(?,?,?) ON CONFLICT(circle,kind) "
                "DO UPDATE SET serial=max(serial+1,excluded.serial)",(circle,kind,existing+1))
    serial=con.execute("SELECT serial FROM history_code_serials WHERE circle=? AND kind=?",(circle,kind)).fetchone()[0]
    con.execute("UPDATE hot_sources SET value=json_set(value,'$.local_history_code',?) WHERE circle=? "
                "AND id=(SELECT source FROM material_catalog WHERE circle=? AND id=?)",
                (head+str(serial).zfill(4),circle,circle,ident))


def _require_matching_school(con,circle,content):
    import subject_policy
    violations=subject_policy.school_alias_violations(content,school_name(con,circle))
    if violations:
        raise ValueError('外校简称：'+'、'.join(violations)+'，仅限对应学校发布')


def approve(con,circle,ident,kind,*,human=False):
    """人工判断通过：进指定列，排到该列最后，这时才发号。"""
    schema(con,circle)
    if kind not in ('normal','anonymous'):raise ValueError('只能通过到普通或匿名')
    row=con.execute("SELECT m.state,s.value FROM material_catalog m JOIN hot_sources s "
                    "ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.id=?",(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    if row[0]!='disputed':raise ValueError('这条素材不在待审核里')
    source=json.loads(row[1])
    import subject_policy
    stamp=int(time.time())
    decision,why=subject_policy.temporal(source,stamp)
    if decision=='block' or (decision=='review' and not human):raise ValueError(why)
    if not human and con.execute("SELECT 1 FROM material_catalog WHERE circle=? AND id=? AND reason LIKE '时效待核%'",(circle,ident)).fetchone():
        raise ValueError('时效待核，须人工确认')
    if source.get('source_type')=='local_channel':
        try:_until=int(source.get('source_valid_until') or 0)
        except (TypeError,ValueError):_until=0
        if _until and int(time.time())>=_until:
            raise ValueError('频道采集素材已超过有效期，不能通过')
    _require_matching_school(con,circle,source.get('content'))
    if source.get('source_anonymous') is True and kind!='anonymous':
        raise ValueError('匿名原帖只能审核到匿名素材')
    _category=material_priority.category(source)
    if _category in ('history','channel'):
        if not source.get('local_history_code'):
            allocate_history_code(con,circle,ident,kind)

    # 先算号再改状态，号和列一起落定
    source_id,num=con.execute("SELECT source,number FROM material_catalog WHERE circle=? AND id=?",(circle,ident)).fetchone()
    if human:
        con.execute("UPDATE hot_sources SET value=json_set(value,'$.time_approved',?) WHERE circle=? AND id=?",
                    (subject_policy.approval_key(source.get('content'),stamp),circle,source_id))
    num=num or next_number(con,circle,kind,source_id)
    con.execute("UPDATE material_catalog SET kind=?,state='pending',reason='',number=?,number_kind=COALESCE(number_kind,?),moved_at=? WHERE circle=? AND id=?",(kind,num,kind,int(time.time()),circle,ident))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'待审核通过','material':ident,'to':kind,'result':'已通过'},ensure_ascii=False)))
    con.execute("UPDATE hot_sources SET value=json_set(value,'$.material_review_approved',json('true')) "
                "WHERE circle=? AND id=(SELECT source FROM material_catalog WHERE circle=? AND id=?) "
                "AND json_extract(value,'$.source_type') IN ('local_original','local_history','local_channel')",(circle,circle,ident))
    # 圈主是连着配图一起看过才点通过的，所以这里把图片结论一起放行。
    # 不这么做的话，素材回到队列后又被图片审核拦回待审核，圈主点一辈子也发不出去。
    try:
        import vision,secrets as _s
        _row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,source_id)).fetchone()
        _imgs=(json.loads(_row[0]).get('images') if _row else []) or []
        if _imgs:
            _now=int(time.time())
            con.execute('INSERT INTO image_reviews VALUES(?,?,?,?,?)',
                        (_s.token_hex(12),circle,source_id,json.dumps(
                            {'summary':'圈主人工放行','ocr':'','risk':'allow','kind':'',
                             'reasons':['圈主在素材库点通过'],'confidence':1,'model':'','provider':'',
                             'rule':vision.RULE,'at':_now,'images':_imgs,'source_url':'',
                             'usage':{},'advisory':True,'by_admin':True},ensure_ascii=False),_now))
    except Exception:
        pass
    code=prefix(con,circle)+('N' if kind=='anonymous' else '')+('C' if _category=='original' else '')+str(num).zfill(5)
    if _category in ('history','channel'):
        stamp=int(time.time())
        con.execute("UPDATE hot_sources SET value=json_set(value,'$.history_approved_at',?) WHERE circle=? AND id=?",
                    (stamp,circle,source_id))
        code=con.execute("SELECT json_extract(value,'$.local_history_code') FROM hot_sources WHERE circle=? AND id=?",
                         (circle,source_id)).fetchone()[0] or code
    return {'saved':True,'kind':kind,'number':num,'display_number':code,
            'is_history':_category in ('history','channel'),
            'is_channel':_category=='channel'}

def discard(con,circle,ident):
    """删除：永久消失，不占编号。
    必须连 hot_sources 一起删，否则下一次 schema() 会把它整批补回来。"""
    schema(con,circle)
    row=con.execute('SELECT source,job FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    # 不真删：只把状态标成 deleted。hot_sources 里的原文留着，
    # 这样同一个帖子再被抓到时，add() 认得它、duplicate() 也还能比对内容。
    con.execute("UPDATE material_catalog SET state='deleted',reason='已删除',job=NULL,scheduled=NULL WHERE circle=? AND id=?",(circle,ident))
    if row[1]:
        try:
            import content_usage
            # 本地删除先落库，再去释放共享占位。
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
           "WHERE m.circle=? AND m.state='published'")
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
    # kind 不动，原来是匿名的还回匿名队列，普通的还回普通队列。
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
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'恢复原文','material':ident,'result':'已恢复'},ensure_ascii=False)))
    return {'saved':True,'restored':True}

def move(con,circle,ident,kind):
    """把素材人工挪到另一列。挪过就回不到原来的号，只能排在新列最后。"""
    schema(con,circle)
    if kind not in ('normal','anonymous'):raise ValueError('只能移到普通或匿名')
    row=con.execute('SELECT kind,state FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
    if not row:raise ValueError('素材不存在')
    # 只有正常状态（待发布）的才能移动。跳过、有争议、不通过、待审核的
    # 都还没进正常序列，先撤销或审核通过，回到待发布再说。
    if row[1]!='pending':raise ValueError('只有待发布的素材才能移动')
    if row[0]==kind:raise ValueError('它已经在这一列了')
    # 先算号再改列，否则会把它自己刚占的号算进去
    source_id,num=con.execute("SELECT source,number FROM material_catalog WHERE circle=? AND id=?",(circle,ident)).fetchone()
    num=num or next_number(con,circle,kind,source_id)
    con.execute('UPDATE material_catalog SET kind=?,moved_at=?,number=?,number_kind=COALESCE(number_kind,?) WHERE circle=? AND id=?',(kind,int(time.time()),num,kind,circle,ident))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'移动素材','material':ident,'to':kind,'result':'已移动'},ensure_ascii=False)))
    return {'saved':True,'kind':kind}

def claim(con,circle,source,job):
    # 一旦进了草稿就离开待用池，状态标成 drafted，排期不会再碰它
    cur=con.execute("UPDATE material_catalog SET job=?,state='drafted' WHERE circle=? AND source=? AND state='pending' AND job IS NULL",(job,circle,source))
    if cur.rowcount!=1:raise ValueError('素材已跳过或被其他任务使用，请重新选材')

def drop_fingerprint(con,uid):
    # 草稿作废（撤销 / 过期 / 拒收 / 跳过）时，把它生成时占的正文指纹退掉。
    # 生成那一刻就写了指纹，草稿后来没发出去，那段文字却永远被判「重复」，
    # 同一条素材再也选不中 —— 周口 28 条待用素材被烧掉 27 条就是这个原因。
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
    # 草稿没发出去，把跨校占位一起退掉，别校还能用这条素材/这段正文。
    # 本地退回先落库，再去释放共享库，别攥着本校写锁等它。
    con.commit()
    try:
        import content_usage
        content_usage.release(job)
    except Exception:
        pass

def _attach_usage(con):
    """把共享去重库挂到本校连接上，让 SQL 先把「别校在用」的素材排掉。"""
    try:
        import content_usage
        content_usage.ensure()
        names={r[1] for r in con.execute('PRAGMA database_list')}
        if 'huyou_usage' not in names:
            con.execute('ATTACH DATABASE ? AS huyou_usage',(content_usage.DB,))
        return True
    except Exception:
        return False


def pending_pool(con,circle,kind,mixed=False,source_id=None,allow_history=False):
    # 必须在任何写语句之前挂共享库：SQLite 不允许在事务里 ATTACH。
    attached=_attach_usage(con)
    schema(con,circle)
    import subject_policy
    subject_policy.sweep(con,circle)
    now=int(time.time())
    expire_auto_sources(con,circle,now)
    # 清库维护先落库：下面要读跨校共享库（最多等 5 秒），不能攥着本校写锁陪它。
    con.commit()
    # V0.96：敏感素材 3 天冷却。上一条敏感帖发出未满 SENSITIVE_DAYS 天时，
    # 这一轮不选敏感素材（自动发帖的闸）；普通素材不受影响。
    extra=''
    try:
        last=con.execute("SELECT MAX(m.published) FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.published>0 AND json_extract(s.value,'$.sensitive')=1",(circle,)).fetchone()[0] or 0
        if now-last<SENSITIVE_DAYS*86400:extra=" AND COALESCE(json_extract(s.value,'$.sensitive'),0)=0"
    except Exception:
        pass

    # 再取候选。以前只取最老的 240 条，所有学校看到的都是同一批，很快互相撞车。
    if not allow_history and source_id is None:extra+=" AND COALESCE(json_extract(s.value,'$.source_type'),'')<>'local_original'"
    usage_filter='';params=[circle,kind,now]
    source_filter='' if source_id is None else ' AND m.source=?'
    if source_id is not None:params.append(str(source_id))
    try:
        import content_usage
        if not allow_history and attached and _attach_usage(con):
            usage_filter=(" AND m.digest<>''"
                          " AND NOT EXISTS(SELECT 1 FROM huyou_usage.usage u WHERE u.digest=m.digest AND u.circle<>? AND u.at>=?)"
                          " AND NOT EXISTS(SELECT 1 FROM huyou_usage.claims c WHERE c.digest=m.digest AND c.expires>=?)")
            params+=[str(circle),now-content_usage.WINDOW,now]
    except Exception:
        usage_filter=''
    # 挂不上共享库时只能多取一些再在内存里筛，否则最老的 240 条被别校占完后会误判「素材用完」。
    take=240 if usage_filter else 1200
    def fetch(category=None):
        filter_sql='' if category is None else ' AND '+SOURCE_CATEGORY_SQL+'=?'
        query_params=params if category is None else [*params,category]
        return con.execute("SELECT m.source,m.digest,s.value FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.kind=? AND m.state='pending' AND m.job IS NULL AND COALESCE(m.hold_until,0)<=?"+extra+source_filter+usage_filter+filter_sql+" ORDER BY CASE WHEN m.number>0 THEN m.number ELSE 2147483647 END,m.id ASC LIMIT "+str(take),query_params).fetchall()
    def eligible(rows):
        pool=[{**json.loads(r[2]),'id':r[0],'digest':r[1] or ''} for r in rows]
        try:
            if allow_history:return pool
            return content_usage.pick(pool,circle,now)
        except Exception:
            return pool[:60]
    if not mixed:
        return eligible(fetch())
    return [item for category in ('channel',*material_priority.DEFAULT_ORDER) for item in eligible(fetch(category))]

def counts_today(con,circle,now=None):
    now=int(now or time.time());date=datetime.datetime.fromtimestamp(now,TZ).date();start=int(datetime.datetime.combine(date,datetime.time(),TZ).timestamp())
    return {kind:con.execute("SELECT count(*) FROM material_catalog WHERE circle=? AND kind=? AND created>=? AND state!='skipped'",(circle,kind,start)).fetchone()[0] for kind in ['normal','anonymous']}
