"""自动评论：普通帖搬原帖楼主的评论，匿名帖由管理员 + 填充号形成讨论。

接口依据（2026-11-03 实测，测试圈子）：
- /v8/comment/list                              读帖子评论（含楼中楼 replies.list）
- /circle/bump/comment/text/v20                 用填充号发评论
- /circle/bump/comment/delete/v20               撤回（只传 comment_id；对管理员是假成功）
- /v6/feeds/comment/remove                      真删（comment_id + log_user_id）
- /330000/v8/userapi/anonymous/name/replace     管理员刷新匿名昵称（name_type=2）
- /330000/v8/userapi/anonymous/name/replaceable 查能不能刷（白名单永远 true）
- /v8/comment/text                              管理员发匿名评论，加 anonymous=1

★ /330000 这一段是 App 通道前缀，少了它网关不注入 s-pid，会回 200003。
  这条是 2026-11-03 从狐友 6.24.0 安装包里挖出来的，别删。

三条铁律：
1. 评论发出去平台不给删、只能隐藏，所以宁可不发，不可发错。
2. 每条发完都回读确认；回读不到就撤回并记失败，绝不重发。
3. 内容全部来自原帖真实评论，不编造、不套模板。

两种帖子跑同一套搬运逻辑（V0.68 起）：
- 都把原帖整棵讨论树搬过来：原帖楼主的话用帖主身份说，其他人按顺序领填充号。
- 管理员不参与任何评论（2026-11-09 起）；匿名帖认人用 userName。
- 每条帖子的身份数：常规 = 帖主 + 10 个路人（11 个）；全量 = 总共 15~20 个填充号。
- 每个周期只有 3~5 个帖子做全量，普通帖和匿名帖合计。

匿名帖的规则（V0.51，2026-11-09 调整）：
- 管理员不参与匿名发帖，也不参与匿名评论，全部由填充号完成。
- 常规帖 11 个身份（帖主 + 10 个路人），全量帖 15~20 个（含帖主）。
- 帖主只能搬「原帖楼主」说的话，不能当路人。
- 先搬讨论度高的：某条评论下面回复 >= 3 条，就把这条和整条回复链搬过来。
- 讨论链里同一个人说多句，用同一个身份，不占额外名额；条数不限。
- 身份不够时按内容相似度复用；找不到相似的就不搬，绝不硬凑。
- 不设「发完就结束」，原帖随时可能火起来多出新评论，所以一直回来看，
  三天没有新内容才收工。
"""
import filler_pause as fp
import json
import random
import re
import secrets
import sqlite3
import time

import anonymous_identity
import errlog
import keyword_comments

STPL = '1,2,3,4,7,9,11,12,13,16'

# 普通帖：等真实学生先来评论才有得匹配，所以晚一点动
NORMAL_DELAY = (25 * 60, 75 * 60)
NORMAL_RETRY = 2 * 3600         # 没匹配上多久再来看（拉长，少调接口）

# 匿名帖
ANON_DELAY = (8 * 60, 35 * 60)  # 发帖后多久开始搬
ANON_GAP = (40, 150)            # 同一个帖子里连着两条之间的最小间隔
ANON_RETRY = 2 * 3600           # 原帖没新内容时，多久回来看一次
IDLE_HOURS = 48                 # 连续这么久一条都没搬成，就不再检测了（普通帖、匿名帖一样）
ANON_BACKLOG = 8 * 3600         # 采集时评论区已经有的那些，尽量在这段时间内搬完
ANON_TAIL = (60 * 60, 6 * 3600) # 之后原帖新冒出来的，间隔在这个范围里随机
ANON_PACE_MIN = 180             # 单条最快 3 分钟，再快就像机器了

# V0.82：整个圈子两条评论之间的最小间隔。只管「跨帖子」的并发 ——

# 同一条帖子内部的节奏仍由 _pace_gap 和原帖时间差决定，不受这里影响。
CLOCK_GAP = (90, 240)

# V0.82：到点之后压了这么久还没发出去，就不再补了。
# 中间被开关挡住或者卡住，帖子早就凉了，这时候补上去反而像机器。
BACKLOG_MAX = 24 * 3600
PLATFORM_GIVE_UP = 8            # 平台连续拒绝这么多次就放弃，别一直重试
ANON_HARD_MAX = 400             # 只防异常刷爆；真正的上限是账号数，在 _anon_plan 里判
HOT_REPLIES = 3                 # 楼中楼回复 >= 3 条算讨论度高

# 照搬原帖的时间差。原帖隔 12 分钟回复，我们也隔 12 分钟。
GAP_MIN = 45                    # 再快就像机器了
GAP_MAX = 40 * 60               # 再慢会拖死；原帖隔几小时的不少
GAP_JITTER = (0.85, 1.15)       # 抖动，别跟原帖一秒不差


# 强特征命中一条就算广告。
AD_STRONG = (
    r'(回购|入手|下单|囤了?)\s*[0-9一二三四五六七八九十两]+\s*(次|瓶|盒|支|件|罐|袋|箱)',
    r'(私信|滴滴|戳)\s*我',
    r'(包邮|正品|旗舰店|代购|一件代发|招代理|刷单|日赚|月入过万|躺赚)',
    r'淘宝|京东|拼多多|抖音小店|天猫',
)
AD_STRONG_LOW = (
    r'vx|wx|qq\s*号|微信号|加\s*(v|微)',
    r'https?://|tb\.cn|taobao|tmall|pinduoduo|jd\.com',
)
# 弱特征要凑够 2 个才判，避免把「食堂便宜」这种日常话误杀。
AD_WEAK = (
    '洗面奶', '面膜', '精华液', '水乳', '面霜', '防晒霜', '粉底液', '口红',
    '眼霜', '祛痘', '美白', '淡斑', '抗老', '收缩毛孔',
    '减肥', '瘦身', '代餐', '酵素', '燃脂',
    '安利', '种草', '学生党', '必入', '闭眼入', '无脑冲',
    '性价比', '优惠券', '折扣', '特价', '清仓', '秒杀', '亲测', '神器',
)

# 管理员发匿名评论走 App 通道；这两条路径不能改
ADMIN_REFRESH = '/330000/v8/userapi/anonymous/name/replace'
ADMIN_SEND = '/v8/comment/text'

# V0.71：常规帖每条随机搬 5~10 条评论。
# 普通帖这 5~10 条里含帖主本人；匿名帖含管理员那条（管理员也是从 21 个账号里挑的）。
# 全量帖仍是 15~20 个填充号；每周期普通 2 个、匿名 3 个，合计固定 5 个。
REG_MIN = 5
REG_MAX = 10
FULL_IDENTITY_MIN = 15
FULL_IDENTITY_MAX = 20
FULL_NORMAL = 2
FULL_ANON = 3


def schema(con, circle=None):
    con.execute('CREATE TABLE IF NOT EXISTS comment_jobs('
                'id TEXT PRIMARY KEY,circle TEXT NOT NULL,feed_id TEXT,source_feed TEXT,'
                'actor TEXT,kind TEXT,state TEXT NOT NULL DEFAULT \'pending\','
                'attempts INTEGER NOT NULL DEFAULT 0,created INTEGER,next_at INTEGER,'
                'sent INTEGER,detail TEXT)')
    con.execute('CREATE TABLE IF NOT EXISTS comment_sent('
                'id TEXT PRIMARY KEY,circle TEXT NOT NULL,job TEXT,feed_id TEXT,actor TEXT,'
                'content TEXT,comment_id TEXT,reply_to TEXT,reply_to_name TEXT,'
                'created INTEGER,state TEXT,detail TEXT)')
    # 原帖的哪个发言人对应我们哪个身份。讨论链里同一个人说多句靠它复用。
    con.execute('CREATE TABLE IF NOT EXISTS comment_actors('
                'circle TEXT NOT NULL,job TEXT NOT NULL,source_user TEXT NOT NULL,'
                'actor TEXT NOT NULL,kind TEXT,reason TEXT,created INTEGER,'
                'PRIMARY KEY(circle,job,source_user))')
    # 管理员刷不出匿名昵称时记一笔，圈主后台据此弹窗
    con.execute('CREATE TABLE IF NOT EXISTS comment_alerts('
                'circle TEXT NOT NULL,dkey TEXT NOT NULL,kind TEXT,at INTEGER,'
                'dismissed INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(circle,dkey))')
    # V0.74：发之前扣下来等圈主审的评论。跟 comment_sent.flag='ad' 不是一回事：
    # 那个是「已经发出去、事后标记」，这个是「根本没发、等圈主点头」。
    con.execute('CREATE TABLE IF NOT EXISTS comment_review('
                'id TEXT PRIMARY KEY,circle TEXT NOT NULL,job TEXT,feed_id TEXT,source_feed TEXT,'
                'actor TEXT,content TEXT,source_comment TEXT,reply_source TEXT,thread TEXT,'
                'kind TEXT,source_user TEXT,why TEXT,created INTEGER,'
                'state TEXT NOT NULL DEFAULT \'pending\',decided INTEGER)')
    con.execute('CREATE UNIQUE INDEX IF NOT EXISTS comment_review_uniq '
                'ON comment_review(circle,feed_id,source_comment)')
    con.execute('CREATE INDEX IF NOT EXISTS comment_review_due ON comment_review(circle,feed_id,state)')
    # V0.82：整个圈子共用的评论节奏时钟，一个圈子一行。
    con.execute('CREATE TABLE IF NOT EXISTS comment_clock('
                'circle TEXT PRIMARY KEY,next_at INTEGER)')
    con.execute('CREATE INDEX IF NOT EXISTS comment_jobs_due ON comment_jobs(circle,state,next_at)')
    con.execute('CREATE INDEX IF NOT EXISTS comment_sent_feed ON comment_sent(circle,feed_id)')
    # V0.51 新增：记住这条评论是搬原帖哪一条来的，回复要挂到对应的那条下面
    cols = {r[1] for r in con.execute('PRAGMA table_info(comment_sent)')}
    if 'source_comment' not in cols:
        con.execute('ALTER TABLE comment_sent ADD COLUMN source_comment TEXT')
    # V0.52 新增：疑似广告标 'ad'，圈主点「保留」清空、点「删除」把评论撤掉
    if 'flag' not in cols:
        con.execute('ALTER TABLE comment_sent ADD COLUMN flag TEXT')
    # V0.68：每条帖子的档位（full/normal）、身份池、所属发帖周期
    jcols = {r[1] for r in con.execute('PRAGMA table_info(comment_jobs)')}
    if 'tier' not in jcols:
        con.execute('ALTER TABLE comment_jobs ADD COLUMN tier TEXT')
    if 'pool' not in jcols:
        con.execute('ALTER TABLE comment_jobs ADD COLUMN pool TEXT')
    if 'day' not in jcols:
        con.execute('ALTER TABLE comment_jobs ADD COLUMN day TEXT')


def cfg(con, circle):
    r = con.execute("SELECT value FROM settings WHERE circle=? AND scope='comment'", (circle,)).fetchone()
    value = json.loads(r[0]) if r else {}
    value.setdefault('enabled', False)          # 总开关
    value.setdefault('normal_enabled', True)    # 普通帖评论
    value.setdefault('anonymous_enabled', True) # 匿名帖评论
    # V0.51 起条数由身份数决定，不再读 anonymous_min / anonymous_max。
    # 老配置里留着这两个字段不影响，这里不删。
    return value


