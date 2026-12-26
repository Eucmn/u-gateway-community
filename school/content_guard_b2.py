"""Night-slot content guidance plus deterministic disguise/hardware guards."""
import datetime
import json
import re
import sqlite3
import unicodedata
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Shanghai')

SEGMENTS = (
    ('evening', 19 * 60, 21 * 60, '傍晚/刚入夜',
     '晚饭、下课、社团、日常吐槽、校园闲聊',
     '不要写成深夜 emo，也不要出现已经熄灯、凌晨、睡前等深夜场景'),
    ('active', 21 * 60, 23 * 60, '晚间活跃期',
     '宿舍生活、学习/复习、情感/恋爱、热门话题',
     '不要写成清晨或刚下课，不要出现早八、早餐、晨跑等清晨场景'),
    ('bedtime', 23 * 60, 24 * 60, '较晚/睡前',
     '睡前碎碎念、emo、情感倾诉、明天早八焦虑',
     '不要出现中午食堂、下午满课、刚下课等白天场景'),
    ('late', 0, 5 * 60, '深夜/失眠',
     '失眠、熬夜赶作业/打游戏、深夜心事、安静树洞',
     '禁止出现「刚下课」「中午食堂排队」「下午满课」「早饭」等白天违和内容'),
    ('dawn', 5 * 60, 7 * 60, '凌晨/早起',
     '早起、早八、通宵到天亮、晨跑/早餐',
     '不要写成刚下课、午饭、下午满课等白天场景'),
)

ASSUMED_COMMENT_PATTERNS = (
    re.compile(r'看到.{0,6}(?:大家|你们).{0,6}(?:的|很多|好多)?评论'),
    re.compile(r'(?:谢谢|感谢).{0,6}(?:大家|各位|楼上|评论区).{0,8}(?:评论|建议|回复|留言)'),
    re.compile(r'(?:谢谢|感谢)\s*楼上'),
    re.compile(r'统一回复.{0,8}(?:大家|评论区|各位)'),
    re.compile(r'楼上.{0,4}(?:说得|说的).{0,3}(?:对|没错)'),
    re.compile(r'评论区.{0,6}(?:有人|大家|很多|好多).{0,6}(?:说|问|吐槽|建议|回复)'),
)

# Strong in-dorm / campus hardware claims. A term is allowed only when the
# same hardware keyword is present in this circle's confirmed knowledge text.
HARDWARE_PATTERNS = (
    re.compile(r'(?:在)?(?:宿舍|寝室|公寓)(?:里|内|中)?(?:用|使用|洗|做|有|配有|装了|带).{0,6}(?:洗衣机|独立厨房|厨房|空调|热水器|独卫|澡堂|淋浴|上床下桌)'),
    re.compile(r'(?:宿舍|寝室|公寓).{0,4}(?:独立厨房|洗衣机|空调|热水器|独卫|澡堂|淋浴)'),
    re.compile(r'(?:我们|咱们|我)(?:宿舍|寝室|公寓).{0,8}(?:独立厨房|洗衣机|空调|热水器|独卫|澡堂|淋浴)'),
    re.compile(r'(?:在)?(?:宿舍|寝室|公寓)(?:里|内|中)?(?:洗衣服|洗床单|做饭|洗澡)'),
)
HARDWARE_WORDS = ('洗衣机', '独立厨房', '厨房', '空调', '热水器', '独卫', '澡堂', '淋浴',
                  '上床下桌', '四人间', '六人间', '八人间')

# Hard misses for anonymous tree-hole material only. The rest of campus topics stay open.
ANON_HARD_TOPIC_PATTERNS = (
    re.compile(r'出售|出闲置|出物|转让|转卖|求购|收二手|收一个|低价出|闲置出售|二手交易|出二手'),
    re.compile(r'失物招领|捡到.{0,8}(?:校园卡|饭卡|身份证|钥匙|钱包|手机)|(?:校园卡|饭卡|身份证|钥匙|钱包|手机).{0,8}(?:丢了|丢失|找不到了)|寻找失主'),
    re.compile(r'拼车|顺风车|车找人|人找车|一起打车|找车友'),
    re.compile(r'(?:加|留|私聊|联系).{0,6}(?:微信|vx|wx|qq|QQ|手机号|电话)|(?:微信|vx|wx|qq|QQ|手机号|电话).{0,8}(?:联系|加|留|私聊|找我)|(?:找|寻找).{0,8}(?:人|同学).{0,10}(?:微信|qq|QQ|电话|手机号)'),
)

