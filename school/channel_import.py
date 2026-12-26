"""Controlled local bridge: QQ channel feeds -> one Huyou circle's review pool.

The bridge is review-only. It never calls the Huyou or QQ platform write APIs,
never schedules a post, and never allocates a J number.  Up to nine post
images are copied into Huyou-managed local media before a row is added.
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import time
from difflib import SequenceMatcher
from pathlib import Path
from zoneinfo import ZoneInfo

import channel_images
import channel_time
import material_store
import material_priority
import registry
import subject_policy

TZ = ZoneInfo("Asia/Shanghai")
SOURCE_NAMESPACE = "qqchannel"

_UNSAFE = re.compile(
    r"寻物|失物|招领|捡到|拾到|丢了|遗失|求转让|转让|出闲置|收购|求购|二手|出售|"
    r"低价出|拼单|扫码|加我|私信我|微信|VX|V信|QQ号|手机号|电话|群号|"
    r"https?://|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)|"
    r"有偿|带价|收费|费用|价格|多少钱|一小时|/h|/小时|包过|代写|代做|代课|代考|"
    r"代跑|代取|代拿|代办|替身|带跑|跑腿|接单|接.{0,8}(?:跑|单|课|取|拿)|淬体跑|拿.{0,8}手机.{0,8}跑|无备用机|备用机|可帮|帮做|帮写|P图|PPT|家教|辅导|教员|"
    r"一对一|上门|招生|招聘|兼职|中介|机构|培训班|培训|"
    r"教(?:高[一二三]|初[一二三]|小学|初中|高中)|"
    r"出\s*[A-Za-z0-9]|出(?:闲置|二手|教材|书|资料|票|卡|手机|电脑|平板|自行车|电动车)|"
    r"收(?:闲置|二手|教材|书|资料|票|卡|手机|电脑|平板|自行车|电动车)|"
    r"地址\s*[:：]|酒店|公寓|小区|门牌|\d+\s*幢|\d+\s*栋|\d+\s*(?:元|块)|"
    r"联系方式|联系我|手机号|发照片|曝光|挂人|人肉|"
    r"互刷|代刷|刷课|刷网课|代看|当coser|接单|可约|约拍|"
    r"请你喝奶茶|红包|酬谢|吃瓜|瓜瓜|前男友|前女友|渣男|渣女|海王|绿茶|"
    r"兴趣交换|欢迎说说|欢迎分享|评论区聊聊|你怎么看|"
    r"真正的成熟|不是变得冷漠|稳住自己的节奏|往年考题|往年题|考试原题|"
    r"(?:学校|校园|教务|学工|系统|食堂|宿舍|后勤|网络).{0,12}(?:垃圾|烂|恶心|傻逼|崩了|无语|服了|离谱)|"
    r"(?:卤菜|美食|外卖|团购|接龙|下单|优惠|折扣).{0,8}群|群.{0,8}(?:下单|团购|优惠|折扣)|"
    r"代下|需要的联系|私信|加微|加V|\d+\s*折|[九五八七六]\s*折|"
    r"往年.{0,20}(?:真题|考题|复习资料|资料)|"
    r"\d+\s*号(?:男生|女生)?宿舍|宿舍.{0,10}[0-9一二三四五六七八九十]+号楼|宿舍.{0,10}[0-9一二三四五六七八九十]+栋|"
    r"cos(?:er)?\s*(?:闪动|使用者|接单|约|服务)|寻找.{0,6}cos|找.{0,6}cos|"
    r"厕所.{0,10}(?:水压|冲|晚餐)|水压|"
    r"看这两天的新闻|热搜|明星|娱乐圈|去世人数|赛车|"
    r"学校没给学生交|医保.{0,12}(?:没交|没给|为什么)|学校.{0,8}医保|习近平|新思想|"
    r"租房|出租(?!车)|房东|直租|合租|两室|一室|"
    r"帮我跑步|代跑步|替跑|"
    r"清灰|保养|维修|"
    r"偷了|小偷|活不起|恶臭|臭晕|💩|"
    r"演唱会|音乐节|livehouse|演出|TizzyT|"
    r"王者|三角洲|吃鸡|原神|英雄联盟|LOL|游戏队友|开黑|"
    r"转账|验证码|银行卡|陌生链接|"
    r"我与地坛|史铁生|落魄谷|寒风吹|仙尊|AI照这个速度|"
    r"出校园网|收.{0,10}(?:车牌|校园网|账号)|租.{0,10}(?:小时|天|月)|租赁|"
    r"麻将|川麻|打瓦|打牌|男生角色扮演|灵石|"
    r"倒打一耙|恋爱中谈了几个|一个人只要努力|洗衣机臭|"
    r"代抄|代画|出(?:一个|一份|几份|两|三)?\s*(?:真题|资料|会员|位置|校园网|金花|曲江|国安|计算器|拍立得|西装|电动车|自提)|"
    r"收(?:一个|一份|几份|两|三)?\s*(?:真题|题|资料|素描|校园网|车牌|账号|会员)|"
    r"转租|短租|租.{0,10}(?:周|计算器|拍立得|西装|房子|电动车|公寓|床位)|"
    r"卖(?:苹果|会员|资料|题|卡|号)|回收|高价回收|拼车|进群|拉群|群聊|群号|加QQ|"
    r"[一二三四五六七八九]折|\d+\s*一箱|\d+\s*一斤|赛事推荐|营销挑战赛|品牌总裁|"
    r"词：|曲：|青花瓷|周杰伦|方文山|\[投票\]|投票|滴滴.{0,6}代|快递.{0,6}代|"
    r"出.{0,12}(?:会员|资料|真题|题|号|卡|位置|校园网|金花|曲江|自提)|"
    r"收.{0,12}(?:题|资料|素描|校园网|车牌|账号|会员)|求往年|"
    r"租\s*\d*\s*(?:计算器|拍立得|西装|房子|电动车|公寓|床位)|"
    r"(?:进|拉).{0,4}群|课群|分享群|信息群|群呀|群啊|群吗|群\?|"
    r"加\s*我?\s*QQ|b站会员|会员啦|送会员|领会员|"
    r"避雷|骂人|脑子有问题|最看不起|\d+号楼\d+楼|男厕|打呼噜|"
    r"手机没电会找充电器|允许自己没电|欢迎大家来聊聊|你更想|"
    r"出.{0,30}(?:会员|账号|资料|真题|题|号|卡|位置|校园网|金花|曲江|自提)|"
    r"打折|地址|卖.{0,6}书|收废品|废品|寻人|加您|联系一下我|"
    r"求.{0,12}群|老师.{0,8}群|有没有群|"
    r"西七|充电桩|横摆|神人|占座|没礼貌|有贼|外卖贼|偷外卖|"
    r"最美好的时代|最糟糕的时代|但是太阳|夕阳也都是旭日|元歌|"
    r"换.{0,8}(?:卡|瑞幸|kpl)|kpl卡",
    re.I,
)
_CHANNEL_LINK = re.compile(r"https?://(?:pd\.qq\.com|qun\.qq\.com|qq\.com)/[^\s]*", re.I)
_LEADING_MENTION = re.compile(r"^(?:\s*@[^\s@]{1,40}\s*)+")
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_IMAGE_DEPENDENT = re.compile(r"图片来源|如图|见图|看图|图中|截图|附图|左图|右图|图片里")
_WEEKDAY = re.compile(
    r"(?:周|星期|礼拜)[一二三四五六日天]|Monday|Tuesday|Wednesday|Thursday|"
    r"Friday|Saturday|Sunday|Mon|Tue|Wed|Thu|Fri|Sat|Sun", re.I)
_TIME_RANGE = re.compile(
    r"\b\d{1,2}\s*[-~至到]\s*\d{1,2}\b|"
    r"\d{1,2}:\d{2}\s*[-~至到]\s*\d{1,2}:\d{2}|"
    r"上午|下午|中午|晚上|早上")
_MEET = re.compile(r"约|找|招|一起|来|集合|coser|cos|搭子|组队|拼|等|接", re.I)

# 三分类自动审核：直接拒绝的确定性边界。
_PERSON_LOOKUP = re.compile(
    r"捞人|捞一下|捞一个|捞一位|捞一名|捞一捞|捞捞|求捞|想捞|寻人|找人"
    r"|寻找.{0,12}(?:同学|女生|男生|学姐|学长|老师)"
    r"|有人认识|认识一下|认识.{0,10}(?:同学|女生|男生|学姐|学长|老师)")
_VIOLATION = re.compile(
    r"代课|代跑|替跑|替考|代考|刷课|刷网课|代刷|代写|代做|代考|替身|帮考|代做作业")
_GAMBLING = re.compile(
    r"麻将|川麻|打瓦|打牌|三缺一|血战|推倒胡|自摸|清一色|杠上花|夜战|牌局|约麻|斗地主")
_SELF_REF = re.compile(
    r"这个频道|本频道|频道本身|圈主|圈子里|这个圈子|AI总结|AI发帖|机器人发帖|管理员发帖|后台发帖")
_OFFICIAL_AUTHOR = re.compile(
    r"官方|通知|公告|机器人|智能助手|小助手|(?:校园圈|圈子|频道|AI|校园)助手|AI[ _-]*(?:总结|助理|机器人)|总结号|小编|运营|管理员|版主|墙君|表白墙", re.I)
_NAMED_PERSON = re.compile(
    r"([\u4e00-\u9fff]{2,4})(老师|同学|教授|辅导员|主任|院长|学长|学姐)")
_SURNAME_TEACHER = re.compile(r"([\u4e00-\u9fff])(老师|教授|辅导员|主任|院长|学长|学姐)")
_SURNAMES = set(
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于傅皮卞齐康伍余元卜顾孟平黄和穆萧尹姚邵汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍虞万支柯管卢莫房裘缪解应宗丁宣邓郁单杭洪包诸左石崔吉龚程邢裴陆荣翁荀羊惠甄曲家封芮储靳段富乌焦巴弓牧隗山谷车侯全班仰秋仲伊宫宁仇栾暴甘厉戎祖武符刘景詹束龙叶幸司韶黎薄印宿白怀蒲邰鄂索咸籍赖卓蔺屠蒙池乔阴胥苍双闻莘党翟谭贡劳姬申扶堵冉宰郦雍桑桂濮牛寿通边扈燕冀浦尚农温别庄晏柴瞿阎慕连茹习艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘匡国文寇广禄阙东欧沃利蔚越隆师巩聂晁融冷辛简饶曾沙养鞠丰巢关蒯相查后荆红游竺权盖益桓")
_GENERIC_PREFIXES = {
    "高中", "初中", "小学", "大学", "全班", "全体", "全校", "全院", "全国",
    "全年", "全家", "全球", "全面", "全新", "全程", "全职", "全额", "全科",
    "历史", "主任", "语文", "作文", "文明", "明白", "平安", "全文",
    "白天", "白菜", "白酒", "石头", "石板", "方向", "方法",
    "方面", "方案", "毛线", "毛巾", "毛病", "史前", "田里", "田间", "田径",
    "金属", "金融", "江苏", "江西", "江湖", "江山", "山水", "山区", "山东",
    "山西", "车站", "车上", "花园", "花草", "水果", "水泥", "叶子", "树林",
    "林间", "成绩", "成品", "安全", "安静", "和平", "明明", "强大", "强调"}
_SAFE_HELP = re.compile(
    r"(?:快递|包裹|外卖|取件|驿站).{0,12}(?:帮|代|取|拿|带|寄|领)|"
    r"(?:帮|代|取|拿|带|寄|领).{0,12}(?:快递|包裹|外卖|取件|驿站)")
_HELP_RISK = re.compile(r"有偿|收费|费用|价格|多少钱|转账|私信|加我|微信|联系方式|红包|酬谢|\d+\s*[Rr元块]")
_AUTO_TOPICS = re.compile(
    r"食堂|外卖|快递|包裹|宿舍|寝室|热水|空调|洗澡|洗衣|图书馆|自习|早八|上课|课表|选课|"
    r"考试|绩点|成绩|作业|复习|老师|校园网|网络|打印|超市|水果|天气|下雨|运动|跑步|篮球|"
    r"羽毛球|社团|活动|室友|舍友|取件|推荐|好吃|奶茶|咖啡|午饭|晚饭|早餐|晚餐|自习室|"
    r"教室|停车|充电|校园卡|门禁|开水|电梯|操场|快递站|校园|学校|医院|校医|报销|"
    r"教务处|手续|办理|材料|体测|体育|楼|在哪|哪里|怎么走|怎么去|能不能|可以吗|"
    r"学工|系统|修复|熄灯|吹头发|噪音|轻食|餐厅|美食|电影|端游")


def _named_person(text):
    text = re.sub(r"\s+", "", text)
    for match in _NAMED_PERSON.finditer(text):
        prefix = match.group(1)
        if prefix.endswith("的"):
            continue
        for size in (3, 2):
            if len(prefix) < size:
                continue
            name = prefix[-size:]
            if name in _GENERIC_PREFIXES:
                continue
            if name[0] in _SURNAMES:
                return True
    for match in _SURNAME_TEACHER.finditer(text):
        if match.group(1) not in _SURNAMES:
            continue
        phrase = text[max(0, match.start() - 2):match.start() + 1]
        if phrase in _GENERIC_PREFIXES:
            continue
        return True
    return False


_AI_TEMPLATE = re.compile(
    r"^\s*(?:[【\[]?(?:AI[\s·]*(?:总结|摘要|助手|日报)|频道(?:日报|周报|回顾))|"
    r"\d{1,2}月\d{1,2}日(?:的)?频道[「『【].{1,60}[」』】]发生了什么[？?]|"
    r".{0,40}我是.{0,40}(?:校园圈|圈子|频道)助手|"
    r"(?:【|\[)(?:官方通知|频道公告|频道管理通知)(?:】|\]))", re.I)
_ROLE_FLAGS = {
    'isowner','isguildowner','ischannelowner','isadmin','isguildadmin',
    'ischanneladmin','ismoderator','isbot','isrobot','isofficial',
}
_ROLE_NAMES = {
    'owner','guild_owner','channel_owner','guild_admin','channel_admin','admin',
    'administrator','moderator','mod','official','bot','robot','频道主','频道管理员',
    '管理员','版主','官方','官方账号','机器人',
}


def author_identity(item):
    marks = set()
    nodes = [item]
    for key in ('author','author_info','authorInfo','author_meta','authorMeta'):
        if isinstance(item.get(key), dict):
            nodes.append(item[key])
    for node in nodes:
        for key,value in node.items():
            field = key.replace('_','').lower()
            if field in _ROLE_FLAGS and (value is True or value == 1 or str(value).lower() == 'true'):
                marks.add(field)
            if field in ('role','roles','rolename','rolenames','authorrole','authorroles',
                         'authoridentity','badges','authorbadges','authorbadgelist','authorroletype'):
                for entry in value if isinstance(value,list) else [value]:
                    role = (entry.get('name') or entry.get('role_name') or entry.get('type')
                            if isinstance(entry,dict) else entry)
                    role = str(role or '').strip().lower()
                    if role in _ROLE_NAMES or (field=='authorroles' and role in _ROLE_FLAGS):
                        marks.add(role)
    return sorted(marks)


def _author_reject(con, circle, author, author_id, marks=(), guild_id=''):
    if marks:
        return "身份剔除：频道主任意管理角色/官方或机器人标识（%s）" % '、'.join(marks)
    if author_id:
        try:
            if guild_id and con.execute("SELECT 1 FROM guild_admins WHERE guild_id=? AND user_id=?", (str(guild_id),str(author_id))).fetchone():
                return "身份剔除：频道主/管理员/官方账号"
        except sqlite3.OperationalError:
            pass
    if author and _OFFICIAL_AUTHOR.search(str(author)):
        return "身份剔除：官方/机器人/AI 总结账号"
    return ""


def review_decision(con, circle, text, images=None, author="", author_id="", marks=(), guild_id="", title=""):
    """Return blocked / needs_review / candidate for one channel item."""
    text = str(text or "")
    images = images or []
    reject = _author_reject(con, circle, author, author_id, marks, guild_id)
    if not reject and (_AI_TEMPLATE.search(text) or _AI_TEMPLATE.search(str(title or ''))):
        reject = "身份剔除：AI 总结/助手或官方通知模板"
    safe_help = bool(_SAFE_HELP.search(text) and not _HELP_RISK.search(text))
    if not reject and _PERSON_LOOKUP.search(text) and not safe_help:
        reject = "质疑/捞人：含具体寻人或点名语境"
    if not reject and _named_person(text):
        reject = "真实人名：含具体姓名点名"
    if not reject and _VIOLATION.search(text):
        reject = "违规代办：代课/代跑/替考/刷课"
    if not reject and _GAMBLING.search(text):
        reject = "赌博/麻将黑话"
    if not reject and _SELF_REF.search(text):
        reject = "提及频道/圈子/AI/管理员自身"
    if not reject and _UNSAFE.search(text) and not safe_help:
        reject = "明显广告、引流、交易或违规内容"
    if reject:
        return {"status": "blocked", "reason": reject}
    if images:
        return {"status": "needs_review", "reason": "带图帖默认留待审核（含实拍图/截图）"}
    if effective_length(text) < 6:
        return {"status": "needs_review", "reason": "纯文字过短或缺少上下文"}
    if not _AUTO_TOPICS.search(text):
        return {"status": "needs_review", "reason": "纯文字分类不明确，需人工复核"}
    return {"status": "candidate", "reason": ""}


def effective_length(text):
    text = re.sub(r"https?://\S+", " ", str(text or ""))
    text = re.sub(r"@[^\s@]+", " ", text)
    return len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff]", text))


def load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def clean_text(text):
    text = _ZERO_WIDTH.sub("", str(text or ""))
    text = _CHANNEL_LINK.sub(" ", text)
    text = _LEADING_MENTION.sub("", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def source_key(guild_id, feed_id):
    return "%s:%s:%s" % (SOURCE_NAMESPACE, guild_id, feed_id)


def tenant_db(mapping):
    with registry.connect() as con:
        row = con.execute("SELECT legacy FROM tenants WHERE circle=?",
                          (str(mapping["target_circle_id"]),)).fetchone()
    if not row:
        raise ValueError("目标圈子未登记")
    if row[0]:
        return (_data_home() + '/school/personas.sqlite3')
    return (_data_home() + '/school/tenants/%s/personas.sqlite3') % mapping["target_school_id"]


def validate_mapping(mapping, export):
    required = ("id", "source_guild_id", "target_school_id", "target_circle_id",
                "target_school_name", "material_prefix", "allowed_boards")
    missing = [key for key in required if not mapping.get(key)]
    if missing:
        raise ValueError("映射缺少字段：" + "、".join(missing))
    if mapping.get("authorized") is not True:
        raise ValueError("来源频道未授权")
    if str(mapping["source_guild_id"]) != str(export["source"]["guild_id"]):
        raise ValueError("来源频道 ID 与导出文件不一致")
    with registry.connect() as con:
        row = con.execute(
            "SELECT s.id,s.name,t.circle,COALESCE(t.legacy,0) "
            "FROM schools s JOIN tenants t ON t.school=s.id "
            "WHERE s.id=? AND t.circle=?",
            (str(mapping["target_school_id"]), str(mapping["target_circle_id"])),
        ).fetchone()
        if not row:
            raise ValueError("目标学校与圈子不属于同一登记项")
        code = con.execute("SELECT code FROM school_material_codes WHERE circle=?",
                           (str(mapping["target_circle_id"]),)).fetchone()
    if not code or str(code[0]) != str(mapping["material_prefix"]):
        raise ValueError("目标圈子素材前缀与登记不一致")
    allowed = {str(item["id"]) for item in mapping["allowed_boards"]}
    exported = {str(item.get("board_id")) for item in export.get("items", [])}
    if not allowed:
        raise ValueError("板块白名单为空")
    if exported - allowed:
        raise ValueError("导出文件含白名单外板块")


def _readonly(path):
    return sqlite3.connect("file:%s?mode=ro" % Path(path).resolve().as_posix(), uri=True, timeout=15)


class DuplicateIndex:
    """One-pass, read-only index of the circle's recent sources and text.

    Calling material_store.duplicate() and recent_topic_reason() per candidate
    rescans thousands of rows every time; with 1,400 channel posts that is too
    slow. These checks use the same normalisation and topic helpers but read
    the recent rows once.
    """

    def __init__(self, con, circle, now):
        self.now = int(now)
        self.circle = str(circle)
        self.sources = set()
        self.digests = set()
        self.normalized = set()
        self.cores = set()
        self.blocked_sources = set()
        self.blocked_digests = set()
        self.recent = []
        self.topic_cap = 20
        try:
            self.topic_cap = int(subject_policy._topic_cap(con, self.circle))
        except Exception:
            self.topic_cap = 20
        try:
            rows = con.execute(
                "SELECT m.source,m.digest,s.value FROM material_catalog m "
                "JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
                "WHERE m.circle=? AND COALESCE(NULLIF(m.published,0),m.created)>=?",
                (self.circle, self.now - 30 * 86400),
            ).fetchall()
            for source, digest, raw in rows:
                self.sources.add(str(source))
                if digest:
                    self.digests.add(str(digest))
                try:
                    value = json.loads(raw)
                    self._remember_text(value.get("content", ""))
                except (TypeError, ValueError):
                    pass
        except sqlite3.OperationalError:
            pass
        try:
            rows = con.execute(
                "SELECT source,digest FROM material_blocked WHERE circle=?", (self.circle,)
            ).fetchall()
            for source, digest in rows:
                self.blocked_sources.add(str(source))
                if digest:
                    self.blocked_digests.add(str(digest))
        except sqlite3.OperationalError:
            pass
        try:
            rows = con.execute(
                "SELECT json_extract(value,'$.content'),json_extract(value,'$.published_at') "
                "FROM posting_queue WHERE circle=? AND json_valid(value) "
                "AND json_extract(value,'$.published_at')>? "
                "AND json_extract(value,'$.published_at')<=?",
                (self.circle, self.now - 30 * 86400, self.now),
            ).fetchall()
            for content, published in rows:
                self._remember_recent(content or "", int(published or 0))
        except sqlite3.OperationalError:
            pass

    def _remember_text(self, text):
        text = str(text or "")
        normalized = material_store.normalize(text)
        if not normalized:
            return
        self.normalized.add(normalized)
        core = material_store.core(text)
        if len(core) >= 6:
            self.cores.add(core)

    def _remember_recent(self, text, published):
        text = str(text or "")
        normalized = material_store.normalize(text)
        if not normalized:
            return
        self._remember_text(text)
        self.recent.append({
            "normalized": normalized,
            "core": material_store.core(text),
            "topic": subject_policy.recommendation_topic(text),
            "short": subject_policy._short_repeat_topic(text),
            "published": int(published or 0),
        })

    def remember_import(self, text, source, digest):
        self.sources.add(str(source))
        if digest:
            self.digests.add(str(digest))
        self._remember_text(text)

    def check(self, text, source, digest, now):
        if str(source) in self.blocked_sources or (digest and digest in self.blocked_digests):
            return "已被圈主删除或手动屏蔽"
        if str(source) in self.sources:
            return "同一来源原帖已导入"
        if digest and digest in self.digests:
            return "正文指纹重复"
        normalized = material_store.normalize(text)
        core = material_store.core(text)
        if normalized and normalized in self.normalized:
            return "正文与近期素材重复"
        if len(core) >= 6 and core in self.cores:
            return "正文与近期素材高度相近"
        topic = subject_policy.recommendation_topic(text)
        short = subject_policy._short_repeat_topic(text)
        today = int(time.mktime((time.localtime(now).tm_year, time.localtime(now).tm_mon,
                                 time.localtime(now).tm_mday, 0, 0, 0, 0, 0, -1)))
        topic_count = 0
        for row in self.recent:
            if short and row["published"] >= now - 15 * 86400 and row["short"] == short:
                return "同一圈子15天内已发过同类话题：" + short
            if topic and row["topic"] == topic and row["published"] >= today:
                topic_count += 1
                if topic_count >= self.topic_cap:
                    return "当天同题材已发满 %s 条「%s」" % (self.topic_cap, topic)
            if min(len(normalized), len(row["normalized"])) < 8:
                continue
            if abs(len(normalized) - len(row["normalized"])) > max(len(normalized), len(row["normalized"])) * 0.5:
                continue
            ratio = SequenceMatcher(None, normalized, row["normalized"], autojunk=False).ratio()
            if ratio >= 0.90:
                return "同一圈子30天内已经发布过相同或相近的话题"
            if row["published"] >= now - 15 * 86400 and ratio >= 0.55:
                return "同一圈子15天内已经发布过相近的话题"
        return ""


def _assess(con, circle, text, now):
    try:
        result = subject_policy.assess(con, circle, {"content": text}, now=now,
                                       include_time=False, stage="intake",
                                       trusted_local=True)
    except TypeError:
        result = subject_policy.assess(con, circle, {"content": text}, now=now,
                                       include_time=False, stage="intake")
    if result.get("blocked"):
        return result.get("reason") or "内容规则拦截"
    return ""


def evaluate(item, mapping, con, index, now):
    feed_id = str(item.get("feed_id") or "")
    guild_id = str(item.get("guild_id") or mapping["source_guild_id"])
    source = source_key(guild_id, feed_id)
    text = clean_text(item.get("content"))
    images = channel_images.extract_images(item)
    base = {
        "feed_id": feed_id,
        "source": source,
        "board_id": str(item.get("board_id") or ""),
        "board_name": str(item.get("board_name") or ""),
        "publish_at": str(item.get("publish_time") or ""),
        "content": text,
        "images": images,
        "author": str(item.get("author") or ""),
        "author_id": str(item.get("author_id") or ""),
        "author_marks": author_identity(item),
    }
    if not text:
        return {**base, "status": "skipped", "reason": "清洗后没有正文"}
    review = review_decision(con, mapping["target_circle_id"], text, images,
                             base["author"], base["author_id"], base["author_marks"],
                             guild_id, item.get("title") or "")
    if review["status"] == "blocked":
        return {**base, "status": "blocked", "reason": review["reason"]}
    min_chars = 3 if images else 6
    if effective_length(text) < min_chars:
        return {**base, "status": "needs_review",
                "reason": "带图或有效文字不足%d字，需人工复核" % min_chars}
    if _WEEKDAY.search(text) and _TIME_RANGE.search(text) and _MEET.search(text):
        return {**base, "status": "blocked", "reason": "带具体星期/时间段的约人或招人帖"}
    try:
        violations = subject_policy.school_alias_violations(text, mapping["target_school_name"])
    except Exception:
        violations = []
    if violations:
        return {**base, "status": "blocked",
                "reason": "外校名称：" + "、".join(violations)}
    blocked = _assess(con, mapping["target_circle_id"], text, now)
    if blocked:
        return {**base, "status": "blocked", "reason": blocked}
    timing = channel_time.resolve(text, item.get("publish_ts") or 0,
                                  item.get("publish_time") or "", now=now)
    base.update({
        "valid_until": timing["valid_until"],
        "valid_until_text": timing["valid_until_text"],
        "validity_basis": timing["basis"],
        "validity_confidence": timing["confidence"],
    })
    if timing["expired"]:
        return {**base, "status": "expired", "reason": "按原帖时间已超过有效期"}
    if _IMAGE_DEPENDENT.search(text) and not images:
        return {**base, "status": "needs_review",
                "reason": "正文依赖图片，但原帖没有可下载的图片，需人工复核"}
    digest = material_store.fingerprint({"content": text, "images": images})
    duplicate = index.check(text, source, digest, now)
    if duplicate:
        return {**base, "status": "duplicate", "reason": duplicate}
    if timing["needs_review"]:
        return {**base, "status": "needs_review",
                "reason": "有时效语境，但截止时间需人工核实"}
    if images:
        return {**base, "status": "needs_review", "reason": review["reason"]}
    if review["status"] == "needs_review":
        return {**base, "status": "needs_review", "reason": review["reason"]}
    return {**base, "status": "candidate", "reason": ""}


def build_report(mapping, export, tenant_db_path, now=None, limit=None):
    now = int(now or time.time())
    validate_mapping(mapping, export)
    con = _readonly(tenant_db_path)
    try:
        index = DuplicateIndex(con, mapping["target_circle_id"], now)
        items = [evaluate(item, mapping, con, index, now) for item in export.get("items", [])]
    finally:
        con.close()
    if limit:
        items = items[:int(limit)]
    summary = {}
    for item in items:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    boards = {}
    for item in items:
        key = item["board_name"] or item["board_id"]
        boards[key] = boards.get(key, 0) + 1
    return {
        "schema": "huyou-channel-preview/v1",
        "generated_at": dt.datetime.now(TZ).isoformat(timespec="seconds"),
        "mapping": mapping,
        "source": export.get("source", {}),
        "export_generated_at": export.get("generated_at", ""),
        "count": len(items),
        "summary": summary,
        "boards": boards,
        "items": items,
    }


def write_report(report, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "local.json"
    md_path = out / "local.md"
    fd = os.open(str(json_path) + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(str(json_path) + ".tmp", json_path)
    status_names = {"candidate": "可入库", "needs_review": "待人工复核",
                    "duplicate": "重复", "expired": "已过期",
                    "blocked": "规则拦截", "skipped": "空正文"}
    lines = [
        "# 本地 主频道搬运候选预览",
        "",
        "生成时间：%s" % report["generated_at"],
        "",
        "来源：%s（%s）→ %s / %s" % (
            report["source"].get("alias"), report["source"].get("guild_id"),
            report["mapping"].get("target_school_name"),
            report["mapping"].get("target_circle_id")),
        "",
        "## 汇总",
        "",
        "| 状态 | 数量 |",
        "|---|---:|",
    ]
    for key, value in sorted(report["summary"].items()):
        lines.append("| %s | %s |" % (status_names.get(key, key), value))
    lines.extend(["", "| 板块 | 数量 |", "|---|---:|"])
    for key, value in sorted(report["boards"].items()):
        lines.append("| %s | %s |" % (key, value))
    lines.extend(["", "## 候选样例", ""])
    shown = 0
    for item in report["items"]:
        if item["status"] not in ("candidate", "needs_review"):
            continue
        lines.append("- `%s` %s：%s" % (item["feed_id"], item["board_name"],
                                        item["content"][:180].replace("\n", " ")))
        if item.get("valid_until_text"):
            lines.append("  - 有效期：%s（%s）" % (item["valid_until_text"], item["validity_basis"]))
        if item["status"] == "needs_review":
            lines.append("  - 复核原因：%s" % item["reason"])
        shown += 1
        if shown >= 60:
            break
    lines.extend(["", "完整明细见同目录 JSON，或总后台「频道搬运预览」页。", ""])
    md_path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(md_path, 0o640)
    return str(json_path), str(md_path)


def commit(mapping, export, tenant_db_path, now=None):
    """Write only disputed review rows. Never approves or schedules.

    Images are downloaded before the write transaction, so a slow image host
    never holds the target school's SQLite write lock.  A failed image is
    skipped; it never stops the text row from entering review.
    """
    now = int(now or time.time())
    validate_mapping(mapping, export)
    con = sqlite3.connect(tenant_db_path, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    added = existing = blocked = auto_approved = 0
    prepared = []
    backfills = []
    backfilled_images = 0
    backfill_dropped = 0
    try:
        material_store.schema(con, mapping["target_circle_id"])
        con.commit()
        index = DuplicateIndex(con, mapping["target_circle_id"], now)
        for item in export.get("items", []):
            row = evaluate(item, mapping, con, index, now)
            if row["status"] not in ("candidate", "needs_review"):
                if row["status"] == "duplicate":
                    old = con.execute(
                        "SELECT m.id,m.state,s.value FROM material_catalog m "
                        "JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source "
                        "WHERE m.circle=? AND m.source=?",
                        (mapping["target_circle_id"], row["source"])).fetchone()
                    if not old:
                        blocked += 1
                        continue
                    existing += 1
                    # Step 1 imported text-only channel rows. When the same
                    # source is seen again, add local images to disputed rows
                    # so old pending-review cards also get picture previews.
                    if old[1] == "disputed" and row.get("images"):
                        try:
                            old_value = json.loads(old[2])
                        except (TypeError, ValueError):
                            old_value = {}
                        old_images = old_value.get("images") or []
                        if not old_images or not all(
                                isinstance(pic, dict) and pic.get("local")
                                for pic in old_images):
                            try:
                                stored, dropped = channel_images.store_images(
                                    mapping["target_school_id"], row["feed_id"],
                                    row.get("images") or [])
                            except Exception:
                                stored, dropped = [], len(row.get("images") or [])
                            if stored:
                                backfills.append((old[0], row["source"], stored,
                                                  int(dropped or 0)))
                                backfilled_images += len(stored)
                            else:
                                backfill_dropped += int(dropped or 0)
                else:
                    blocked += 1
                continue
            try:
                stored, dropped = channel_images.store_images(
                    mapping["target_school_id"], row["feed_id"], row.get("images") or [])
            except Exception:
                stored, dropped = [], len(row.get("images") or [])
            row["stored_images"] = stored
            row["images_dropped"] = int(dropped or 0)
            index.remember_import(
                row["content"], row["source"],
                material_store.fingerprint({"content": row["content"],
                                            "images": stored}))
            prepared.append(row)
        with con:
            for old_id, old_source, stored, dropped in backfills:
                old = con.execute(
                    "SELECT value FROM hot_sources WHERE circle=? AND id=?",
                    (mapping["target_circle_id"], old_source)).fetchone()
                if not old:
                    continue
                try:
                    old_value = json.loads(old[0])
                except (TypeError, ValueError):
                    continue
                old_images = old_value.get("images") or []
                if old_images and all(isinstance(pic, dict) and pic.get("local")
                                      for pic in old_images):
                    continue
                old_value["images"] = stored
                old_value["images_dropped"] = dropped
                old_value["classification_reason"] = (
                    str(old_value.get("classification_reason") or "频道采集待审核")
                    + "；补入 %d 张本地图" % len(stored))
                con.execute(
                    "UPDATE hot_sources SET value=? WHERE circle=? AND id=?",
                    (json.dumps(old_value, ensure_ascii=False),
                     mapping["target_circle_id"], old_source))
                con.execute(
                    "UPDATE material_catalog SET digest=? WHERE circle=? AND id=?",
                    (material_store.fingerprint(old_value),
                     mapping["target_circle_id"], old_id))
            for row in prepared:
                source = row["source"]
                stored = row.get("stored_images") or []
                value = {
                    "content": row["content"],
                    "suggested_kind": "normal",
                    "source_anonymous": False,
                    "source_type": "local_channel",
                    "source_circle_id": str(mapping["target_circle_id"]),
                    "source_guild_id": str(mapping["source_guild_id"]),
                    "source_cli_guild_id": str(mapping.get("cli_guild_id") or ""),
                    "source_board_id": row["board_id"],
                    "source_feed_id": row["feed_id"],
                    "source_author": row["author"],
                    "source_author_id": row["author_id"],
                    "source_author_marks": row["author_marks"],
                    "source_publish_at": row["publish_at"],
                    "source_valid_until": int(row.get("valid_until") or 0),
                    "source_validity_basis": row.get("validity_basis", ""),
                    "source_time_confidence": row.get("validity_confidence", ""),
                    "images": stored,
                    "images_dropped": int(row.get("images_dropped") or 0),
                    "channel_review_required": True,
                    "auto_review": row["status"] == "candidate",
                    "classification_reason": (
                        "自动审核通过；" if row["status"] == "candidate" else "频道采集待审核；"
                    ) + "原帖含 %d 张本地图；" % len(stored) + (
                        "需复核时效" if row["status"] == "needs_review" else "原帖时间已核"),
                    "collected": now,
                }
                result = material_store.add(con, mapping["target_circle_id"], source, value,
                                            now=now, check_dup=False)
                if result == "added":
                    added += 1
                    if row["status"] == "candidate" and not stored:
                        try:
                            material_id = con.execute(
                                "SELECT id FROM material_catalog WHERE circle=? AND source=?",
                                (mapping["target_circle_id"], source)).fetchone()
                            if material_id:
                                material_store.approve(con, mapping["target_circle_id"],
                                                       material_id[0], "normal")
                                stored_state = con.execute(
                                    "SELECT state FROM material_catalog WHERE circle=? AND id=?",
                                    (mapping["target_circle_id"], material_id[0])).fetchone()
                                if stored_state and stored_state[0] == "pending":
                                    auto_approved += 1
                        except Exception:
                            pass
                elif result in ("existing", "duplicate"):
                    existing += 1
                else:
                    blocked += 1
            con.execute(
                "CREATE TABLE IF NOT EXISTS channel_import_cursor("
                "mapping_id TEXT PRIMARY KEY,last_seen_at TEXT,feed_id TEXT,updated INTEGER)")
            cursor = export.get("cursor") or {}
            con.execute(
                "INSERT INTO channel_import_cursor(mapping_id,last_seen_at,feed_id,updated) "
                "VALUES(?,?,?,?) ON CONFLICT(mapping_id) DO UPDATE SET "
                "last_seen_at=excluded.last_seen_at,feed_id=excluded.feed_id,updated=excluded.updated",
                (mapping["id"], cursor.get("last_seen_at", ""), cursor.get("feed_id", ""), now))
            con.execute(
                "INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
                (mapping["target_circle_id"], "posting", now, json.dumps({
                    "action": "频道搬运入库", "mapping": mapping["id"],
                    "added": added, "auto_approved": auto_approved,
                    "existing": existing, "skipped": blocked,
                    "images": backfilled_images + sum(
                        len(row.get("stored_images") or []) for row in prepared),
                    "images_dropped": backfill_dropped
                    + sum(dropped for _, _, _, dropped in backfills)
                    + sum(int(row.get("images_dropped") or 0) for row in prepared),
                    "review_only": True}, ensure_ascii=False)))
    finally:
        con.close()
    return {"added": added, "auto_approved": auto_approved, "existing": existing, "skipped": blocked,
            "images": backfilled_images + sum(
                len(row.get("stored_images") or []) for row in prepared),
            "images_dropped": backfill_dropped
            + sum(dropped for _, _, _, dropped in backfills)
            + sum(int(row.get("images_dropped") or 0) for row in prepared),
            "review_only": True, "tenant_db": tenant_db_path}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mapping",
                        default=(_data_home() + '/channel-import/mappings/local.json'))
    parser.add_argument("--export",
                        default=(_data_home() + '/channel-import/raw/local.json'))
    parser.add_argument("--tenant-db", default="", help="留空时按登记库自动定位")
    parser.add_argument("--preview-dir", default=(_data_home() + '/channel-import/preview'))
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    mapping = load_json(args.mapping)
    export = load_json(args.export)
    db = args.tenant_db or tenant_db(mapping)
    now = int(time.time())
    if args.commit:
        print(json.dumps(commit(mapping, export, db, now=now), ensure_ascii=False))
        return
    report = build_report(mapping, export, db, now=now, limit=args.limit or None)
    json_path, md_path = write_report(report, args.preview_dir)
    print(json.dumps({"json": json_path, "md": md_path, "count": report["count"],
                      "summary": report["summary"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()