# ---------------------------------------------------------------- 发前筛查
# 评论是跟着原帖一起搬过来的，但有些话搬过去就是别人的事：具体店名、具体老师、
# 骂人的话。这些不直接发，先扣下来等圈主审。

# 宁可少拦也不要大面积误伤 —— 一旦扣下来，这条链后面的评论都会停，圈主不审就一直停着。

_SHOP_SUFFIX = ('档口', '打印店', '理发店', '便利店', '餐厅', '饭馆', '诊所', '药店',
                '宾馆', '酒店', '网吧', '酒吧', 'KTV', '店', '铺', '摊')
_SHOP_GENERIC = {'这家店', '那家店', '哪家店', '这种店', '那种店', '小店', '门店',
                 '网店', '店里', '店铺', '摊位', '小摊', '路边摊', '摆摊'}
_SHOP_RE = re.compile(r'[\u4e00-\u9fffA-Za-z0-9]{1,5}(?:' + '|'.join(_SHOP_SUFFIX) + r')')
# 「三食堂」「南区超市」这种才算点名；「去食堂」「食堂难吃」是通用吐槽，不能拦
_NUM_PLACE_RE = re.compile(r'(?:[一二三四五六七八九十0-9]{1,2}|[东南西北]区|[东南西北]苑)'
                           r'(?:食堂|超市|驿站|公寓|小区|快递)')
_ROAD_RE = re.compile(r'[\u4e00-\u9fff]{2,5}(?:路|街|巷|大道)')
_ROAD_GENERIC = {'小吃街', '步行街', '商业街', '这条街', '那条街', '街上', '路上', '的路', '的街'}
_ROAD_NOT_PLACE = re.compile(
    r'很多路|弯路|错路|远路|近路|老路|新路|歧路|思路|套路|出路|后路|退路|死路|活路|生路|顺路|赶路|走路|跑路|迷路|带路|指路|问路|探路|开路|铺路|修路|上路|下路|中路|边路|一路|几路|哪路|什么路|各种路|条路|选错|走错|走过|走了|选了|没路|有路|找路|看路|过路|绕路|让路|挡路|拦路|马路|大路|小路|山路|水路|土路|公路|铁路|高速路|丝路|电路|网路|门路'
)
_SCHOOL_ALIAS_RE = re.compile(
    r'(?:兰财|兰大|兰理工|兰交|西财|西电|西工大|西交|西建大|西科大|西石大|西邮|陕师大|陕科大|长师|郑大|郑轻|郑航|河大|河工大|河农|河师大|武大|华科|武理工|华师|中南|湖大|厦大|浙大|浙工大|复旦|上交|同济|华东师|上大|上理|南大|东大|南航|南理|中大|华工|暨大|广外|深大|川大|电子科大|西南交大|重大|哈工大|哈工程|吉大|东北大|大工|天大|南开|山大|海大|青大|青科|烟大|曲师|聊大|淮师|苏大|扬大|江大|常大|南师|河海|江南|矿大|合工大|安大|昌大|福大|桂电|云大|贵大|新大|石大|内大|宁大|青大)'
)
_BUILD_RE = re.compile(r'(?:\d{1,3}|[A-Za-z]|[一二三四五六七八九十]{1,2})(?:号楼|号舍|栋|斋|苑)')
_BUILD_GENERIC = {'宿舍', '寝室'}
_SURNAME = ('赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章'
            '云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常'
            '乐于时傅皮卞齐康伍余元卜顾孟平黄和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅'
            '庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡'
            '凌霍虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚程嵇邢滑裴'
            '陆荣翁荀羊惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓牧隗山谷车侯宓蓬全郗班仰秋'
            '仲伊宫宁仇栾暴甘厉戎祖武符刘景詹束龙叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓'
            '蔺屠蒙池乔阴胥能苍双闻莘党翟谭贡劳逄姬申扶堵冉宰郦雍却璩桑桂濮牛寿通边扈燕冀郏'
            '浦尚农温别庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘匡国文寇')
_TITLE_RE = re.compile(r'([\u4e00-\u9fff])(?:老师|导员|辅导员|班主任|教授|院长|主任|教官)')
_TITLE_SKIP = set('这那哪个们位些某老小同好坏男女新旧代任科系班校院副正总')
_PHONE_RE = re.compile(r'1[3-9]\d{9}')
_ID_RE = re.compile(r'\d{8,}')
_CLASS_RE = re.compile(
    r'(?<![0-9一二三四五六七八九零〇])(?:[0-9]{1,6}|[一二三四五六七八九十两]{1,3})\s*班'
    r'(?!车|次|岗|长|主任|委|会|机|飞机|公交|地铁)'
)
_CLASS_YEAR_MAJOR = re.compile(
    r'(?<![0-9一二三四五六七八九零〇])(?:20[0-3][0-9]|[12][0-9]|[一二][一二三四五六七八九零〇])'
    r'\s*(?:级|届)?\s*(?:机制|机械设计制造|机械制造|机械制图|预防医学|临床医学|护理学|计算机科学与技术|软件工程)'
)


_CLASS_PROGRAM_NUMBER = re.compile(
    r'(?:计算机(?:科学与技术)?|计科|软件工程|软件|电气(?:工程)?|机械(?:工程)?|土木(?:工程)?|会计|护理|临床(?:医学)?)'
    r'\s*(?:1[6-9]|2[0-9]|3[0-5])(?:0[1-9]|[1-3][0-9])'
    r'(?!\d|\s*(?:元|块|分|人|台|年|级|届|个|条|米|瓦|毫安|MHz))',re.I
)


def class_information(text):
    import unicodedata
    normalized=unicodedata.normalize('NFKC',str(text or ''))
    return bool(_CLASS_RE.search(normalized) or _CLASS_YEAR_MAJOR.search(normalized)
                or _CLASS_PROGRAM_NUMBER.search(normalized))

_CONTACT_RE = re.compile(r'微信|加我|私聊|QQ|qq|Vx|VX|vx')
_FIERCE = ('傻逼', '傻b', '傻B', '煞笔', '沙比', '脑残', '智障', '弱智', '贱人', '婊子',
           '去死', '死全家', '你妈', '尼玛', '操你', '草泥马', '妈的', '他妈的', '狗东西',
           '畜生', '人渣', '废物', '垃圾人', '变态', '白痴', '神经病', '毒瘤', '滚蛋')


def _screen(text):
    """发前筛查。返回 '' 表示能直接发，否则返回扣下来的理由。

    只拦「一眼能看出指向具体人/具体地点」和「明显骂人」的。
    学校名、医院、广场这类不拦：误伤太高（「上大学」「去医院」都是日常话）。
    """
    t = (text or '').strip()
    if not t:
        return ''
    import content_guard_b2
    _assumed = content_guard_b2.assumed_comment_reason(t)
    if _assumed:
        return _assumed
    low = t.lower()
    for w in _FIERCE:
        if w in t or w.lower() in low:
            return '用词激烈：%s' % w
    if _PHONE_RE.search(t) or _CONTACT_RE.search(t):
        return '带联系方式'
    if _ID_RE.search(t):
        return '带学号或工号'
    if class_information(t):
        return '带班级'
    for m in _NUM_PLACE_RE.finditer(t):
        return '指向具体地点：%s' % m.group(0)
    for m in _BUILD_RE.finditer(t):
        w = m.group(0)
        if w not in _BUILD_GENERIC:
            return '指向具体楼栋：%s' % w
    for m in _SHOP_RE.finditer(t):
        w = m.group(0)
        if w in _SHOP_GENERIC or len(w) <= 1:
            continue
        return '指向具体地点：%s' % w
    m_sch = _SCHOOL_ALIAS_RE.search(t)
    if m_sch:
        return '带高校简称：%s' % m_sch.group(0)
    for m in _ROAD_RE.finditer(t):
        w = m.group(0)
        if w in _ROAD_GENERIC or '的' in w or _ROAD_NOT_PLACE.search(w):
            continue
        return '指向具体地点：%s' % w
    for m in _TITLE_RE.finditer(t):
        if m.group(1) not in _TITLE_SKIP and m.group(1) in _SURNAME:
            return '指向具体的人：%s' % m.group(0)
    return ''



def _batch_review_pending(con, circle, key_path, limit=60,admin_id=''):
    """把待审评论攒一批一起审，结论写回 comment_review。

    评论都很短，20–30 条合一次请求，比逐条调模型省八成以上；覆盖率不变。
    审过的行 state 变成 approved / rejected，发送时直接用结论，不再调模型。
    """
    import catalog_review
    try:
        rows = con.execute(
            "SELECT id,content FROM comment_review WHERE circle=? AND state='pending'"
            " AND (?=0 OR (kind='poster' AND actor=?)) AND length(content)>0 ORDER BY created LIMIT ?", (circle,int(fp.PAUSED),str(admin_id),limit)).fetchall()
    except sqlite3.Error:
        return 0
    if not rows:
        return 0
    items = [{'id': str(rid), 'text': str(text)} for rid, text in rows]
    con.commit()
    try:
        verdicts = catalog_review.review_batch(con, circle, key_path, items)
    except Exception:
        return 0
    done = 0
    now = int(time.time())
    for rid, _text in rows:
        verdict = verdicts.get(str(rid), '')
        if verdict:
            con.execute("UPDATE comment_review SET state='rejected',why=?,decided=? WHERE circle=? AND id=?",
                        (str(verdict)[:300], now, circle, rid))
        else:
            con.execute("UPDATE comment_review SET state='approved',decided=? WHERE circle=? AND id=?",
                        (now, circle, rid))
        done += 1
    con.commit()
    return done


def _hold(con, circle, job, cand, actor):
    """把一条评论扣进待审核。同一帖同一条只留一份。"""
    con.execute('INSERT OR IGNORE INTO comment_review'
                '(id,circle,job,feed_id,source_feed,actor,content,source_comment,reply_source,'
                'thread,kind,source_user,why,created,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (secrets.token_hex(12), circle, str(job.get('id') or ''),
                 str(job.get('feed_id') or ''), str(job.get('source_feed') or ''),
                 str(actor), str(cand.get('content') or ''),
                 str(cand.get('source_comment') or ''), str(cand.get('reply_source') or ''),
                 str(cand.get('thread') or ''), 'poster' if cand.get('by_author') else 'filler',
                 str(cand.get('source_user') or ''), str(cand.get('review_why') or ''),
                 int(time.time()), 'pending'))
    con.commit()