TOPIC_TAGS = (
    ('humor', re.compile(r'笑死|搞笑|哈哈|离谱|绷不住|段子|幽默|整活|乐死|笑不活|沙雕')),
    ('study', re.compile(r'考试|复习|期末|早八|作业|论文|绩点|上课|学习|四六级|考研|挂科|选课|课表')),
    ('dorm', re.compile(r'宿舍|室友|舍友|寝室|同寝|同宿舍|打呼噜|磨牙|卫生|查寝|断电')),
    ('emotion', re.compile(r'恋爱|男朋友|女朋友|暗恋|喜欢|分手|对象|相亲|感情|前任|表白|结婚|异地')),
    ('secret', re.compile(r'秘密|树洞|心事|不敢说|倾诉|崩溃|emo|焦虑|失眠|深夜|匿名')),
    ('ask', re.compile(r'求助|怎么办|求问|有没有|谁知道|建议|怎么|请问|捞人|寻物')),
    ('daily', re.compile(r'食堂|吃饭|天气|快递|校园|下课|社团|兼职|日常|吐槽|无聊|周末|外卖|洗澡|超市')),
)

# School-calendar nodes and explicit low-quality sexual innuendo.
FRESHMAN_MONTHS = (8, 9, 10)
OPENING_MONTHS = (2, 3, 8, 9, 10)
GRADUATION_MONTHS = (5, 6, 7)
SUMMER_BREAK_MONTHS = (6, 7, 8)
WINTER_BREAK_MONTHS = (11, 12, 1, 2)
LOW_QUALITY_PATTERNS = (
    re.compile(r'一丝不挂'),
    re.compile(r'全裸(?:体检|检查)?|裸体(?:体检|检查)?|裸检'),
    re.compile(r'光着身子.{0,8}(?:体检|检查)'),
)
FRESHMAN_NODE_PATTERNS = (
    re.compile(r'新生入学体检|入学体检|新生体检'),
    re.compile(r'军训'),
    re.compile(r'迎新(?:晚会|会|季|活动|工作|志愿者|现场)?'),
    re.compile(r'新生报到|新生入学|报到入学'),
)
OPENING_NODE_PATTERN = re.compile(r'(?:刚|才|现在|这两天|最近).{0,4}开学.{0,8}(?:选课|报到|军训|迎新)')
GRADUATION_NODE_PATTERNS = (
    re.compile(r'毕业答辩'),
    re.compile(r'离校退宿|退宿离校'),
    re.compile(r'拍毕业照|毕业照'),
    re.compile(r'毕业典礼|毕业离校|离校手续'),
    re.compile(r'散伙饭|毕业聚餐'),
)
SUMMER_BREAK_PATTERN = re.compile(
    r'(?:刚|才|已经|终于|现在|这两天|最近).{0,4}(?:放|开始放)?暑假'
    r'|放暑假了|暑假(?:开始|来了|到了)|正在放暑假|暑假中|暑假里'
)
WINTER_BREAK_PATTERN = re.compile(
    r'(?:刚|才|已经|终于|现在|这两天|最近).{0,4}(?:放|开始放)?寒假'
    r'|放寒假了|寒假(?:开始|来了|到了)|正在放寒假|寒假中|寒假里'
)
_SEASON_PAST = re.compile(
    r'去年|前年|以前|当时|那时候|那年|之前|往年|曾经|记得|回忆|结束了|结束后|过后|'
    r'上个(?:暑假|寒假|学期)|上学期|大一那年|大二那年|大三那年|大四那年|军训过|军训结束|'
    r'军训已经|军训回忆|怀念军训|毕业那年|大学的时候|读书的时候'
)
_SEASON_FUTURE = re.compile(r'明年|下一年|将来|以后|等到|如果|假如|计划|打算|预计|届时|下学期')


def anonymous_hard_topic_reason(text):
    """Only four hard-miss families for anonymous material; wide topics remain open."""
    value = _norm(text)
    for pattern in ANON_HARD_TOPIC_PATTERNS:
        match = pattern.search(value)
        if match:
            return '匿名硬伤：' + match.group(0)[:24]
    return ''


