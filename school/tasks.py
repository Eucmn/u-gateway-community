import json,secrets,time
DEFAULT_PROMPT='从当前学校已有的帖子素材中选取适合的内容，原样优先，必要时轻改。人设仅作选材和账号匹配参考，不用于编造帖子。没有额外规则时按此默认执行。'
LEGACY_DEFAULT_PROMPT='根据所选账号的人设，生成适合当前社区的日常讨论。校园事实仅引用本社区资料；没有依据时使用不涉及具体校情的通用话题。禁止广告、重复内容、冒充真实个人经历。根据正文选择一个合适分区，不跨分区重复发布。'
def boards(session,circle):
    r=session.core('/circle/show/v21',{'circle_id':circle,'with_share':0})
    if r.get('status')!=100000:raise ValueError('读取圈子分区失败')
    return [b for section in (r.get('data') or {}).get('sections',[]) if section.get('sectionType')==1 for b in section.get('boardList',[])]
def handle(session,con,circle,body):
    con.execute('CREATE TABLE IF NOT EXISTS posting_tasks(id TEXT PRIMARY KEY,circle TEXT,actor TEXT,value TEXT,created INTEGER)')
    # 建表是写语句；后面的 boards() 要调平台，先提交。
    con.commit()
    action=body.get('action','list')
    if action=='list':
        return {'items':[dict(id=r[0],actor=r[1],**json.loads(r[2]),created=r[3]) for r in con.execute('SELECT id,actor,value,created FROM posting_tasks WHERE circle=? ORDER BY created DESC',(circle,))]}
    if action in {'enable','pause'}:
        uid=str(body.get('id',''));row=con.execute('SELECT actor,value FROM posting_tasks WHERE id=? AND circle=?',(uid,circle)).fetchone()
        if not row:raise ValueError('任务不存在')
        value=json.loads(row[1])
        if action=='enable':pass
        value['state']='enabled' if action=='enable' else 'paused'
        con.execute('UPDATE posting_tasks SET value=? WHERE id=? AND circle=?',(json.dumps(value,ensure_ascii=False),uid,circle))
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',int(time.time()),'启用待审核草稿任务' if action=='enable' else '暂停发帖任务'))
        return {'saved':True,'state':value['state']}
    options=boards(session,circle)
    if action=='boards':return {'items':options,'anonymous_whitelist':'unverified'}
    if action!='create':raise ValueError('任务操作不支持')
    r=session.core('/circle/bump/user/list/v20',{'circle_id':circle,'query_type':2})
    if r.get('status')!=100000:raise ValueError('账号授权失效')
    valid={str(u['userId']) for u in r['data']['list']}
    selected=list(dict.fromkeys(str(x) for x in body.get('actors',[])))
    if not selected or len(selected)>21 or any(x not in valid for x in selected):raise ValueError('请选择当前圈子的有效账号')
    chosen=list(dict.fromkeys(str(x) for x in body.get('boards',[])))
    kind=body.get('kind','normal')
    if kind not in {'normal','anonymous'}:raise ValueError('任务类型无效')
    allowed={str(b['boardId']) for b in options if bool(b.get('anonymous'))==(kind=='anonymous')}

    if not chosen or any(x not in allowed for x in chosen):raise ValueError('请选择有效的圈子动态分区')
    title=str(body.get('title') or '日常发帖').strip();prompt=str(body.get('prompt') or '').strip() or DEFAULT_PROMPT
    daily=int(body.get('daily_limit',1));interval=int(body.get('interval',120))
    if not title or len(title)>100 or not 1<=daily<=50 or not 1<=interval<=1440:raise ValueError('请检查任务名称、每日数量和间隔')
    if daily>(1 if kind=='anonymous' else 3):raise ValueError('普通账号每天最多3条，匿名账号每晚最多1条')
    if len(prompt)>5000:raise ValueError('内容要求过长')
    now=int(time.time());ids=[]
    for actor in selected:
        uid=secrets.token_hex(12)
        ready=True
        value={'kind':kind,'title':title,'boards':chosen,'daily_limit':daily,'interval':interval,'prompt':prompt,
               'review':bool(body.get('review',True)),'state':'draft' if ready else 'needs_persona','rule_version':'source-default-v2','anonymous_daily_limit':1,
               'anonymous_start':'19:00','anonymous_whitelist':'unverified'}
        con.execute('INSERT INTO posting_tasks VALUES(?,?,?,?,?)',(uid,circle,actor,json.dumps(value,ensure_ascii=False),now));ids.append(uid)
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',now,'新增发帖草稿任务：'+str(len(ids))+' 个'))
    return {'created':ids,'execution_enabled':False}


def requirements(value):
    prompt=str(value.get('prompt') or '').strip()
    return '' if prompt in {'',DEFAULT_PROMPT,LEGACY_DEFAULT_PROMPT} else prompt

def _authors(value):
    """白名单拆成集合。中文逗号、英文逗号、换行都算分隔符。"""
    return {x.strip() for x in str(value or '').replace('，',',').replace('\n',',').split(',') if x.strip()}

_NAME_CACHE={}
def _actor_name(session,circle,actor):
    """发帖账号的昵称。5 分钟缓存；只有真的碰到受保护板块才会查。"""
    now=time.time();hit=_NAME_CACHE.get(circle)
    if hit and now-hit[0]<300:return hit[1].get(str(actor),'')
    try:
        import anonymous_identity
        table={str(u.get('userId')):str(u.get('userName') or '') for u in anonymous_identity.users(session,circle)}
    except Exception:
        table={}
    _NAME_CACHE[circle]=(now,table)
    return table.get(str(actor),'')