def _approved(con, circle, feed):
    """圈主刚通过的那条。返回 (待发条目, 等不了的原因)。"""
    row = con.execute("SELECT id,actor,content,source_comment,reply_source,kind,source_user "
                      "FROM comment_review WHERE circle=? AND feed_id=? AND state='approved' "
                      "ORDER BY created LIMIT 1", (circle, str(feed))).fetchone()
    if not row:
        return None, ''
    rid, actor, content, sc, rs, kind, su = row
    if str(actor) == '__ADMIN__':
        # 管理员不再参与评论；历史扣进待审核的管理员那条直接作废。
        con.execute("UPDATE comment_review SET state='rejected',decided=? "
                    "WHERE circle=? AND id=?", (int(time.time()), circle, str(rid)))
        con.commit()
        return None, ''
    reply_to = ''
    if rs:
        got = con.execute("SELECT comment_id FROM comment_sent WHERE circle=? AND feed_id=? "
                          "AND source_comment=? AND state='verified' LIMIT 1",
                          (circle, str(feed), str(rs))).fetchone()
        if not got or not got[0]:
            # 父评论要是已经被圈主否了，这条永远等不到，直接一起否掉，别卡死
            _par = con.execute("SELECT state FROM comment_review WHERE circle=? AND feed_id=? "
                               "AND source_comment=?", (circle, str(feed), str(rs))).fetchone()
            if _par and str(_par[0]) == 'rejected':
                con.execute("UPDATE comment_review SET state='rejected',decided=? "
                            "WHERE circle=? AND id=?", (int(time.time()), circle, str(rid)))
                con.commit()
                return None, ''
            return None, '上一条还没发出去，等它'
        reply_to = str(got[0])
    return {'actor': str(actor), 'kind': str(kind or 'filler'), 'content': str(content),
            'reply_to': reply_to, 'reply_to_name': '',
            'source_comment': str(sc or ''), 'source_user': str(su or ''),
            'by_author': str(kind or '') == 'poster', 'ad': False,
            'gap_s': None, 'backlog': 0, 'review_id': str(rid)}, ''


def _is_ad(text):
    """是不是带货/推广。命中后进待审核，不直接发。"""
    t = str(text or '')
    if not t:
        return False
    for pat in AD_STRONG:
        if re.search(pat, t):
            return True
    low = t.lower()
    for pat in AD_STRONG_LOW:
        if re.search(pat, low):
            return True
    return sum(1 for w in AD_WEAK if w in t) >= 2


def _text_ok(text):
    """能用吗：太短、带 @、去掉表情就没内容，都不搬。

    广告由候选阶段统一扣进待审核：_is_ad 命中的评论会带 why='疑似广告'，
    不直接发送；圈主在「填充评论 → 待审核」里通过后才发。
    """
    import content_guard_b2
    if content_guard_b2.assumed_comment_reason(text):
        return False
    t = (text or '').strip()
    if not (4 <= len(t) <= 120):
        return False
    if '@' in t or 'http' in t.lower():
        return False
    # 平台把撤回的评论留在列表里，正文变成「此评论已删除」，不能当真实评论搬
    if '评论已删除' in t or '评论不存在' in t:
        return False
    core = re.sub(r'\[[^\]]{1,10}\]', '', t).strip()
    if len(core) < 4:
        return False
    if not re.search(r'[\u4e00-\u9fffA-Za-z]', core):
        return False
    if core.startswith('回复') or core.startswith('回 '):
        return False
    return True


def _grams(text, n=2):
    t = ''.join(ch for ch in (text or '') if ch.isalnum() or '\u4e00' <= ch <= '\u9fff')
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


def _feed_comments(session, feed, pages=4):
    """读帖子评论（含楼中楼）。

    /v8/comment/list 的 page 参数是无效的，传 1、2、3 都返回同一页；
    真正能往下翻的是 pageInfo.score（末条的负 timeId），拿它当游标。
    顺手按 commentId 去重，避免同一个帖子被翻出重复内容。
    """
    out = []
    seen = set()
    score = 0
    for _ in range(pages):
        r = session.core('/v8/comment/list', {'feed_id': str(feed), 'stpl': STPL,
                                              'count': 20, 'page': 1, 'score': score})
        if r.get('status') != 100000:
            break
        d = r.get('data') or {}
        added = 0
        for c in (d.get('list') or []):
            cid = str(c.get('commentId'))
            if not cid or cid in seen:
                continue
            seen.add(cid)
            out.append(c)
            added += 1
        info = d.get('pageInfo') or {}
        if not info.get('hasMore') or not added:
            break
        score = info.get('score')
        if score in (None, ''):
            break
    return out


def _author(session, feed):
    r = session.core('/v7/feeds/show', {'feed_id': str(feed)})
    if r.get('status') != 100000:
        return ''
    f = (r.get('data') or {}).get('sourceFeed') or {}
    return str(f.get('userId') or '')


def _author_info(session, feed):
    """原帖作者。返回 (userId, userName)。

    匿名帖里所有人的 userId 都被平台换成同一个假 ID（实测 removed），
    只有 userName 是各自的匿名昵称；而且平台按帖子锁定昵称，同一个帖子里
    同一个人永远同一个名字。所以匿名帖认人只能用 userName。
    """
    r = session.core('/v7/feeds/show', {'feed_id': str(feed)})
    if r.get('status') != 100000:
        return '', ''
    f = (r.get('data') or {}).get('sourceFeed') or {}
    return str(f.get('userId') or ''), str(f.get('userName') or '')


def _who(c):
    """这条评论是谁说的。匿名帖 userId 全一样，只能看 userName。"""
    return str(c.get('userName') or '') or str(c.get('userId') or '')


def _is_anon_source(src):
    """原帖是不是匿名（树洞）帖。

    匿名帖下面所有评论的 userId 都被平台换成了同一个假 ID（还带 anonymous 标记），
    光看 userId 分不出谁是楼主，也就没法把「楼主说的话」挑出来。
    """
    if not src:
        return False
    return (len({str(c.get('userId')) for c in src}) <= 1
            and any(c.get('anonymous') for c in src))


def _ms(c):
    """评论时间，毫秒。平台只给 timeId，at 是空 list，别用 at。"""
    try:
        return int(c.get('timeId') or 0)
    except Exception:
        return 0


def _clamp_gap(g):
    """把原帖的时间差夹到能用的范围，再加点抖动。返回秒；None 表示不照搬。"""
    if not g or g <= 0:
        return None
    g = int(g * random.uniform(*GAP_JITTER))
    return max(GAP_MIN, min(GAP_MAX, g))


def _next_gap(src, cand):
    """下一条该等多久：照搬原帖里「回复这条」的间隔。

    用户 2026-11-03 的设想：原帖 A 发了评论、B 隔 12 分钟回复 A，
    我们这边也隔 12 分钟再让帖主回复，不要一次性把整条链搬完。
    取最近的那条回复的间隔，没有就返回 None（调用方退回随机间隔）。
    """
    cid = cand.get('source_comment')
    if not cid:
        return None
    base = None
    for c in src:
        if str(c.get('commentId')) == cid:
            base = c
            break
        for x in ((c.get('replies') or {}).get('list') or []):
            if str(x.get('commentId')) == cid:
                base = x
                break
        if base:
            break
    if not base:
        return None
    t0 = _ms(base)
    if not t0:
        return None
    gaps = []
    for c in src:
        reps = ((c.get('replies') or {}).get('list') or [])
        if str(c.get('commentId')) == cid:
            for x in reps:
                g = (_ms(x) - t0) // 1000      # timeId 是毫秒，这里换成秒
                if g > 0:
                    gaps.append(g)
            break
        for x in reps:
            if str(x.get('replyCommentId')) == cid:
                g = (_ms(x) - t0) // 1000
                if g > 0:
                    gaps.append(g)
    return min(gaps) if gaps else None


def _already(con, circle, feed, content):
    return con.execute('SELECT 1 FROM comment_sent WHERE circle=? AND feed_id=? AND content=?',
                       (circle, str(feed), content)).fetchone() is not None


def _send(session, circle, feed, actor, content, reply_to=''):
    if fp.PAUSED:raise ValueError(fp.MESSAGE)
    """用填充号发评论。"""
    import content_guard_b2
    _assumed = content_guard_b2.assumed_comment_reason(content)
    if _assumed:
        return {'status':'local_content_blocked','desc':_assumed}
    if class_information(content):
        return {'status':'local_content_blocked','desc':'评论包含具体班级或年级专业信息'}
    params = {'circle_id': str(circle), 'feed_id': str(feed), 'content': content,
              'comment_type': 'reply' if reply_to else 'comment',
              'user_id': session.uid, 'tid': str(int(time.time() * 1000)),
              'bump_user_id': str(actor)}
    if reply_to:
        params['reply_comment_id'] = str(reply_to)
    return session.core('/circle/bump/comment/text/v20', params, post=True)


def _admin_send(session, feed, content, reply_to='', *, proxy=None):
    """管理员发匿名评论。走真实用户接口，不是填充号那套。"""
    import content_guard_b2
    _assumed = content_guard_b2.assumed_comment_reason(content)
    if _assumed:
        return {'status':'local_content_blocked','desc':_assumed}
    if class_information(content):
        return {'status':'local_content_blocked','desc':'评论包含具体班级或年级专业信息'}
    params = {'feed_id': str(feed), 'content': content,
              'comment_type': 'reply' if reply_to else 'comment',
              'tid': str(int(time.time() * 1000)), 'anonymous': '1'}
    if reply_to:
        params['reply_comment_id'] = str(reply_to)
    return session.core(ADMIN_SEND, params, post=True, proxy=proxy)


def _verify(session, feed, cid, parent=''):
    """回读确认这条评论真的挂上去了。

    顶层评论查帖子评论列表；回复必须查楼中楼接口——实测帖子列表里
    replies.list 会晚一步才更新，拿它验回复会误判成失败，然后被自己撤回。
    /v8/comment/replylist 的参数是 feed_id + comment_id + score(传 0) + count + stpl。
    """
    for i in range(3):
        try:
            if parent:
                r = session.core('/v8/comment/replylist',
                                 {'feed_id': str(feed), 'comment_id': str(parent),
                                  'score': 0, 'count': 20, 'stpl': STPL})
                rows = ((r.get('data') or {}).get('list') or []) if r.get('status') == 100000 else []
            else:
                rows = _feed_comments(session, feed, pages=1)
        except Exception:
            rows = []
        if any(str(c.get('commentId')) == str(cid) for c in rows):
            return True
        if i < 2:
            time.sleep(2)
    return False


def _hide(session, circle, comment_id):
    """撤回。真删接口优先，隐藏接口兜底。

    2026-11-03 实测：
    - /circle/bump/comment/delete/v20 只能传 comment_id，多传就假成功；
      而且对管理员自己发的评论也是假成功（回 success 但评论还在）。
    - /v6/feeds/comment/remove + comment_id + log_user_id 才是真删。
      log_user_id 传自己的 uid。
    """
    try:
        r = session.core('/v6/feeds/comment/remove',
                         {'comment_id': str(comment_id), 'log_user_id': str(session.uid)},
                         post=True)
        if r.get('status') == 100000:
            return r
    except Exception:
        pass
    try:
        return session.core('/circle/bump/comment/delete/v20',
                            {'comment_id': str(comment_id)}, post=True)
    except Exception:
        return {}


def _gone(session, feed, cid, parent=''):
    """删除后回读：整串列表翻到底都没有这条，才算删掉。

    跟 _verify 相反：_verify 是确认「发上去了」，这里是确认「没了」。
    接口报错、翻页翻不完、游标不前进时都不算删除成功 ——
    只看第一页会把第二页以后的评论误判成已删，删帖删评论不可恢复，不能这么赌。
    """
    for i in range(3):
        try:
            score = 0
            for _page in range(40):
                if parent:
                    r = session.core('/v8/comment/replylist',
                                     {'feed_id': str(feed), 'comment_id': str(parent),
                                      'score': score, 'count': 20, 'stpl': STPL})
                else:
                    r = session.core('/v8/comment/list',
                                     {'feed_id': str(feed), 'stpl': STPL,
                                      'count': 20, 'page': 1, 'score': score})
                if r.get('status') != 100000:
                    break
                d = r.get('data') or {}
                rows = d.get('list') or []
                for comment in rows:
                    if str(comment.get('commentId')) != str(cid):
                        continue
                    if str(comment.get('status'))=='0' and str(comment.get('content') or '').strip()=='此评论已删除':
                        return True
                    return False
                info = d.get('pageInfo') or {}
                if not info.get('hasMore') or not rows:
                    return True
                nxt = info.get('score')
                if nxt in (None, '') or str(nxt) == str(score):
                    break
                score = nxt
        except Exception:
            pass
        if i < 2:
            time.sleep(2)
    return False