def topic_tag(text):
    value = _norm(text)
    for name, pattern in TOPIC_TAGS:
        if pattern.search(value):
            return name
    return 'daily'


def preferred_by_topic(candidates, recent_tags):
    """Prefer a different tag from the previous slot; fall back when the pool is one-tag only."""
    if not recent_tags or not candidates:
        return candidates
    avoid = str(recent_tags[-1])
    preferred = [item for item in candidates if topic_tag(item.get('content')) != avoid]
    return preferred or candidates


def _norm(text):
    return unicodedata.normalize('NFKC', str(text or ''))


def low_quality_reason(text):
    """Block explicit low-quality sexual innuendo in every month."""
    value = _norm(text)
    for pattern in LOW_QUALITY_PATTERNS:
        match = pattern.search(value)
        if match:
            return '低质擦边：' + match.group(0)[:24]
    return ''


def seasonal_guard_reason(text, now=None):
    """Deterministic school-calendar guard against clearly out-of-season campus posts.

    Freshman/military/registration nodes: 8-10; graduation: 5-7; present-tense
    summer/winter break must match the real month. Recollections and future
    plans are left to the existing semantic rules.
    """
    value = _norm(text)
    if not value:
        return ''
    now = int(datetime.datetime.now(TZ).timestamp() if now is None else now)
    month = datetime.datetime.fromtimestamp(now, TZ).month
    parts = re.split(r'[。！？!?；;\n，,]+', value)
    for part in parts:
        part = part.strip()
        if not part or _SEASON_PAST.search(part) or _SEASON_FUTURE.search(part):
            continue
        for pattern in FRESHMAN_NODE_PATTERNS:
            match = pattern.search(part)
            if match and month not in FRESHMAN_MONTHS:
                return '学期时效穿帮：%s只允许 8–10 月发布，当前是%d月' % (
                    match.group(0)[:16], month)
        match = OPENING_NODE_PATTERN.search(part)
        if match and month not in OPENING_MONTHS:
            return '学期时效穿帮：%s只允许开学季发布，当前是%d月' % (
                match.group(0)[:16], month)
        for pattern in GRADUATION_NODE_PATTERNS:
            match = pattern.search(part)
            if match and month not in GRADUATION_MONTHS:
                return '学期时效穿帮：%s只允许毕业季 5–7 月发布，当前是%d月' % (
                    match.group(0)[:16], month)
        match = SUMMER_BREAK_PATTERN.search(part)
        if match and month not in SUMMER_BREAK_MONTHS:
            return '学期时效穿帮：%s与当前%d月不符' % (match.group(0)[:16], month)
        match = WINTER_BREAK_PATTERN.search(part)
        if match and month not in WINTER_BREAK_MONTHS:
            return '学期时效穿帮：%s与当前%d月不符' % (match.group(0)[:16], month)
    return ''


def _dedupe_norm(text):
    """Keep only letters/numbers/CJK so punctuation, spaces and emoji cannot evade dedupe."""
    value = unicodedata.normalize('NFKC', str(text or '')).casefold()
    return ''.join(ch for ch in value if unicodedata.category(ch)[0] in ('L', 'N'))


def _grams(text, n=3):
    return {text[i:i + n] for i in range(max(0, len(text) - n + 1))}


def text_similarity(left, right):
    left = _dedupe_norm(left)
    right = _dedupe_norm(right)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if min(len(left), len(right)) < 10:
        return 0.0
    ga, gb = _grams(left), _grams(right)
    if not ga or not gb:
        return 0.0
    jaccard = len(ga & gb) / max(1, len(ga | gb))
    if jaccard < 0.35:
        return 0.0
    ratio = SequenceMatcher(None, left, right).ratio()
    return max(jaccard, ratio)


