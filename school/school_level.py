"""学校层次：专科圈子不采考研、保研这类素材。

专科学校的学生不走考研这条路，抓进来发出去，圈子里的人一看就知道是搬的。
判定顺序：圈主自己确认过的资料 → 核对过的名单 → 校名关键词 → 兜底本科。
判不出来一律按本科走，宁可放过也不乱拦。

「专升本」是专科学校的强相关内容，带这个词的一律不拦。
"""
import re

VOCATIONAL = {}

_BACHELOR = re.compile(r'职业技术大学|职业大学')
_VOCATIONAL = re.compile(r'职业技术学院|职业学院|高等专科学校|专科学校')

# 考研、保研这一路。故意不放「上岸」「二战」「三战」「导师」「夏令营」——
# 这几个词在别的语境里太常见：考公也叫上岸，有人把人生写成「一战二战」，
# 放进去会把正常帖子一起误伤。
GRAD = re.compile('考研|保研|读研|研究生|推免|复试|调剂|初试|学硕|专硕|'
                  '国家线|院校线|拟录取|研友|考纲|硕导|博导|直博|'
                  '研一|研二|研三|研0|考博')
# 专科学校的专升本内容是强相关，带这些词的一律放过
KEEP = re.compile('专升本|专转本|对口升学|职业本科')


def by_name(name):
    """只看校名能判出什么层次，判不出返回空串。"""
    name = str(name or '').strip()
    if not name:
        return ''
    if _BACHELOR.search(name):
        return '本科'
    if _VOCATIONAL.search(name):
        return '专科'
    return ''


def level(con, circle):
    """这所学校的层次：本科 / 专科。

    不做缓存：圈主在后台改完要立刻生效，缓存了就得重启进程。
    """
    key = str(circle)
    out = ''
    try:
        import school_profile
        out = school_profile.load(con, circle).get('level') or ''
    except Exception:
        out = ''
    if out:
        return out
    if key in VOCATIONAL:
        return '专科'
    try:
        import material_store
        return by_name(material_store.school_name(con, circle)) or '本科'
    except Exception:
        return '本科'


SENIOR = re.compile(r'大四')


def senior_reason(con, circle, text):
    """专科三年制，没有大四；本科不受此条影响。"""
    if level(con, circle) != '专科':
        return ''
    if SENIOR.search(str(text or '')):
        return '与本校层次不符：专科三年制，没有大四'
    return ''


def offtopic(text):
    """专科圈子里不该出现的考研保研、或“大四”内容。"""
    text = str(text or '')
    if not text:
        return False
    if SENIOR.search(text):
        return True
    if not GRAD.search(text):
        return False
    return not KEEP.search(text)