def remove_for_patrol(session, con, circle, comment_id, feed_id, reply_to='', reason='', now=None):
    """内容巡查确认违规后删评论。

    先走真删接口 /v6/feeds/comment/remove；平台对填充号评论常回 310007，
    再试一次已有的撤回接口作兜底。两个接口都必须在回读里确认评论真的消失，
    才记为删除并落库 —— 接口回 success 但评论还在的，一律不算。
    """
    cid = str(comment_id or '')
    feed = str(feed_id or '')
    if not cid or not feed:
        return {'removed': False, 'reason': '缺少评论或帖子编号'}
    r = {}
    try:
        r = session.core('/v6/feeds/comment/remove',
                         {'comment_id': cid, 'log_user_id': str(session.uid)}, post=True)
    except Exception as error:
        r = {'status': 'error:%s' % type(error).__name__}
    if r.get('status') != 100000:
        try:
            alt = session.core('/circle/bump/comment/delete/v20', {'comment_id': cid}, post=True)
            if alt.get('status') == 100000:
                r = alt
        except Exception:
            pass
    if r.get('status') == 100000:
        if not _gone(session, feed, cid, str(reply_to or '')):
            return {'removed': False, 'reason': '删除后回读未确认'}
    elif not _gone(session, feed, cid, str(reply_to or '')):
        # 平台拒删（例如 310007）时先回读一眼：评论确实已经没了也算完成，
        # 不能因为接口报错就把「已经不存在」当成没删掉，下一轮又反复重试。
        return {'removed': False, 'reason': '平台未确认删除（%s）' % r.get('status')}
    now = int(time.time() if now is None else now)
    con.execute("UPDATE comment_sent SET state='deleted',detail=? WHERE circle=? AND comment_id=?",
                ('内容巡查删除：' + str(reason)[:200], circle, cid))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle, 'content_patrol', now, json.dumps(
                    {'action': '自动删除评论', 'comment_id': cid, 'feed_id': feed,
                     'result': '已删除', 'reason': str(reason)[:300]}, ensure_ascii=False)))
    return {'removed': True}


def _record(con, circle, job, feed, actor, content, comment_id, reply_to, reply_to_name,
            state, detail='', source_comment='', flag=''):
    con.execute('INSERT OR REPLACE INTO comment_sent'
                '(id,circle,job,feed_id,actor,content,comment_id,reply_to,reply_to_name,'
                'created,state,detail,source_comment,flag) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (secrets.token_hex(8), circle, job, str(feed), str(actor), content,
                 str(comment_id or ''), str(reply_to or ''), str(reply_to_name or ''),
                 int(time.time()), state, detail[:300], str(source_comment or ''),
                 str(flag or '')))
    con.commit()


# ---------------------------------------------------------------- 弹窗提示