def default_task(session,con,circle,actor,kind='normal',*,board_options=None):
    if board_options is None:board_options=boards(session,circle)
    row=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(circle,'move')).fetchone()
    policy=json.loads(row[0]) if row else {};protected=policy.get('boards',{})
    # 「保护」＝这个板块只允许白名单（allowed_authors）里的账号发帖。
    # 白名单为空＝谁都不能发；白名单里有这个账号（昵称或 ID）＝可以发。
    # 所以受保护板块不能一律排除，要看发帖账号在不在白名单里。
    _name=''
    def _usable(b):
        nonlocal _name
        cfg=protected.get(str(b['boardId'])) or {}
        if not cfg.get('protected'):return True
        authors=_authors(cfg.get('allowed_authors'))
        if not authors:return False
        if not _name:_name=_actor_name(session,circle,actor)
        return str(actor) in authors or (bool(_name) and _name in authors)
    chosen=[str(b['boardId']) for b in board_options if bool(b.get('anonymous'))==(kind=='anonymous') and b.get('boardName')!='通知' and _usable(b)]
    if not chosen:raise ValueError('没有可用于普通发帖的动态分区')
    _posting=__import__('activity').cfg(con,circle,'posting')
    # 匿名没有单账号限制，这里的数字就是每日上限
    _limit=int(_posting.get('anonymous_daily_limit',__import__('anonymous_rotation').DEFAULT_PER_NIGHT)) if kind=='anonymous' else 3
    return {'kind':kind,'title':'默认发帖','boards':chosen,'daily_limit':_limit,'interval':120,'prompt':DEFAULT_PROMPT,'review':_posting.get('anonymous_review' if kind=='anonymous' else 'normal_review',kind=='anonymous'),'state':'enabled','rule_version':'source-default-v2','default':True}

def resolve(session,con,circle,task_id,*,known_users=None,board_options=None):
    con.execute('CREATE TABLE IF NOT EXISTS posting_tasks(id TEXT PRIMARY KEY,circle TEXT,actor TEXT,value TEXT,created INTEGER)')
    # 建表是写语句；下面要调平台和取默认分区，先提交，别把写锁带过去。
    con.commit()
    row=con.execute('SELECT actor,value FROM posting_tasks WHERE id=? AND circle=?',(task_id,circle)).fetchone()
    if row:return row[0],json.loads(row[1])
    kind='anonymous' if task_id.startswith('default:anonymous:') else 'normal'
    prefix='default:'+kind+':'
    if not task_id.startswith(prefix):raise ValueError('任务不存在')
    configured=[json.loads(r[0]) for r in con.execute('SELECT value FROM posting_tasks WHERE circle=?',(circle,))]
    if any(x.get('kind','normal')==kind for x in configured):raise ValueError('已有普通任务，请使用已配置任务')
    actor=task_id[len(prefix):]

    if known_users is None:
        users=session.core('/circle/bump/user/list/v20',{'circle_id':circle,'query_type':2})
        known_users=(users.get('data') or {}).get('list',[]) if users.get('status')==100000 else []
    if actor not in {str(x['userId']) for x in known_users}:raise ValueError('默认任务账号不属于当前圈子')
    return actor,default_task(session,con,circle,actor,kind,board_options=board_options)

def effective_normal(session,con,circle,users,kind='normal'):
    con.execute('CREATE TABLE IF NOT EXISTS posting_tasks(id TEXT PRIMARY KEY,circle TEXT,actor TEXT,value TEXT,created INTEGER)')
    saved=[dict(id=r[0],actor=r[1],**json.loads(r[2])) for r in con.execute('SELECT id,actor,value FROM posting_tasks WHERE circle=?',(circle,))]
    normal=[x for x in saved if x.get('kind','normal')==kind]

    normal=[x for x in normal if str(x.get('actor'))!=str(session.uid)]
    # 勾了「不参与自动发帖」的账号不进序列。匿名发帖和人设无关，不受这个开关影响。
    skip=muted_actors(con,circle) if kind=='normal' else set()
    if skip:normal=[x for x in normal if str(x.get('actor')) not in skip]
    if normal:return [x for x in normal if x.get('state')=='enabled']
    # Explicit paused/draft tasks suppress fallback; no task configuration means defaults.
    return [dict(id='default:'+kind+':'+str(u['userId']),actor=str(u['userId']),default=True) for u in users if str(u['userId']) not in skip]


def muted_actors(con,circle):
    """被勾了「不参与自动发帖」的账号。只存勾上的，取消就删行。"""
    con.execute('CREATE TABLE IF NOT EXISTS posting_mutes(circle TEXT,identity TEXT,PRIMARY KEY(circle,identity))')
    return {r[0] for r in con.execute('SELECT identity FROM posting_mutes WHERE circle=?',(circle,))}

def set_muted(con,circle,actor,on):
    con.execute('CREATE TABLE IF NOT EXISTS posting_mutes(circle TEXT,identity TEXT,PRIMARY KEY(circle,identity))')
    if on:con.execute('INSERT OR IGNORE INTO posting_mutes VALUES(?,?)',(circle,actor))
    else:con.execute('DELETE FROM posting_mutes WHERE circle=? AND identity=?',(circle,actor))
