import json,time
import filler_pause as fp

ANONYMOUS_ONLY='单校版仅支持已授权管理员在匿名分区发帖。'

def admin_post(session,actor,kind,task=None):
    return (kind=='anonymous' and session is not None and fp.admin(session,actor)
            and (task is None or task=='default:anonymous:'+str(actor)))

def anonymous_board(board):
    value=board.get('anonymous')
    return value is True or (type(value) is int and value==1)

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
    if action=='pause':
        uid=str(body.get('id',''))
        row=con.execute('SELECT value FROM posting_tasks WHERE id=? AND circle=?',(uid,circle)).fetchone()
        if not row:raise ValueError('任务不存在')
        value=json.loads(row[0])
        value['state']='paused'
        con.execute('UPDATE posting_tasks SET value=? WHERE id=? AND circle=?',(json.dumps(value,ensure_ascii=False),uid,circle))
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',int(time.time()),'暂停发帖任务'))
        return {'saved':True,'state':'paused'}
    if action=='boards' and session.authorized:
        return {'items':[b for b in boards(session,circle) if anonymous_board(b)],'anonymous_whitelist':'unverified'}
    raise ValueError(ANONYMOUS_ONLY)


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
    if not admin_post(session,actor,kind):raise ValueError(ANONYMOUS_ONLY)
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
    chosen=[str(b['boardId']) for b in board_options if anonymous_board(b) and b.get('boardName')!='通知' and _usable(b)]
    if not chosen:raise ValueError('没有可用于匿名发帖的动态分区')
    _posting=__import__('activity').cfg(con,circle,'posting')
    # 匿名没有单账号限制，这里的数字就是每日上限
    _limit=int(_posting.get('anonymous_daily_limit',__import__('anonymous_rotation').DEFAULT_PER_NIGHT))
    return {'kind':kind,'title':'默认发帖','boards':chosen,'daily_limit':_limit,'interval':120,'prompt':DEFAULT_PROMPT,'review':_posting.get('anonymous_review',True),'state':'enabled','rule_version':'source-default-v2','default':True}

def muted_actors(con,circle):
    """被勾了「不参与自动发帖」的账号。只存勾上的，取消就删行。"""
    con.execute('CREATE TABLE IF NOT EXISTS posting_mutes(circle TEXT,identity TEXT,PRIMARY KEY(circle,identity))')
    return {r[0] for r in con.execute('SELECT identity FROM posting_mutes WHERE circle=?',(circle,))}

def set_muted(con,circle,actor,on):
    con.execute('CREATE TABLE IF NOT EXISTS posting_mutes(circle TEXT,identity TEXT,PRIMARY KEY(circle,identity))')
    if on:con.execute('INSERT OR IGNORE INTO posting_mutes VALUES(?,?)',(circle,actor))
    else:con.execute('DELETE FROM posting_mutes WHERE circle=? AND identity=?',(circle,actor))