def _cycle_key(kind='anonymous'):
    """当前周期标签。用发帖周期算，跟「每天」不是一回事。"""
    try:
        import post_schedule
        return str(post_schedule.cycle(kind, time.time()))
    except Exception:
        return str(int(time.time() // 86400))


def alert(con, circle):
    """给页面看的提示。没关掉的才算数。"""
    try:
        schema(con)
        row = con.execute("SELECT dkey,kind,at FROM comment_alerts "
                          "WHERE circle=? AND dismissed=0 ORDER BY at DESC LIMIT 1",
                          (str(circle),)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    if row[1] == 'whitelist':
        return {'key': row[0], 'at': row[2],
                'title': '请检查管理账号匿名白名单设置，请联系一对一群确认'}
    return None


def dismiss_alert(con, circle, key):
    """点过「我知道了」就不再弹，下个周期再失败会重新记一条。"""
    if not key:
        return
    con.execute('UPDATE comment_alerts SET dismissed=1 WHERE circle=? AND dkey=?',
                (str(circle), str(key)))
    con.commit()


# ---------------------------------------------------------------- 清表

_CLEANED = {}


def cleanup(con, circle, now=None):
    """清掉没用的行。每小时最多跑一次。

    comment_actors 只在任务进行中才有意义（同一发言人下一轮还用同一个号），
    任务结束了就是死数据，一个圈子几千行，不清会一直涨。
    comment_alerts 一个周期最多一行，留 30 天够查了。
    """
    now = int(time.time() if now is None else now)
    key = str(circle)
    if now - _CLEANED.get(key, 0) < 3600:
        return
    _CLEANED[key] = now
    try:
        con.execute("DELETE FROM comment_actors WHERE circle=? AND job IN "
                    "(SELECT id FROM comment_jobs WHERE circle=? "
                    "AND state IN ('done','skipped','cancelled'))", (key, key))
        con.execute('DELETE FROM comment_alerts WHERE circle=? AND at<?',
                    (key, now - 30 * 86400))
        con.commit()
    except Exception:
        errlog.note('评论表清理失败')


# ---------------------------------------------------------------- 登记与作废

def _full_quota(kind):
    """本周期全量帖名额：普通 2 个、匿名 3 个，合起来固定 5 个。"""
    return FULL_ANON if kind == 'anonymous' else FULL_NORMAL


def _pick_tier(con, circle, day, kind):
    """这条帖子算全量还是常规。名额已经用满就常规。

    普通帖和匿名帖分开算名额，互不挤占。剩下的名额摊到剩下还没发的帖子上：
    越往后概率越高，既随机又保证能选满，不会出现前两个帖子把名额吃光。
    """
    if not day:
        return 'normal'
    quota = _full_quota(kind)
    used = con.execute("SELECT count(*) FROM comment_jobs WHERE circle=? AND day=? AND kind=? "
                       "AND tier='full'", (circle, day, kind)).fetchone()[0]
    if used >= quota:
        return 'normal'
    left = con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND day=? AND kind=? "
                       "AND state IN ('scheduled','pending_review')",
                       (circle, day, kind)).fetchone()[0]
    p = float(quota - used) / float(left + 1)
    return 'full' if random.random() < p else 'normal'


def _target_of(job):
    """常规帖这条最多搬几条，5~10。全量帖返回 0，表示不额外限、按身份池走。"""
    if job.get('tier') == 'full':
        return 0
    rnd = random.Random('huyou-target-' + str(job.get('id') or ''))
    return rnd.randint(REG_MIN, REG_MAX)


def _cap_reached(con, circle, job, pool):
    """搬够了没有，返回 (够了, 上限)。

    常规帖就是 5~10 条。全量帖按身份池人数。
    """
    target = _target_of(job)
    if target:
        cap = target
    else:
        cap = len(pool)
    sent = con.execute('SELECT count(*) FROM comment_sent WHERE circle=? AND feed_id=?',
                       (circle, str(job.get('feed_id') or ''))).fetchone()[0]
    return sent >= cap, cap


def _identity_pool(job, fillers):
    """这条帖子允许用哪些填充号。用任务 id 做种子，同一条帖子永远同一批人。"""
    poster = str(job.get('actor') or '')
    fillers = [str(u) for u in fillers]
    if not fillers:
        return []
    rnd = random.Random('huyou-pool-' + str(job.get('id') or ''))
    if job.get('tier') == 'full':
        total = min(len(fillers), rnd.randint(FULL_IDENTITY_MIN, FULL_IDENTITY_MAX))
    else:
        total = _target_of(job)
        total = max(1, min(len(fillers), total))
    if poster in fillers:
        others = [u for u in fillers if u != poster]
        return [poster] + rnd.sample(others, min(len(others), total - 1))
    # 帖主不是填充号（历史上管理员发的帖），整批抽
    return rnd.sample(fillers, total)


def _pool_of(con, circle, job, fillers):
    """取身份池。

    V0.68 之前建的帖子没有 tier：已经开搬的按老规则用全部填充号跑完，
    还没开搬的按新规则走。V0.68 之后建的帖子一律认落库的池子，中途不换人。
    注意不能拿「有没有评论」当老帖子的判据 —— 新帖子的管理员那条评论
    也是评论，那样会把 11 个身份的池子误判成老规则。
    """
    fillers = [str(u) for u in fillers]
    if not job.get('tier'):
        sent = con.execute('SELECT count(*) FROM comment_sent WHERE circle=? AND feed_id=?',
                           (circle, str(job.get('feed_id') or ''))).fetchone()[0]
        if sent:
            return fillers
    row = con.execute('SELECT pool FROM comment_jobs WHERE circle=? AND id=?',
                      (circle, job['id'])).fetchone()
    if row and row[0]:
        try:
            got = [str(u) for u in json.loads(row[0]) if str(u) in fillers]
            if got:
                return got
        except Exception:
            pass
    pool = _identity_pool(job, fillers)
    con.execute('UPDATE comment_jobs SET pool=? WHERE circle=? AND id=?',
                (json.dumps(pool), circle, job['id']))
    con.commit()
    return pool


def enqueue(con, circle, job_uid):
    """发帖成功后登记一条待评论任务。重复登记不会覆盖已有进度。"""
    schema(con)
    row = con.execute('SELECT value,kind,actor,day FROM posting_queue WHERE circle=? AND id=?',
                      (circle, job_uid)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row[0])
    except Exception:
        return None
    feed = str(data.get('feed_id') or '')
    source = str(data.get('material_source') or '')
    actor = str(row[2] or '')      # actor 是 posting_queue 的列，不在 value JSON 里
    kind = 'anonymous' if str(row[1]) == 'anonymous' else 'normal'
    if kind == 'anonymous' and (data.get('admin_anonymous') or data.get('use_admin_anon') or data.get('proxy_province')):
        return None
    if data.get('manual_schedule_id') is not None and not data.get('selected_comments'):
        return None
    if not feed or not source or not actor:
        return None
    now = int(time.time())
    delay = random.randint(*ANON_DELAY) if kind == 'anonymous' else random.randint(*NORMAL_DELAY)
    day = str(row[3] or '')
    tier = _pick_tier(con, circle, day, kind)
    con.execute('INSERT OR IGNORE INTO comment_jobs'
                '(id,circle,feed_id,source_feed,actor,kind,state,attempts,created,next_at,day,tier) '
                'VALUES(?,?,?,?,?,?,?,0,?,?,?,?)',
                (job_uid, circle, feed, source, actor, kind, 'pending', now, now + delay, day, tier))
    con.commit()
    return {'job': job_uid, 'kind': kind, 'next_at': now + delay}


def cancel(con, circle, job_uid, why=''):
    """帖子被删、撤单、素材退回时，待评论任务一并作废。"""
    schema(con)
    con.execute("UPDATE comment_jobs SET state='cancelled',detail=? "
                "WHERE circle=? AND id=? AND state IN ('pending','waiting')",
                (why[:300], circle, job_uid))
    con.commit()


def _target_post_gone(session, feed):
    import post_retention
    post = post_retention.detail(session, feed)
    return bool(post.get('_missing') or post_retention.gone(post))


def _cancel_feed_comments(con, circle, feed):
    reason = '原帖已删除或不存在，剩余评论已取消'
    con.execute("UPDATE comment_jobs SET state='cancelled',detail=? "
                "WHERE circle=? AND feed_id=? AND state IN ('pending','waiting')",
                (reason, circle, str(feed)))
    con.execute("UPDATE comment_review SET state='rejected',decided=? "
                "WHERE circle=? AND feed_id=? AND state IN ('pending','approved')",
                (int(time.time()), circle, str(feed)))
    con.commit()
    return reason


def _deleted_comment_target(result):
    message = str(result.get('desc') or result.get('message') or result.get('msg') or '')
    return any(text in message for text in ('内容已删除', '该动态已删除', '帖子不存在', '动态不存在'))


# ---------------------------------------------------------------- 普通帖（V0.50 原样保留）

def _plan_normal(session, con, circle, job):
    """普通帖：跟匿名帖一样搬整棵讨论树，只是不发管理员那条。

    返回 (要发的列表, 状态, 说明)。列表最多一条，一轮只发一条。
    """
    src = _feed_comments(session, job['source_feed'])
    if not src:
        return [], 'waiting', '原帖还没有评论，过会儿再看'
    selected=job.get('selected_comments')
    if selected is not None:
        import scheduled_comments
        src=scheduled_comments.filter_source(src,selected,con,circle,int(time.time()))
        if not src:
            return [], 'done', '已选评论已变更或审核未通过'
    # 匿名原帖的 userId 全是同一个假 ID，认不出楼主，宁可不搬
    if _is_anon_source(src):
        return [], 'skipped', '原帖是匿名的，认不出哪句是楼主说的'
    _uid, _uname = _author_info(session, job['source_feed'])
    source_author = _uname or _uid
    if not source_author:
        return [], 'skipped', '原帖读不到了'

    poster = str(job['actor'])
    done = set()
    for (c,) in con.execute('SELECT content FROM comment_sent WHERE circle=? AND feed_id=?',
                            (circle, str(job['feed_id']))):
        done.add(str(c).strip())
    # 扣在待审核里的、已经否掉的、已经通过的，都不要再当候选，
    # 否则每轮都会重新挑到它、重复扣一遍。通过的那条由 _approved 单独发。
    for (c,) in con.execute('SELECT content FROM comment_review WHERE circle=? AND feed_id=?',
                            (circle, str(job['feed_id']))):
        done.add(str(c).strip())

    # 原帖评论 ID -> 我们发出的评论 ID，回复要挂到对应的那条下面
    ours_map = {}
    for sc, cid in con.execute(
            "SELECT source_comment,comment_id FROM comment_sent "
            "WHERE circle=? AND feed_id=? AND state='verified' AND source_comment IS NOT NULL "
            "AND source_comment<>''", (circle, str(job['feed_id']))):
        if sc and cid:
            ours_map[str(sc)] = str(cid)

    try:
        fillers = [str(u.get('userId')) for u in anonymous_identity.users(session, circle)]
    except Exception:
        fillers = []
    from actor_preferences import comment_mutes
    muted=comment_mutes(con,circle)
    fillers=[uid for uid in fillers if uid not in muted]
    # 手动排期选评论不受自动评论条数上限限制：选了就按选中的发全。
    if selected is not None:
        pool = fillers
    elif len(fillers) < 3:
        # 没有填充号就退回老行为：只用帖主身份搬楼主自己的话，别整条停掉
        if poster in muted:
            if not fillers:return [], 'waiting', '当前没有参与普通评论的账号'
            pool=_pool_of(con,circle,job,fillers)
        elif not poster:
            return [], 'skipped', '填充账号不足，也没有帖主身份'
        else:pool = [poster]
    else:
        pool = _pool_of(con, circle, job, fillers)
    # 自动评论搬够条数就收工；手动选评论不设这个上限。
    if selected is None:
        _over, _cap = _cap_reached(con, circle, job, pool)
        if _over:
            return [], 'done', '这条帖已经搬够 %d 条' % _cap
    mapping = _actor_map(con, circle, job, src, poster, source_author, pool)
    if poster not in pool:
        for _k, _v in list(mapping.items()):
            if _v == poster:
                mapping[_k] = None

    cands = _anon_candidates(src, done)
    if not cands:
        if selected is not None:
            return [], 'done', '已选评论处理完毕'
        return [], 'waiting', '原帖暂时没有新的可搬内容'
    cands.sort(key=lambda c: (-c['heat'], c['depth'], c['order']))
    _noid = 0
    _held = 0
    for cand in cands:
        su = cand['source_user']
        actor = mapping.get(su)
        if not actor:
            _noid += 1
            continue
        reply_to = ''
        if cand['reply_source']:
            reply_to = ours_map.get(cand['reply_source'], '')
            if not reply_to:
                continue      # 父评论还没搬出去，先跳过，等它发出来
        if not cand['reply_source'] and not _top_comment_allowed(con,circle,job['feed_id'],poster,actor):
            continue
        if cand.get('review'):
            # 这条要圈主先审。它下面挂着的回复自然也发不出去（父评论不存在），
            # 但同帖其他讨论链照常发，不受影响。
            _hold(con, circle, job, cand, actor)
            _held += 1
            continue
        gap_s = _clamp_gap(_next_gap(src, cand))
        why = cand['why']
        if gap_s:
            why = '%s（原帖隔 %d 分钟，照搬）' % (why, max(1, int(round(gap_s / 60.0))))
        return [{'actor': actor,
                 'kind': 'poster' if su == source_author else 'filler',
                 'content': cand['content'],
                 'reply_to': reply_to, 'reply_to_name': '',
                 'source_comment': cand['source_comment'],
                 'source_user': su,
                 'by_author': su == source_author,
                 'ad': cand.get('ad'),
                 'gap_s': gap_s,
                 'backlog': len(cands)}], 'go', why
    if cands and _held and _noid + _held == len(cands):
        return [], 'waiting', '有 %d 条评论等你审核，审完才会继续' % _held
    if cands and _noid == len(cands):
        return [], 'done', '原帖讨论的人比我们的账号多，剩下的搬不过来了'
    return [], 'waiting', '没有可用身份，等讨论继续'


# ---------------------------------------------------------------- 匿名帖（V0.51 重写）

def _top_comment_allowed(con, circle, feed, poster, actor):
    if str(actor)==str(poster):
        return False
    sent=con.execute("""SELECT actor FROM comment_sent
        WHERE circle=? AND feed_id=? AND COALESCE(reply_to,'')='' AND state='verified'
        LIMIT 20""",(circle,str(feed))).fetchall()
    return len(sent)<19 and all(str(row[0])!=str(actor) for row in sent)


def _anon_candidates(src, done):
    """把原帖评论树拆成候选条目，父评论先、热的先。

    每条候选带：内容、原帖发言人、原帖评论 ID、回复的是哪一条、所在线程的热度，
    以及这条在原帖里隔了多久（gap，毫秒）。gap 用来照搬时间差。
    """
    out = []
    for i, c in enumerate(src):
        cid = str(c.get('commentId') or '')
        if not cid:
            continue
        reps = ((c.get('replies') or {}).get('list') or [])
        heat = len(reps)
        if (c.get('manual_selected') or _text_ok(c.get('content'))) and str(c.get('content')).strip() not in done:
            out.append({'content': str(c.get('content')).strip(),
                        'source_user': _who(c),
                        'source_comment': cid,
                        'reply_source': '',
                        'heat': heat, 'depth': 0, 'order': i, 'gap': None,
                        'ad': _is_ad(c.get('content')),
                        'why': ('搬热评（%d 条回复）' % heat) if heat >= HOT_REPLIES else '搬顶层评论'})
        for j, x in enumerate(reps):
            xid = str(x.get('commentId') or '')
            if not xid or not _text_ok(x.get('content')):
                continue
            if str(x.get('content')).strip() in done:
                continue
            gap = (_ms(x) - _ms(c)) // 1000    # 秒
            out.append({'content': str(x.get('content')).strip(),
                        'source_user': _who(x),
                        'source_comment': xid,
                        'reply_source': str(x.get('replyCommentId') or cid),
                        'heat': heat, 'depth': 1, 'order': i * 100 + j,
                        'gap': gap if gap > 0 else None,
                        'ad': _is_ad(x.get('content')),
                        'why': '搬讨论链回复'})
    # 发之前先过一遍筛子，命中的这条不直接发，扣下来等圈主审
    for item in out:
        item['thread'] = item.get('reply_source') or item.get('source_comment') or ''
        why = _screen(item['content'])
        if not why and _is_ad(item['content']):
            why = '疑似广告'
        item['review'] = bool(why)
        item['review_why'] = why
    return out


def _pace_gap(now, created, backlog):
    """下一条隔多久再搬。

    帖子刚发出去时，评论区里已经有几十条了。这些「存量」尽量在 8 小时内搬完，
    摊成「剩余时间 ÷ 剩余条数」—— 所以不会一两个小时就刷完，也不会拖到明天。
    存量搬完之后，原帖新冒出来的评论摊到 1~6 小时一条，48 小时内收尾。
    返回秒。
    """
    age = max(0, int(now) - int(created or now))
    if backlog > 0 and age < ANON_BACKLOG:
        base = (ANON_BACKLOG - age) / float(max(1, int(backlog)))
    else:
        base = random.uniform(*ANON_TAIL)
    base = max(ANON_PACE_MIN, min(base, 36 * 3600))
    return int(base * random.uniform(0.8, 1.25))


def _actor_map(con, circle, job, src, poster, source_author, pool):
    """原帖发言人 -> 我们的身份。确定性分配，同样的输入永远同一个结果。

    规则：
    - 原帖楼主 -> 帖主身份（帖主不能当路人）
    - 其他发言人按出现顺序领填充号
    - 号领完了就不再接新人：原帖第 21 个人开始就搬不了，这才是真正的上限
    - 同一个人继续说（楼中楼、回复的回复）还是用他自己那个号，照样搬

    认人一律用 userName（匿名帖 userId 全是同一个假 ID，分不出人）。
    """
    mapping = {}
    for su, ac in con.execute('SELECT source_user,actor FROM comment_actors WHERE circle=? AND job=?',
                              (circle, job['id'])):
        mapping[str(su)] = str(ac)

    order = []
    for c in src:
        for who in [_who(c)] + [_who(x) for x in ((c.get('replies') or {}).get('list') or [])]:
            if who and who not in order:
                order.append(who)

    used = set(mapping.values())
    avail = [u for u in pool if u != poster and u not in used]

    for su in order:
        if su in mapping:
            continue
        if su == source_author:
            mapping[su] = poster
            continue
        if avail:
            mapping[su] = avail.pop(0)
            continue
        # 号用完了就不再接新人。原帖第 21 个人开始搬不了 —— 这是账号上限，不是条数上限。
        # 同一个人继续说走上面的 mapping 分支，不受影响。
        mapping[su] = None
    return mapping


def _anon_plan(session, con, circle, job, value):
    """匿名帖：从原帖搬评论，管理员 + 填充号形成讨论。

    返回 (待发列表, 状态, 说明)。列表最多一条，一轮只发一条。
    """
    src = _feed_comments(session, job['source_feed'])
    if not src:
        return [], 'waiting', '原帖还没有评论，过会儿再看'
    selected=job.get('selected_comments')
    if selected is not None:
        import scheduled_comments
        src=scheduled_comments.filter_source(src,selected,con,circle,int(time.time()))
        if not src:
            return [], 'done', '已选评论已变更或审核未通过'

    poster = str(job['actor'])
    poster_is_admin = str(poster) == str(session.uid)
    # 匿名帖认人靠 userName：平台把所有人的 userId 都换成了同一个假 ID
    _uid, source_author = _author_info(session, job['source_feed'])

    # 已经搬过的正文，按内容查重
    done = set()
    for (c,) in con.execute('SELECT content FROM comment_sent WHERE circle=? AND feed_id=?',
                            (circle, str(job['feed_id']))):
        done.add(str(c).strip())
    # 扣在待审核里的、已经否掉的、已经通过的，都不要再当候选，
    # 否则每轮都会重新挑到它、重复扣一遍。通过的那条由 _approved 单独发。
    for (c,) in con.execute('SELECT content FROM comment_review WHERE circle=? AND feed_id=?',
                            (circle, str(job['feed_id']))):
        done.add(str(c).strip())

    # 原帖评论 ID -> 我们发出的评论 ID，回复要挂到对应的那条下面
    ours_map = {}
    for sc, cid in con.execute(
            "SELECT source_comment,comment_id FROM comment_sent "
            "WHERE circle=? AND feed_id=? AND state='verified' AND source_comment IS NOT NULL "
            "AND source_comment<>''", (circle, str(job['feed_id']))):
        if sc and cid:
            ours_map[str(sc)] = str(cid)

    # 管理员发匿名帖后，帖主身份就是管理员；贴主评论由管理员直接发。
    # 其余发言人仍然只能用普通填充号，不能把管理员当路人账号使用。
    try:
        fillers = [str(u.get('userId')) for u in anonymous_identity.users(
            session, circle, minimum=0 if poster_is_admin else 3)]
    except Exception:
        return [], 'waiting', '填充账号读取失败'
    # 手动排期选评论：不受自动条数上限限制，也不使用自动身份池；
    # 可用账号 = 填充号减去不参与互动/普通评论的账号，最多自然就是 19 个。
    if selected is not None:
        from actor_preferences import comment_mutes
        fillers=[u for u in fillers if u not in comment_mutes(con,circle)]
    if len(fillers) < 3 and selected is None and not poster_is_admin:
        return [], 'skipped', '填充账号不足 3 个，已停止'

    if selected is not None:
        pool = fillers
    else:
        pool = _pool_of(con, circle, job, fillers)
    # 自动评论搬够条数就收工；手动选评论不设这个上限。
    # 任务 H：彻底取消管理员匿名搬运自评，不再为管理员楼主保留搬运映射。
    if selected is None:
        _over, _cap = _cap_reached(con, circle, job, pool)
        if _over:
            return [], 'done', '这条帖已经搬够 %d 条' % _cap
    mapping = _actor_map(con, circle, job, src, poster, source_author, pool)
    if poster not in pool:
        for _k, _v in list(mapping.items()):
            if _v == poster:
                mapping[_k] = None
    cands = _anon_candidates(src, done)
    if not cands:
        if selected is not None:
            return [], 'done', '已选评论处理完毕'
        return [], 'waiting', '原帖暂时没有新的可搬内容'

    cands.sort(key=lambda c: (-c['heat'], c['depth'], c['order']))
    _noid = 0
    _held = 0
    for cand in cands:
        su = cand['source_user']
        actor = mapping.get(su)
        if not actor:
            _noid += 1
            continue
        reply_to = ''
        if cand['reply_source']:
            reply_to = ours_map.get(cand['reply_source'], '')
            if not reply_to:
                continue      # 父评论还没搬出去，先跳过，等它发出来
        # 照搬原帖的时间差：这条下面有人隔 12 分钟回复，我们就隔 12 分钟再发下一条
        if (not cand['reply_source'] and not (poster_is_admin and actor == poster)
                and not _top_comment_allowed(con,circle,job['feed_id'],poster,actor)):
            continue
        if cand.get('review'):
            # 这条要圈主先审。它下面挂着的回复自然也发不出去（父评论不存在），
            # 但同帖其他讨论链照常发，不受影响。
            _hold(con, circle, job, cand, actor)
            _held += 1
            continue
        gap_s = _clamp_gap(_next_gap(src, cand))
        why = cand['why']
        if gap_s:
            why = '%s（原帖隔 %d 分钟，照搬）' % (why, max(1, int(round(gap_s / 60.0))))
        return [{'actor': actor,
                 'kind': 'poster' if su == source_author else 'filler',
                 'content': cand['content'],
                 'reply_to': reply_to, 'reply_to_name': '',
                 'source_comment': cand['source_comment'],
                 'source_user': su,
                 'by_author': su == source_author,
                 'ad': cand.get('ad'),
                 'gap_s': gap_s,
                 'backlog': len(cands)}], 'go', why
    # 剩下的全是「原帖里的人比我们的号多」，再盯下去也搬不动了，收工
    if cands and _held and _noid + _held == len(cands):
        return [], 'waiting', '有 %d 条评论等你审核，审完才会继续' % _held
    if cands and _noid == len(cands):
        return [], 'done', '原帖讨论的人比我们的账号多，剩下的搬不过来了'
    return [], 'waiting', '没有可用身份，等讨论继续'


# ---------------------------------------------------------------- 定时执行

def _expire_cross_day(con, circle, now):
    """评论只在当天发；前一天没发出去的任务直接过期，避免开关打开后集中补发。"""
    today=time.strftime('%Y-%m-%d',time.localtime(now))
    stale='跨日未发，已过期（评论只在当天发送）'
    con.execute(
        "UPDATE comment_jobs SET state='skipped',detail=? "
        "WHERE circle=? AND state IN ('pending','waiting') AND ("
        "(COALESCE(day,'')<>'' AND day<>?) OR "
        "(COALESCE(day,'')='' AND COALESCE(created,0)>0 AND date(created,'unixepoch','+8 hours')<>?))",
        (stale,circle,today,today))
    con.execute(
        "UPDATE comment_review SET state='rejected',decided=?,why=? "
        "WHERE circle=? AND state IN ('pending','approved') AND ("
        "(COALESCE(job,'')<>'' AND job IN (SELECT id FROM comment_jobs WHERE circle=? AND state='skipped' AND detail=?)) OR "
        "(COALESCE(created,0)>0 AND date(created,'unixepoch','+8 hours')<>?))",
        (now,stale,circle,circle,stale,today))


def tick(session, con, circle, now=None):
    # 每轮先把待审评论攒一批一起审，发送时直接用结论，不再逐条调模型。
    try:
        import os as _os
        from pathlib import Path as _Path
        _batch_review_pending(con, circle, _Path(_os.environ['HUYOU_WORK'])/'model-key.dpapi',admin_id=session.uid)
    except Exception:
        pass
    """到点的任务跑一轮。发一条就收工，不在一轮里连发。"""
    schema(con)
    now = int(time.time() if now is None else now)
    cleanup(con, circle, now)      # 关掉自动评论的学校也照清，不然死数据一直堆
    _expire_cross_day(con, circle, now)
    value = cfg(con, circle)
    # 压太久的先清掉。跟开关无关 —— 总开关关着的时候也要清，
    # 否则关几天再打开，一堆过期任务全躺在库里等着涌出来。
    late = con.execute("UPDATE comment_jobs SET state='skipped',detail=? "
                       "WHERE circle=? AND state IN ('pending','waiting') "
                       "AND COALESCE(next_at,0)>0 AND COALESCE(next_at,0)<?",
                       ('积压超过 %d 小时，没再补发' % (BACKLOG_MAX // 3600),
                        circle, now - BACKLOG_MAX))
    # 这条 UPDATE 即使一行没改也已经开了写事务；必须无条件提交。
    # 否则下一句平台请求会攥着本校写锁，别的线程/学校就撞 database is locked。
    con.commit()
    # 圈子的评论时钟没到就整轮跳过。它保证任意两条评论之间至少隔 CLOCK_GAP，
    # 跟具体是哪个任务无关。
    clock = con.execute('SELECT next_at FROM comment_clock WHERE circle=?', (circle,)).fetchone()
    if clock and int(clock[0] or 0) > now:
        return {'skipped': '节奏等待'}
    try:
        keyword = keyword_comments.tick(session, con, circle, now, _send, _record,
                                        random.randint(*CLOCK_GAP), _verify)
        if keyword:
            return keyword
    except Exception as error:
        errlog.note('关键词评论巡检失败 %s' % type(error).__name__)
    if not value.get('enabled'):
        return {'skipped': '未启用'}
    # 关掉的那一类直接从查询里排掉，不能在循环里 continue：
    # 被跳过的行不推进 next_at，下一轮还在队头，另一类永远轮不到。
    kinds = []
    if not fp.PAUSED and value.get('normal_enabled', True):
        kinds.append("'normal'")
    if value.get('anonymous_enabled', True):
        kinds.append("'anonymous'")
    if not kinds:
        return {'skipped': '两类评论都关着'}
    rows = con.execute("SELECT id,feed_id,source_feed,actor,kind,state,attempts,created,tier "
                       "FROM comment_jobs WHERE circle=? AND state IN ('pending','waiting') "
                       "AND COALESCE(next_at,0)<=? AND kind IN (%s) AND (?=0 OR actor=?) "
                       "ORDER BY COALESCE(next_at,0) LIMIT 3" % ','.join(kinds),
                       (circle, now,int(fp.PAUSED),str(session.uid))).fetchall()
    if not rows:
        return {'due': 0}
    done = []
    for uid, feed, source, actor, kind, state, attempts, created, tier in rows:
        job = {'id': uid, 'feed_id': feed, 'source_feed': source, 'actor': actor,
               'kind': kind, 'tier': tier}
        # 原子认领：并发执行时只有一个线程能把 next_at 推走，其余线程抢不到就跳过，

        if not con.execute('UPDATE comment_jobs SET next_at=? WHERE circle=? AND id=? '
                           'AND COALESCE(next_at,0)<=?', (now + 600, circle, uid, now)).rowcount:
            con.commit()
            continue
        con.commit()
        raw=con.execute('SELECT value FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
        if raw:
            post=json.loads(raw[0])
            if post.get('manual_schedule_id') is not None:
                job['selected_comments']=post.get('selected_comments') or {}
        # 帖子还在吗：被删了就不用评论了
        active = con.execute("SELECT 1 FROM comment_jobs WHERE circle=? AND id=? "
                             "AND state IN ('pending','waiting')", (circle, uid)).fetchone()
        if not active:
            continue
        try:
            if _target_post_gone(session, feed):
                _cancel_feed_comments(con, circle, feed)
                continue
        except Exception as error:
            con.execute("UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?",
                        (now + NORMAL_RETRY, ('暂无法确认原帖状态：' + str(error))[:300], circle, uid))
            con.commit()
            continue
        # 条数兜底。真正的上限是身份池（常规 11 个、全量 15~20 个），这里只防异常刷爆
        limit = ANON_HARD_MAX
        n = con.execute('SELECT count(*) FROM comment_sent WHERE circle=? AND feed_id=?',
                        (circle, str(feed))).fetchone()[0]
        if n >= limit:
            con.execute("UPDATE comment_jobs SET state='done',detail=? WHERE circle=? AND id=?",
                        ('已经发满 %d 条' % limit, circle, uid))
            con.commit()
            continue
        try:
            # 圈主刚点通过的，先把它发掉，不再重新规划 —— 否则它会被当成「已搬过」跳过
            _ap, _ap_why = _approved(con, circle, feed)
            if _ap_why:
                con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                            (now + 600, _ap_why, circle, uid))
                con.commit()
                continue
            if _ap:
                plan, verdict, why = [_ap], 'go', '圈主已通过，按原计划发出'
            elif kind == 'anonymous':
                plan, verdict, why = _anon_plan(session, con, circle, job, value)
            else:
                plan, verdict, why = _plan_normal(session, con, circle, job)
        except Exception as e:
            errlog.note('评论规划失败 %s' % type(e).__name__)
            con.execute('UPDATE comment_jobs SET attempts=attempts+1,next_at=?,detail=? WHERE circle=? AND id=?',
                        (now + NORMAL_RETRY, str(e)[:200], circle, uid))
            con.commit()
            continue

        if verdict == 'skipped':
            con.execute("UPDATE comment_jobs SET state='skipped',detail=? WHERE circle=? AND id=?",
                        (why[:300], circle, uid))
            con.commit()
            continue
        if verdict == 'waiting':
            # 有评论扣在待审核里，就不能按「48 小时没新内容」收工，
            # 否则圈主晚审一天，这条帖子的评论就废了。
            if con.execute("SELECT 1 FROM comment_review WHERE circle=? AND feed_id=? "
                           "AND state IN ('pending','approved') LIMIT 1",
                           (circle, str(feed))).fetchone():
                con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                            (now + 1800, '等你审核评论', circle, uid))
                con.commit()
                continue
            # 原帖可能过一阵才火起来，评论会陆续变多，所以这里不按「失败次数」算。
            # 但连续 48 小时一条都没搬成，就没必要再盯着了 —— 每轮检测都要拉一遍原帖评论。
            # 「48 小时」从最后一次搬成算，不是从任务建立算：刚火起来的帖子不能被提前收工。
            last_ok = con.execute(
                'SELECT max(created) FROM comment_sent WHERE circle=? AND feed_id=?',
                (circle, str(feed))).fetchone()[0]
            base = int(last_ok or created or 0)
            if now - base > IDLE_HOURS * 3600:
                con.execute("UPDATE comment_jobs SET state='done',detail=? WHERE circle=? AND id=?",
                            ('连续 %d 小时没有新内容，收工' % IDLE_HOURS, circle, uid))
            else:
                # 检测间隔逐步拉长：2 小时 → 4 小时 → 8 小时封顶，越查越省。
                step = ANON_RETRY if kind == 'anonymous' else NORMAL_RETRY
                retry = min(12 * 3600, int(step) * (2 ** min(int(attempts), 2)))
                con.execute('UPDATE comment_jobs SET attempts=attempts+1,next_at=?,detail=? '
                            'WHERE circle=? AND id=?', (now + retry, why[:300], circle, uid))
            con.commit()
            continue
        if verdict == 'done':
            con.execute("UPDATE comment_jobs SET state='done',detail=? WHERE circle=? AND id=?",
                        (why[:300], circle, uid))
            con.commit()
            continue

        # 真发。一轮只发一条，剩下的留到下一轮。
        item = plan[0]

        # 静音只管搬运类工作，不影响关键词/AI 回复。管理员账号不受限。
        from actor_preferences import comment_mutes
        if kind == 'normal' and str(item.get('actor')) in comment_mutes(con,circle) and item.get('kind') != 'admin':
                if item.get('review_id'):
                    con.execute("UPDATE comment_review SET state='rejected',decided=? WHERE circle=? AND id=?",(now,circle,item['review_id']))
                con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',(now+600,'账号不参与普通评论',circle,uid))
                con.commit()
                continue
        import subject_policy
        _policy = ('评论包含具体班级或年级专业信息' if class_information(item['content'])
                   else subject_policy.publish_reason(con, circle, {'content': item['content']}, now))
        if _policy:
            con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                        (now + 3600, '评论内容规则拦截：' + _policy[:180], circle, uid))
            con.commit()
            errlog.note('评论内容规则拦截：' + _policy[:180])
            continue
        is_poster_admin = (item.get('kind') == 'poster' and str(item.get('actor')) == str(session.uid))
        if fp.PAUSED:continue
        if (not item.get('reply_to') and not is_poster_admin
                and not _top_comment_allowed(con,circle,feed,job['actor'],item['actor'])):
            if item.get('review_id'):
                con.execute("UPDATE comment_review SET state='rejected',decided=? WHERE circle=? AND id=?",(now,circle,item['review_id']))
            con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                        (now+60,'该账号已发主评论，或本帖主评论已达 19 条',circle,uid))
            con.commit()
            continue
        import catalog_review
        from pathlib import Path
        import os
        audit = None
        if item.get('review_id'):
            _row = con.execute("SELECT state,why FROM comment_review WHERE circle=? AND id=?",
                               (circle, item['review_id'])).fetchone()
            if _row and _row[0] == 'approved':
                audit = ''
            elif _row and _row[0] == 'rejected':
                audit = str(_row[1] or '规则词表审核不通过')
        if audit is None:
            try:
                con.commit()
                audit=catalog_review.review(con,circle,Path(os.environ['HUYOU_WORK'])/'model-key.dpapi',
                                            item['content'],int(time.time()),'搬运评论',stage='随帖评论',ref=uid)
                if item.get('review_id'):
                    con.execute("UPDATE comment_review SET state=?,why=?,decided=? WHERE circle=? AND id=?",
                                ('rejected' if audit else 'approved', (audit or '')[:180], now, circle, item['review_id']))
                    con.commit()
            except Exception:

                audit=''
        if audit:
            if item.get('review_id'):
                con.execute("UPDATE comment_review SET state='rejected',why=?,decided=? WHERE circle=? AND id=?",
                            (audit[:180], now, circle, item['review_id']))
            con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                        (now + (60 if item.get('review_id') else 3600), audit[:180], circle, uid))
            con.commit()
            continue
        # 双保险：同帖同内容已发过、或同一源评论已搬过，都不再发
        if _already(con, circle, feed, item['content']):
            con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                        (now + 60, '同内容已发过，跳过', circle, uid))
            con.commit()
            continue
        _src = str(item.get('source_comment') or '')
        if _src and con.execute("SELECT 1 FROM comment_sent WHERE circle=? AND feed_id=? "
                                "AND source_comment=? AND state='verified' LIMIT 1",
                                (circle, str(feed), _src)).fetchone():
            con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                        (now + 60, '同一源评论已搬过，跳过', circle, uid))
            con.commit()
            continue
        if item.get('kind') == 'admin':
            # 严禁用管理员账号去评论其他帖子，仅帖主本人追评/楼中楼由管理员发出
            con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                        (now + 60, '非帖主评论禁止使用管理员账号，已跳过', circle, uid))
            con.commit()
            continue
        if is_poster_admin:
            try:
                res = {'status': 'disabled', 'desc': '管理员匿名搬运评论已取消'}
            except Exception as e:
                con.execute('UPDATE comment_jobs SET attempts=attempts+1,next_at=?,detail=? '
                            'WHERE circle=? AND id=?',
                            (now + NORMAL_RETRY, type(e).__name__, circle, uid))
                con.commit()
                continue
        else:
            try:
                res = _send(session, circle, feed, item['actor'], item['content'], item.get('reply_to'))
            except Exception as e:
                con.execute('UPDATE comment_jobs SET attempts=attempts+1,next_at=?,detail=? WHERE circle=? AND id=?',
                            (now + NORMAL_RETRY, type(e).__name__, circle, uid))
                con.commit()
                continue
        status = res.get('status')
        cid = str((res.get('data') or {}).get('commentId') or '')
        if status == 100000 and cid:
            # 回读确认真的挂上去了（回复查楼中楼，顶层查帖子评论）
            seen = _verify(session, feed, cid, item.get('reply_to'))
            flag = 'ad' if item.get('ad') else ''      # 疑似广告：照发，记录里标红等圈主审
            if seen:
                _record(con, circle, uid, feed, item['actor'], item['content'], cid,
                        item.get('reply_to'), item.get('reply_to_name'), 'verified', why,
                        item.get('source_comment'), flag)
                if item.get('review_id'):
                    con.execute("UPDATE comment_review SET state='sent',decided=? "
                                "WHERE circle=? AND id=?",
                                (int(time.time()), circle, item['review_id']))
            else:
                _hide(session, circle, cid)
                _record(con, circle, uid, feed, item['actor'], item['content'], cid,
                        item.get('reply_to'), item.get('reply_to_name'), 'hidden', '回读不到，已撤回',
                        item.get('source_comment'), flag)
            # 记住这次身份分配，下一轮同一个发言人还用这个号
            if item.get('source_user') and item.get('actor'):
                try:
                    con.execute('INSERT OR REPLACE INTO comment_actors VALUES(?,?,?,?,?,?,?)',
                                (circle, uid, str(item['source_user']), str(item['actor']),
                                 str(item.get('kind') or 'filler'), why[:100], int(time.time())))
                except Exception:
                    errlog.note('身份映射写入失败')
            # 原帖隔多久就隔多久。gap_s 一直在算，也写进了说明里，
            # 但以前没接到 wait 上，说明写着「照搬」其实没照搬。
            gap_s = int(item.get('gap_s') or 0)
            if kind == 'anonymous':
                # 匿名帖不结束，接着搬（原帖可能还在长评论）。
                # 采集时就有的那批尽量 8 小时内搬完，之后新增的摊到 48 小时内。
                wait = max(_pace_gap(now, created, int(item.get('backlog') or 0)), gap_s)
                con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                            (now + wait, why[:300], circle, uid))
            else:
                # 普通帖：搬完整棵讨论树才收工。
                # plan 一轮只有一条，用 len(plan)-1 算剩余永远是 0，发一条就结束了。
                # backlog 是这一轮还没搬的候选总数，减掉马上要发的这条才是真的剩余。
                left = max(0, int(item.get('backlog') or 1) - 1)
                wait = max(_pace_gap(now, created, left) if left else 0, gap_s)
                con.execute('UPDATE comment_jobs SET next_at=?,detail=? WHERE circle=? AND id=?',
                            (now + wait,
                             ('还剩 %d 条' % left) if left else why[:300], circle, uid))
                if not left:
                    con.execute("UPDATE comment_jobs SET state='done' WHERE circle=? AND id=?", (circle, uid))
            # 这条发出去了，圈子的评论时钟往后推。下一条不管是哪个任务，都要等。
            con.execute('INSERT OR REPLACE INTO comment_clock VALUES(?,?)',
                        (circle, now + random.randint(*CLOCK_GAP)))
            con.commit()
            done.append({'job': uid, 'comment': cid, 'content': item['content']})
            break
        else:
            detail = str(res.get('desc') or res.get('message') or res.get('msg')
                         or ('平台拒绝（状态 %s）' % status))[:200]
            post_gone = False
            if _deleted_comment_target(res):
                post_gone = not item.get('reply_to')
                if not post_gone:
                    try:
                        post_gone = _target_post_gone(session, feed)
                    except Exception:
                        pass  # 无法核验时保留任务，不把楼中楼目标失效视作原帖删除。
            if post_gone:
                detail = _cancel_feed_comments(con, circle, feed) + '；' + detail
            _record(con, circle, uid, feed, item['actor'], item['content'], '',
                    item.get('reply_to'), item.get('reply_to_name'), 'failed', detail,
                    item.get('source_comment'), 'ad' if item.get('ad') else '')
            if post_gone:
                continue
            if attempts + 1 >= PLATFORM_GIVE_UP:
                # 一直被平台拒，多半是这条帖本身有问题，别再烧接口了
                con.execute("UPDATE comment_jobs SET state='skipped',attempts=attempts+1,detail=? "
                            'WHERE circle=? AND id=?', ('平台连续拒绝：' + detail[:180], circle, uid))
            else:
                con.execute('UPDATE comment_jobs SET attempts=attempts+1,next_at=?,detail=? WHERE circle=? AND id=?',
                            (now + NORMAL_RETRY, detail, circle, uid))
            con.commit()
            break
    return {'due': len(rows), 'sent': done}