def history_duplicate_reason(con, circle, text, exclude_job=None, threshold=0.78):
    """Block text already scheduled, published or manually removed/deleted in this circle.

    Material IDs are irrelevant here: the comparison is on normalized full text,
    so a different material_source with the same or near-identical body is caught.
    Including scheduled rows also keeps the two off-peak cycles from repeating.
    """
    if con is None:
        return ''
    target = _dedupe_norm(text)
    if len(target) < 3:
        return ''
    try:
        rows = con.execute(
            "SELECT id,state,value FROM posting_queue WHERE circle=? AND ("
            "state IN ('scheduled','verified','submitted','unknown','deleted') OR "
            "(state='cancelled' AND (json_extract(value,'$.removed_by_user')=1 "
            "OR json_extract(value,'$.deleted')=1)))",
            (str(circle),),
        ).fetchall()
    except sqlite3.Error:
        return ''
    best = 0.0
    for uid, state, raw in rows:
        if exclude_job is not None and str(uid) == str(exclude_job):
            continue
        try:
            content = _dedupe_norm(json.loads(raw).get('content') or '')
        except (ValueError, TypeError, AttributeError):
            continue
        if not content:
            continue
        if content == target:
            score = 1.0
        else:
            if min(len(content), len(target)) < 10:
                continue
            if min(len(content), len(target)) / max(len(content), len(target)) < 0.45:
                continue
            score = text_similarity(content, target)
        if score >= threshold and score > best:
            best = score
            if best >= 1.0:
                break
    return '本圈历史重复内容（相似度 %.2f）' % best if best else ''


def assumed_comment_reason(text):
    """Return a Chinese reason when the text assumes an existing comment area."""
    value = _norm(text)
    for pattern in ASSUMED_COMMENT_PATTERNS:
        match = pattern.search(value)
        if match:
            return '假设已有评论区：' + match.group(0)[:24]
    return ''


def _knowledge_text(con, circle):
    if con is None:
        return ''
    try:
        rows = con.execute(
            "SELECT question,answer FROM knowledge WHERE circle=? ORDER BY updated DESC LIMIT 30",
            (str(circle),),
        ).fetchall()
    except Exception:
        return ''
    return '\n'.join('%s %s' % (str(q or ''), str(a or '')) for q, a in rows)


def hardware_conflict_reason(text, knowledge_text='', con=None, circle=''):
    value = _norm(text)
    for pattern in HARDWARE_PATTERNS:
        match = pattern.search(value)
        if not match:
            continue
        phrase = match.group(0)
        facts = knowledge_text if knowledge_text else _knowledge_text(con, circle)
        allowed = any(word in phrase and word in facts for word in HARDWARE_WORDS)
        if not allowed:
            return '校园设施穿帮：' + phrase[:32]
    return ''


def night_segment(now=None):
    now = int(now or datetime.datetime.now(TZ).timestamp())
    dt = datetime.datetime.fromtimestamp(now, TZ)
    minute = dt.hour * 60 + dt.minute
    if 19 * 60 <= minute < 21 * 60:
        key = 'evening'
    elif 21 * 60 <= minute < 23 * 60:
        key = 'active'
    elif 23 * 60 <= minute < 24 * 60:
        key = 'bedtime'
    elif 0 <= minute < 5 * 60:
        key = 'late'
    elif 5 * 60 <= minute < 7 * 60:
        key = 'dawn'
    else:
        return {'key': 'generic', 'label': '非匿名时段', 'start': '—', 'end': '—',
                'topics': '通用校园内容', 'avoid': ''}
    _, start, end, label, topics, avoid = next(row for row in SEGMENTS if row[0] == key)
    return {'key': key, 'label': label, 'start': _fmt(start), 'end': _fmt(end),
            'topics': topics, 'avoid': avoid}


def _fmt(minute):
    minute = int(minute or 0) % 1440
    return '%02d:%02d' % (minute // 60, minute % 60)


def slot_prompt(now=None, knowledge_text=''):
    seg = night_segment(now)
    facts = '；'.join(line.strip() for line in str(knowledge_text or '').splitlines() if line.strip())[:1200]
    return (
        '本贴目标时段：%s（%s–%s）。可选题材：%s。时段要求：%s。'
        '禁止假设评论区已经存在：不得写“看到大家的评论/谢谢大家的建议/统一回复大家/楼上说得对/评论区有人说”。'
        '不得编造未在本校资料库确认的宿舍或校园硬件：不要写宿舍内洗衣机、独立厨房、具体楼栋/澡堂/空调配置。'
        '只可使用以下本校资料库已确认事实（没有就写通用内容，不得补硬件细节）：%s'
    ) % (seg['label'], seg['start'], seg['end'], seg['topics'], seg['avoid'], facts or '无')


def night_metadata(now=None):
    seg = night_segment(now)
    return {'night_segment': seg['key'], 'night_label': seg['label'],
            'night_start': seg['start'], 'night_end': seg['end'],
            'night_topics': seg['topics'], 'night_avoid': seg['avoid']}