# ---------------------------------------------------------------- 给页面看

def records(con, circle, limit=60, *, ads_only=False):
    schema(con)
    out = []
    filter_sql = " AND state='verified' AND flag='ad'" if ads_only else ''
    rows = con.execute("SELECT id,feed_id,actor,content,comment_id,reply_to,reply_to_name,"
                       "created,state,detail,flag,job FROM comment_sent WHERE circle=?" + filter_sql +
                       " ORDER BY created DESC LIMIT ?", (circle, limit)).fetchall()
    names = {}
    try:
        for (raw,) in con.execute("SELECT value FROM hot_sources WHERE circle=?", (circle,)).fetchall():
            d = json.loads(raw)
            if d.get('id'):
                names[str(d['id'])] = str(d.get('content') or '')[:60]
    except Exception:
        pass
    feeds = {}
    for (raw,) in con.execute('SELECT value FROM posting_queue WHERE circle=?', (circle,)).fetchall():
        try:
            d = json.loads(raw)
        except Exception:
            continue
        if d.get('feed_id'):
            feeds[str(d['feed_id'])] = {'content': str(d.get('content') or '')[:60],
                                        'url': d.get('url') or '',
                                        'source': str(d.get('material_source') or '')}
    for uid, feed, actor, content, cid, reply_to, reply_name, created, state, detail, flag, job in rows:
        f = feeds.get(str(feed)) or {}
        out.append({'id': uid, 'feed_id': str(feed), 'actor': str(actor), 'content': content,
                    'comment_id': str(cid or ''), 'reply_to': str(reply_to or ''),
                    'reply_to_name': str(reply_name or ''), 'created': created,
                    'state': state, 'detail': detail or '',
                    'flag': str(flag or ''),
                    'comment_origin': 'keyword' if str(job or '').startswith('keyword:') else '',
                    'feed_content': f.get('content', ''), 'url': f.get('url', ''),
                    'source': f.get('source', '')})
    return out


def stats(con, circle):
    schema(con)
    total = con.execute('SELECT count(*) FROM comment_sent WHERE circle=?', (circle,)).fetchone()[0]
    ok = con.execute("SELECT count(*) FROM comment_sent WHERE circle=? AND state='verified'",
                     (circle,)).fetchone()[0]
    wait = con.execute("SELECT count(*) FROM comment_jobs WHERE circle=? AND state IN ('pending','waiting')",
                       (circle,)).fetchone()[0]
    # 待审核：发出去了、判为疑似广告、还没点保留也没点删除
    review_n = con.execute("SELECT count(*) FROM comment_sent WHERE circle=? AND state='verified' "
                           "AND flag='ad'", (circle,)).fetchone()[0]
    # 发之前就扣下来、等圈主点头的（跟上面那个「已发出、疑似广告」不是一回事）
    pending = con.execute("SELECT count(*) FROM comment_review WHERE circle=? AND state='pending'",
                          (circle,)).fetchone()[0]
    return {'total': total, 'verified': ok, 'waiting': wait, 'review': review_n,
            'pending_review': pending}


def pending_list(con, circle, limit=100):
    """等圈主点头的评论。带上原帖片段，圈主不用跳来跳去。"""
    schema(con)
    out = []
    rows = con.execute("SELECT id,feed_id,actor,content,why,created,state,thread "
                       "FROM comment_review WHERE circle=? AND state='pending' "
                       "ORDER BY created LIMIT ?", (circle, limit)).fetchall()
    feeds = {}
    for (val,) in con.execute('SELECT value FROM posting_queue WHERE circle=?', (circle,)).fetchall():
        try:
            d = json.loads(val)
        except Exception:
            continue
        if d.get('feed_id'):
            feeds[str(d['feed_id'])] = str(d.get('content') or '')[:60]
    for rid, feed, actor, content, why, created, state, thread in rows:
        out.append({'id': rid, 'feed_id': str(feed or ''), 'actor': str(actor or ''),
                    'content': content or '', 'why': why or '',
                    'created': created, 'state': state,
                    'feed_content': feeds.get(str(feed), '')})
    return out


def decide(con, circle, rid, ok):
    """圈主点通过 / 不通过。通过的下轮 tick 就发，不通过的以后不再产生。"""
    schema(con)
    rid = str(rid or '')
    if not rid:
        raise ValueError('缺少编号')
    row = con.execute('SELECT state FROM comment_review WHERE circle=? AND id=?',
                      (circle, rid)).fetchone()
    if not row:
        raise ValueError('找不到这条评论')
    if str(row[0]) not in ('pending', 'approved'):
        return {'ok': True, 'state': str(row[0])}
    con.execute('UPDATE comment_review SET state=?,decided=? WHERE circle=? AND id=?',
                ('approved' if ok else 'rejected', int(time.time()), circle, rid))
    con.commit()
    return {'ok': True, 'state': 'approved' if ok else 'rejected'}


def retract(session, con, circle, record_id):
    """页面「撤回」：撤掉已经发出去的填充评论或关键词评论。"""
    schema(con)
    rid = str(record_id or '')
    row = con.execute(
        "SELECT feed_id,comment_id,state,reply_to FROM comment_sent WHERE circle=? AND id=?",
        (circle, rid)).fetchone()
    if not row:
        raise ValueError('找不到这条评论')
    feed, cid, state, reply_to = (str(row[0] or ''), str(row[1] or ''),
                                  str(row[2] or ''), str(row[3] or ''))
    if state in ('hidden', 'deleted'):
        return {'ok': True, 'state': 'hidden'}
    if not cid:
        raise ValueError('这条评论没有平台编号，无法撤回')
    res = _hide(session, circle, cid)
    ok = (res or {}).get('status') == 100000
    if not ok and (not feed or not _gone(session, feed, cid, reply_to)):
        raise ValueError('平台未确认撤回，请稍后重试')
    con.execute("UPDATE comment_sent SET state='hidden',detail=?,flag='' WHERE circle=? AND id=?",
                ('页面撤回', circle, rid))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle, 'content_patrol', int(time.time()), json.dumps(
                    {'action': '页面撤回评论', 'record': rid, 'comment_id': cid,
                     'feed_id': feed, 'result': '已撤回'}, ensure_ascii=False)))
    con.commit()
    return {'ok': True, 'state': 'hidden'}


def review(con, circle, session, body):
    """圈主审一条疑似广告。

    keep   = 保留，清掉标记，当一条正常评论
    delete = 删除，用管理员账号把那条评论真删掉
    """
    schema(con)
    cid = str(body.get('comment_id') or '')
    if not cid:
        raise ValueError('缺少评论编号')
    row = con.execute('SELECT state FROM comment_sent WHERE circle=? AND comment_id=?',
                      (circle, cid)).fetchone()
    if not row:
        raise ValueError('找不到这条评论')
    if str(body.get('decision') or '') == 'keep':
        con.execute("UPDATE comment_sent SET flag='' WHERE circle=? AND comment_id=?",
                    (circle, cid))
        con.commit()
        return {'ok': True, 'deleted': False}
    res = _hide(session, circle, cid)
    ok = (res or {}).get('status') == 100000
    # 删不掉也把标记清掉，不然会一直挂在待审核里，圈主没法收尾
    con.execute("UPDATE comment_sent SET state='hidden',flag='' WHERE circle=? AND comment_id=?",
                (circle, cid))
    con.commit()
    if not ok:
        errlog.note('删除疑似广告评论没成功 %s' % cid)
    return {'ok': True, 'deleted': ok}


def keyword_visibility(session, con, circle, record_id):
    row = con.execute(
        "SELECT feed_id,comment_id FROM comment_sent WHERE circle=? AND id=? "
        "AND job LIKE 'keyword:%' AND state IN ('verified','submitted')",
        (circle, str(record_id or '')),
    ).fetchone()
    if not row or not all(str(value or '').isdigit() for value in row):
        raise ValueError('此评论没有可复查的平台编号')
    if not session.authorized:
        return {'visibility': 'unknown'}
    feed, comment_id = map(str, row)
    score = 0
    cursors = {'0'}
    try:
        for _ in range(5):
            response = session.core('/v8/comment/list', {
                'feed_id': feed, 'stpl': STPL, 'count': 20, 'page': 1, 'score': score,
            })
            if response.get('status') != 100000:
                break
            data = response.get('data') or {}
            rows = data.get('list')
            if not isinstance(rows, list):
                break
            if any(str(item.get('commentId')) == comment_id for item in rows):
                return {'visibility': 'visible'}
            more = (data.get('pageInfo') or {}).get('hasMore')
            if more is False or more == 0:
                return {'visibility': 'not_visible'}
            score = (data.get('pageInfo') or {}).get('score')
            if not more or score in (None, '') or str(score) in cursors:
                break
            cursors.add(str(score))
    except Exception:
        pass
    return {'visibility': 'unknown'}


def handle(session, con, circle, body):
    action = body.get('action') or 'list'
    if action == 'list':
        return {'items': records(con, circle, int(body.get('limit') or 60)),
                'stats': stats(con, circle),
                'alert': alert(con, circle)}
    if action == 'keyword_visibility':
        return keyword_visibility(session, con, circle, body.get('id'))
    if action == 'retract':
        return retract(session, con, circle, body.get('id'))
    if action == 'keyword_list':
        return keyword_comments.config(con, circle)
    if action == 'keyword_toggle':
        if not isinstance(body.get('enabled'), bool):
            raise ValueError('开关值无效')
        return keyword_comments.toggle(con, circle, body['enabled'])
    if action == 'keyword_save':
        return keyword_comments.save(con, circle, session, body)
    if action == 'ad_list':
        return {'items': records(con, circle, 200, ads_only=True)}
    if action == 'stats':
        return stats(con, circle)
    if action == 'review':
        return review(con, circle, session, body)
    if action == 'pending':
        return {'items': pending_list(con, circle, int(body.get('limit') or 100)),
                'stats': stats(con, circle)}
    if action == 'approve':
        return decide(con, circle, body.get('id'), True)
    if action == 'reject':
        return decide(con, circle, body.get('id'), False)
    if action == 'dismiss':
        dismiss_alert(con, circle, body.get('key') or '')
        return {'ok': True}
    raise ValueError('未知操作')
