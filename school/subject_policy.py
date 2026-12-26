"""Deterministic school-subject checks shared by intake, storage and dispatch."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json,re,time,os,sqlite3
from difflib import SequenceMatcher
import school_profile,school_level
import campus_registry
# Match discipline-specific study/roles/exams, not generic public-interest words.
PATTERNS={
 '法学':r'法考|司法考试|法律职业资格|法硕|法学(?:专业|考研|硕士|生)|法律硕士|(?:刑法|民法|行政法|诉讼法|法制史|法综).{0,12}(?:背|考|复习|题|教材|二轮|一轮|课)|非法本',
 '医学':r'医学生|医学(?:专业|考研|硕士)|临床医学|口腔医学|护理(?:专业|考研|实习)|护考|护士资格|执业医师|医师资格|执业药师|药学(?:专业|考研)|解剖(?:课|学|考试)',
 '师范教育':r'师范生|师范专业|教育学(?:专业|考研)|学科教学(?:专业|考研)|教育实习|小学教育专业|学前教育专业',
 '工学':r'工科生|工学(?:专业|考研)|计算机(?:专业|考研)|软件工程(?:专业|考研)|土木(?:专业|工程)|机械(?:专业|考研|设计)|电气(?:专业|工程)|自动化专业|通信工程|材料(?:专业|科学与工程)|化工专业|建筑学(?:专业|考研)',
 '理学':r'数学(?:专业|考研|系)|物理(?:专业|考研|系)|化学(?:专业|考研|系)|统计学(?:专业|考研)|生物(?:专业|考研|科学)|地理科学专业',
 '经济管理':r'会计(?:专业|考研|学)|注册会计师|注会|经济学(?:专业|考研)|金融(?:专业|考研|学)|工商管理(?:专业|考研)|审计(?:专业|考研)|财务管理专业',
 '文学外语':r'汉语言文学|汉语言专业|外语专业|英语(?:专业|专四|专八)|日语专业|翻译硕士|新闻学(?:专业|考研)|传播学(?:专业|考研)|文学(?:专业|考研)',
 '历史哲学':r'历史学(?:专业|考研)|历史系|哲学(?:专业|考研|系)|考古(?:专业|考研|学)|文博(?:专业|考研)',
 '农学':r'农学(?:专业|考研)|农学生|兽医(?:专业|考研|资格)|执业兽医|动物医学|园艺(?:专业|考研)|林学(?:专业|考研)|植物保护专业',
 '艺术':r'美术生|艺术生|艺考|美术(?:专业|考研|学)|音乐(?:专业|考研|学)|舞蹈(?:专业|考研|学)|表演专业|播音(?:专业|考研)|编导(?:专业|考研)|艺术设计专业',
 '体育':r'体育生|体育(?:专业|考研|教育)|运动训练专业|体教专业|体考',
 '军事公安':r'警校生|公安(?:专业|考研)|警务硕士|军校生|军事(?:专业|考研)|公安联考'
}
RULES={k:re.compile(v) for k,v in PATTERNS.items()}

# 学校自有的作息安排：早读/早自习/晨读不是每所学校都有，填充号发出来就是假的。

RITUAL=re.compile(r'早读|早自习|晨读|跑操|早操|支教|三下乡')

# 具体专业：学校没开设就不许发。大类设置（工学/理学）不作为放行依据，
# 必须有专业白名单（school_profile.majors）才算“本校有这个专业”。
SPECIFIC=re.compile(
    r'数学系|数学专业|数学与应用数学|微电子|集成电路|电子科学与技术|通信工程|通信专业|电子信息|光电信息|'
    r'计算机科学|软件工程|土木工程|建筑学|临床医学|口腔医学|护理学|药学|'
    r'法学|会计学|金融学|汉语言文学|新闻学|机械设计|电气工程|自动化专业')


_MAJOR_PHRASE = re.compile(r'([一-龥]{2,10})(专业|学院|系)')
_GENERIC_MAJOR_SKIP = re.compile(
    r'(?:^|[的是在和与对把被给从向往到想问换转跨选报分本同各每全好差新老大小主副双多])'
    r'(?:转|跨|换|选|报|分|本|同|各|每|全|好|差|新|老|大|小|主|副|双|多|冷门|热门|天坑|王牌|特色|优势|重点|普通|一般|'
    r'什么|哪个|哪些|别的|其他|其它|不同|相关|对口|对应|自己|我们|你们|他们|这个|那个|这些|那些|所学|所读|在读|就读|'
    r'本科|专科|高职|大专|二级|独立|职业|技术|职业技术|高等专科|应用技术|继续教育|国际教育|研究生|马克思主义|创新创业|'
    r'关系|联系|体系|佛|直|嫡|派|学|院|星|水|菜|色|日|韩|美|德|欧|森|甜|盐|治愈|养成|理工|文科|理科|工科|商科|艺体|涉外|师范)$'
)
_GENERIC_MAJOR_CONTAINS = ('什么', '哪个', '哪些', '怎么', '如何', '还是', '不是', '就是', '都是', '也是', '我是', '本人', '自己', '我们', '你们', '他们', '同学', '学长', '学姐', '老师', '不要', '不想', '可以', '能不能', '有没有', '不知道', '职业技术', '高等专科', '水电', '水利水电')


def _major_matches(term, majors):
    clean = re.sub(r'(?:专业|学院|系)$', '', term).strip()
    if len(clean) < 2:
        return True
    for mj in majors:
        if clean == mj or clean in mj or mj in clean:
            return True
    return False


def specific_reason(profile, text):
    s = text or ''
    majors = [str(x).strip() for x in (profile.get('majors') or []) if str(x).strip()]
    m = SPECIFIC.search(s)
    if m:
        hit = m.group(0)
        if hit in {'数学系', '数学专业', '数学与应用数学'}:
            if any(_major_matches(x, majors) for x in ('数学', '数学与应用数学')):
                pass
            else:
                return '本校数学专业或院系未核实'
        elif not _major_matches(hit, majors):
            return '与本校专业不符：%s（本校未开设该专业）' % hit

    # 通用「XX专业 / XX学院 / XX系」校验：仅当本校已建有专业清单时启用，防误杀泛指表达
    if majors:
        for mm in _MAJOR_PHRASE.finditer(s):
            prefix, suffix = mm.group(1), mm.group(2)
            full = mm.group(0)
            # 截取紧贴 suffix 的尾部 2~6 字作为候选专业名（避免把前半句动词/主语吃进去）
            cand = prefix
            for sep in ('是', '的', '在', '读', '学', '报', '转', '换', '选', '去', '到', '上', '考', '进', '这', '那', '我', '你', '他', '有', '无', '没', '想', '要', '做', '当', '看', '问', '找', '说', '聊'):
                if sep in cand:
                    cand = cand.rsplit(sep, 1)[-1]
            if len(cand) < 2 or len(cand) > 8:
                continue
            if _GENERIC_MAJOR_SKIP.search(cand):
                continue
            if any(w in cand for w in _GENERIC_MAJOR_CONTAINS):
                continue
            # 「XX系」排除「关系/联系/体系/佛系/色系」等非院系常见词
            if suffix == '系' and cand.endswith(('关', '联', '体', '派', '院', '学', '星', '水', '菜', '色', '日', '韩', '美', '德', '欧', '森', '甜', '盐', '治愈', '养成', '佛', '直', '嫡')):
                continue
            # 「XX系」仅在长度>=2且不是常见非院系词时检查；「XX学院」排除带校名/城市名的整校名
            if suffix == '学院' and any(k in cand for k in ('大学', '理工', '师范', '工业', '工程', '农业', '财经', '传媒', '科技', '民族', '文理', '商贸', '建桥', '太湖', '南宁', '宝鸡', '淮阴', '烟台', '周口', '荆州', '商洛', '上饶', '克拉玛依', '浙江', '安徽', '江西', '广西', '广东', '湖北', '河南', '河北', '四川', '陕西', '重庆', '天津', '长春', '无锡', '郑州', '武汉', '苏州', '潍坊', '日照', '怀化', '山东', '江苏')):
                continue
            if not _major_matches(cand, majors):
                return '与本校专业不符：%s%s（本校未开设该专业）' % (cand, suffix)
    return ''


# 具体课程与考试范围：各校开课、教材、题型都不一样，填充号不该发。
COURSE=re.compile(
    r'(?:国经|国际经济与贸易|国际贸易|西方概况|西方经济学|政治经济学|毛概|马原|思修|近代史|'
    r'专业课|高数|线代|概率论|微观经济|宏观经济|财务会计|管理学|统计学)'
    r'.{0,12}(?:重点|复习|考试|题型|押题|压题|题库|范围|简答|论述|选择|名词解释|计算题)'
    r'|押题|压题|押一个|课程重点|考试重点|题型：|题库|名词解释')


EXTRA_COURSE=re.compile(
    r'(?:体育|地貌|地理|地质|物理|化学|生化|英语|数学|计算机|电路|力学|制图|实验)'
    r'.{0,8}(?:论文|作业|实验报告|课程设计|实习报告|重点|考试|题型|成绩|给分|补考|重修)')

LAW_COURSE=re.compile(r'知产|知识产权|民诉|民事诉讼法|刑诉|刑事诉讼法|刑分|刑法分论|国际法|国际公法|国际私法|国际经济法|法理学|宪法学|行政法|商法|经济法')

def course_reason(text):
    if LAW_COURSE.search(text or ''):
        return '课程/科目内容：法学课程名，各校开课不同，填充号一律不发'
    if EXTRA_COURSE.search(text or ''):
        return '课程/科目内容：具体科目名+作业/论文/考试，各校开课不同，填充号一律不发'
    m = COURSE.search(text or '')
    if not m:
        return ''
    return '课程/科目内容：各校开课与考试范围不同，填充号一律不发'


# 个人成果/经验分享：填充号没有真实经历，说「我都考过了，无偿分享」就是造假，
# 而且这类内容本质是在拉人私聊。采集和发布都拦。
EXPERIENCE=re.compile(
    r'(?:分享|送|领).{0,8}(?:考研|法考|考公|考编|考证|雅思|托福|四六级|教资).{0,6}(?:经验|资料|笔记|真题|网课|攻略)'
    r'|(?:考研|法考|考公|考编|考证|雅思|托福|四六级|教资).{0,8}(?:经验|资料|笔记|真题|网课|攻略).{0,6}(?:分享|免费|无偿|送)'
    r'|(?:考试|法考|考研|考公|考编|四六级|教资|雅思|托福|资格证).{0,8}(?:均?已通过|通过了)'
    r'|(?:均?已通过|通过了).{0,6}(?:考试|法考|考研|考公|考编|四六级|教资|雅思|托福|资格证)'
    r'|(?:一次上岸|已经上岸|上岸了|考过了|一次性通过)')


def experience_reason(text):
    m = EXPERIENCE.search(text or '')
    if not m:
        return ''
    return '个人成果/经验分享类：填充号没有真实经历，一律不发'


def ritual_reason(text):
    m = RITUAL.search(text or '')
    if not m:
        return ''
    return '早读/跑操/支教内容：各校安排不同，填充号一律不发'


# 不等到发帖那天再判断——素材在库里躺多久没人知道。
SEASONAL=re.compile(
    r'五一|劳动节|五一小长假|黄金周|(?<![一二三四五六七八九十百千万\d])十一(?!点|月|分|届|个|年|号|时|五|万|千|百|元|块|人|次|条|多|份)|国庆|国庆节|端午|中秋|春节|元旦|圣诞|七夕|情人节|清明|愚人节|万圣|感恩节|除夕|腊八|元宵|重阳|'
    r'双十一|双11|11\.11|光棍节|双十二|双12|12\.12|618|六一八|'
    r'龙抬头|中元|冬至|小年|双旦|跨年|小长假')

SOFT_HOLIDAY=re.compile(r'妇女节|植树节|青年节|儿童节|建党节|建军节|教师节|母亲节|父亲节')
HOLIDAY_CONTEXT=re.compile(r'快乐|祝福|庆祝|活动|放假|节日|礼物|怎么过|安排|发圈|当天|今年|明年|去年|贺卡|鲜花|聚餐|晚会|班会|主题')

def seasonal_reason(text):
    """节日/假期内容过了时效；入库、发布和内容巡查共用这一条。"""
    text=str(text or '')
    if SEASONAL.search(text):
        return '节日类内容，过了时效'
    if SOFT_HOLIDAY.search(text) and HOLIDAY_CONTEXT.search(text):
        return '节日类内容，过了时效'
    return ''

# 假期类：暑假在 11 月还被当成「当下/将要发生」就是时间错位。
# 只抓现在进行/计划语气；「去年暑假」「暑假的时候」「人生的暑假」等回忆和比喻放行。
SUMMER_CURRENT=re.compile(
    r'这个暑假|今年暑假|放暑假|快放暑假|暑假了|暑假快(?:到|来)|暑假开始|暑假到来|暑假将至|'
    r'暑假(?:想|打算|准备|要|去|看|学|找|计划|安排|实习|兼职|打工|工|旅游|旅行|留校|补课|作业|学校)')
SUMMER_PAST=re.compile(
    r'去年暑假|上个暑假|上一个暑假|前年暑假|暑假的时候|暑假期间|暑假结束|暑假过完|暑假过后|暑假里|'
    r'人生的暑假|从暑假开始|暑假工(?:赚|挣|攒)的|暑假工(?:的)?经历|暑假(?:打|做)过|'
    r'暑假(?:去|回)了|暑假在|暑假那会|暑假前|暑假后|暑假刚|我是暑假|暑假开始学|'
    r'大[一二三四][^，。！？]{0,20}暑假|大[一二三四]暑假|'
    r'(?:不要|别|不建议|没必要).{0,8}暑假工|暑假工.{0,10}(?:没意义|不建议)|'
    r'去年夏天|夏天的时候|当时夏天|记得夏天|曾经的夏天|夏天已经')

# 夏季制冷/避暑类：不是只有“暑假”三个字。夏天开空调制冷、热醒、30 度、
# 蚊子、凉席、风扇等，在秋冬都不该当成当下内容发。
SUMMER_ACTIVITY=re.compile(
    r'(?:大夏天|夏天|夏季|盛夏|酷暑).{0,24}(?:空调|风扇|制冷|冷风|凉席|蚊帐|蚊子|防晒|冰镇|雪糕|短袖|热)'
    r'|(?:空调|风扇|制冷|冷风).{0,24}(?:大夏天|夏天|夏季|热醒|热死|好热|太热|热得|30度|三十度|二十七八度|蚊子)'
    r'|(?:这个天|这个时节|现在|这天气).{0,30}(?:热|热死|热醒|30度|三十度|蚊子).{0,30}(?:空调|风扇)'
    r'|(?:这个天|这个时节|现在|这天气).{0,30}(?:开空调|空调).{0,30}(?:热|热死|热醒|30度|三十度|蚊子)')

COOLING_USE=re.compile(
 r'制冷|冷风|冷气|超低温空调|空调太冷|空调有点冷|空调不冷|空调不够冷'
 r'|空调温度.{0,6}(?:低|冷)|空调调低|空调开(?:16|17|18|19|20|21|22|23)度'
 r'|(?:热死|热醒|太热|这么热|好热|天气热|热到|热得).{0,20}(?:开(?:着)?空调|空调)'
 r'|(?:开(?:着)?空调|空调).{0,20}(?:热死|热醒|太热|好热|热得)'
 r'|(?:嫌|觉得|说|太|好|这么|那么|天气|宿舍|寝室|屋里|最近|现在).{0,4}热.{0,12}(?:开(?:着)?空调|空调)'
 r'|(?:热死|热醒|太热|这么热|好热|天气热|夏天|夏季|制冷|冷风).{0,30}(?:开(?:着)?空调|空调).{0,12}(?:开(?:着)?窗|窗户)'
 r'|(?:开(?:着)?空调|空调).{0,12}(?:开(?:着)?窗|窗户).{0,30}(?:热死|热醒|太热|这么热|好热|天气热|夏天|夏季|制冷|冷风)')

# Treat reported temperature as evidence of how the AC is being used.
AC_USAGE = re.compile(r'空调.{0,10}(?:开|关)|(?:开|关).{0,12}空调')
AC_HEATING = re.compile(r'制热|暖风|供暖|取暖|暖气')
AC_COOLING_EFFECT = re.compile(
    r'觉得冷|有点冷|冻(?:醒|死|得|着)|冷得|热[的得]?.{0,8}(?:睡不着|睡不下|受不了)|热醒|闷热')
AC_PAST_CONTEXT = re.compile(r'(?:去年|前年|以前|上学期|那年|那时候|当时)')


def contextual_cooling(text):
    for clause in re.split(r'[。！？；!?;\n]+', text):
        if AC_PAST_CONTEXT.search(clause) or AC_HEATING.search(clause):
            continue
        if AC_USAGE.search(clause) and AC_COOLING_EFFECT.search(clause):
            return True
    return False


SUMMER_WORD=re.compile(r'夏天|夏季|盛夏|酷暑')


# 原来的季节规则只覆盖空调/电扇/避暑，漏了遮阳防晒这一组，所以没拦住。
# 只收「遮阳/防晒/晒」这类明确夏季的词；单说「撑伞/打伞」不算（下雨也撑伞）。
SUMMER_SUN=re.compile(
    # 不含「防晒霜/防晒喷雾/防晒衣」：这些是化妆品品类，冬天推荐也正常，

    r'遮阳伞|防晒伞|太阳伞|冰袖'
    r'|晒黑|晒伤|晒脱皮|晒得(?:受不了|没办法|不行|黑)'
    r'|紫外线|太阳(?:太|好|真|很)?毒|太晒了|好晒|热得(?:受不了|不行)')


# 只拦“当前/将要发生”的校历动作；回忆、转述和过去式放行。
CALENDAR_LOCAL_EXEMPT = {'local_history', 'local_channel'}
_GRADUATION = re.compile(
    r'拍毕业照|毕业照|毕业答辩|毕业典礼|离校手续|散伙饭|毕业聚餐')
_GRADUATION_PAST = re.compile(
    r'去年|前年|当时|那时候|记得|回忆|结束了|参加过|去过|的时候|那年|之前|往年|毕业那年|大学的时候|读书的时候|已经(?:结束|拍完|毕业|过去|完成)')
_WINTER_WEATHER = re.compile(
    r'放寒假|寒假|穿羽绒服|羽绒服|下雪了|下雪|暖气|供暖|冻死|冷死|秋裤|棉衣|围巾')
_WINTER_PAST = re.compile(
    r'去年冬天|去年寒假|上个寒假|上一个寒假|前年|当时|那时候|记得|回忆|结束了|寒假的时候|寒假期间|寒假结束|寒假过完|寒假过后|寒假里|寒假那会|寒假前|寒假后|寒假刚|寒假工(?:赚|挣|攒)的|寒假工(?:的)?经历|寒假(?:打|做)过|大[一二三四][^，。！？]{0,20}寒假|反季|已经(?:结束|过完|放完|开学|过去|完成)')
_SUMMER_WEAR = re.compile(r'穿短袖|短袖|中暑|热死|热醒|热得受不了|热死了')


def _bj_month(now=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo('Asia/Shanghai')).month


def _calendar_current(pattern, text, past):
    for clause in re.split(r'[。！？；;\n]+', text):
        if pattern.search(clause) and not past.search(clause):
            return True
    return False


_LUNAR={'春节': ['2026-02-17', '2027-02-07', '2028-01-26', '2029-02-13', '2030-02-02', '2031-01-23', '2032-02-11'], '端午': ['2026-06-19', '2027-06-09', '2028-05-28', '2029-06-16', '2030-06-05', '2031-06-24', '2032-06-12'], '七夕': ['2026-08-19', '2027-08-08', '2028-08-26', '2029-08-16', '2030-08-05', '2031-08-24', '2032-08-12'], '中秋': ['2026-09-25', '2027-09-15', '2028-10-03', '2029-09-22', '2030-09-12', '2031-10-01', '2032-09-19']}
import datetime as _dt
_EVENT=re.compile(r'暑假|寒假|(?<!\d)(?:520|5[月.·-]20日?)(?!\d)|五二零|七夕(?:节)?|情人节|端午节?|中秋节?|国庆节?|圣诞节?|元旦|春节|四六级|四级|六级|高考|考研初试|军训|新生报到|毕业典礼')
_TERM_MONTH=re.compile(r'开学(?:后|才|已经|刚刚|刚)?(?:第?[一1]个?月|[一1]个?多月|一个半月|半个月|首月|第?[二两2]个?月|[二两2]个?多月)')
def _term_month_reason(text,now):
    month=_bj_month(now)
    for m in _TERM_MONTH.finditer(text):
        left=text[max(0,m.start()-14):m.start()]
        right=text[m.end():m.end()+25]
        if re.search(r'(去年|前年|记得|当时|曾经|上学期|上个学期|明年|下学期|回忆|从|自从|以前)[^，。！？；]{0,7}$',left):continue
        if re.match(r'的时候|那会|以来|之前|后|前|就已经|就开始|就认识|到现在',right):continue
        if re.search(r'花了|用了|买了|认识了|记得|已经过去',right) and not re.search(r'够不够|够吗|够么',right):continue
        if re.search(r'二|两|2',m[0]):
            allowed=(3,4,5,10,11)
        elif '第' in m[0] or '首' in m[0] or re.search(r'够|预算|生活费',right):
            allowed=(2,3,8,9)
        else:
            allowed=(2,3,4,8,9,10)
        if month not in allowed:return '时效错位：%d月与“%s”的开学时间不符'%(month,m[0])
    return ''

# GN00064. A decision is scoped to the actual publication date and body.
import hashlib as _hash
from functools import lru_cache as _cache
_BJT=_dt.timezone(_dt.timedelta(hours=8))
def _day(at):
    return _dt.datetime.fromtimestamp(time.time() if at is None else float(at),_BJT).date()

def approval_key(text,at):
    return _day(at).isoformat()+':'+_hash.sha256(str(text).strip().encode()).hexdigest()

_ANCHOR=re.compile(r'(?<!\d)(?:(20\d\d)年)?(1[0-2]|0?[1-9])月([0-3]?\d)[号日]?')
_REL=re.compile('后天|明天|明早|今晚|今天|今早|明晚|下周|本周末|这周末|后晚')
_CONTEXT=re.compile('报名|截止|比赛|活动|开幕|开考|考试|考[四六]|考研|讲座|抢票|演出|报到|返校|开学|放假|典礼|开售|开抢|面试|答辩|出分|查成绩|迎新|军训|四六级|四级|六级')
_ANNUAL=re.compile('暑假|寒假|开学|放假|新学期|毕业季|毕业典礼|军训|新生报到|期中考|期末考|高考|四六级|考研初试|中秋|端午|国庆|圣诞|元旦|七夕|情人节|春节|五一假期|清明节|五二零|(?<![0-9])520(?![0-9])')
_PAST=re.compile('上个月|去年|上个学期|上学期|以前|曾经|记得|回忆|那时候|当年|那年|那会|当时|前年|往年|以来|到现在|一直|的时候|已经过去|那天我|过完了|从开学|从刚开学|刚开学就|去年底')
_FAR=re.compile('明年|后年|下学期|下个学期|等到明年|如果|假如|每年|每次')
_LIVE=re.compile('马上|即将|眼看|快到|就要|又要|临近|刚刚|刚放|刚开|倒计时|还有[零一二三四五六七八九十两0-9]+天|正在|现在|快放|快开|终于|迎来|临近|快过|在家|怎么过|还有多久|放几天|要不要送|送什么|延迟|推迟|开学了|放假了|放假啦|要到了')
# GN00065: ranges are evidence about the speaker's reference time, not a word blacklist.
import unicodedata as _ud
_SEASONS={'春':(3,4,5),'夏':(6,7,8),'秋':(9,10,11),'冬':(12,1,2)}
_BREAKS={'暑':((6,7,8),(7,8,9)),'寒':((1,2),(1,2,3))}
_SEASON_NAME=re.compile(r'([春夏秋冬])(?:天|季|日|意|景|末|初)|(?:初|深|暮|入|盛|隆|早|晚)([春夏秋冬])')
_HOL_PERIOD=re.compile(r'([暑寒])(?:假|期)')
_SPORTS=re.compile(r'运动会|校运会|田径赛|校运赛')
_EXPOSURE=re.compile(r'暴晒|曝晒|晒(?:黑|化|伤|死|到|晕|得|成|红)|又晒|烈日|大太阳|热(?:死|得|到|晕|化|炸)|中暑|汗流|高温|酷热|炎热')
_TEMP=re.compile(r'(?<!\d)(?:3\d|4[0-9]|三十[一二三四五六七八九多]?|四十)(?:多|几)?(?:度|°[Cc]?|℃)')
_HIST=re.compile(r'去年|前年|往年|当年|那年|那场|那时候|回忆|以前|曾经|还记得那|上(?:个|一个)(?:寒假|暑假|学期)|那会儿|那天|当时|小时候')
_PLAN=re.compile(r'明年|后年|下学期|明春|下个|等到|期待|盼着|等[春夏秋冬]|希望|计划|打算|如果|假如|每年|每次|每到')
_NOW=re.compile(r'今天|今日|明天|明早|明晚|后天|现在|这几天|这两天|眼下|这周|本周|刚刚|目前|马上|即将|终于|又到|此刻|最近|快到|就快')
_RESULT=re.compile(r'刚(?:过|结束|放完)|过完|结束没多久|刚返校|刚回来|刚回校|一回校|开学一看|一称|长胖|晒黑|胖了|瘦了|长了.{0,4}斤|重了|黑了|作息.{0,6}调|回来.{0,6}认不出|余额不足')
_CLAIMS=re.compile(r'来[了啦]|到了|来临|最后一个|第一个|第[一二三四五六七八九十\d]+个|又是|已是|正值|已经|这是|现在是|拍的|晒晒|好美|终于|入[春夏秋冬]了')
def _scope(part):
    # A current assertion after a recollection starts a fresh scope.
    if _HIST.search(part) and re.search('和今天|比今天|相比|对比|那时候的我',part):return 'past'
    marks=list(_NOW.finditer(part))
    if marks and not re.search(r'(?:明年|后年|去年|前年)的?今天',part):
        return 'current'
    if _HIST.search(part):return 'past'
    if _PLAN.search(part):return 'future'
    return 'unmarked'

def _interval(part,day):
    anchors=list(_ANCHOR.finditer(part))
    if not anchors:return '',''
    dates=[]
    for i,m in enumerate(anchors):
        y,mo,d=m.groups()
        try:target=_dt.date(int(y or day.year),int(mo),int(d))
        except ValueError:return 'review','日期无法识别'
        left=part[anchors[i-1].end() if i else 0:m.start()]
        right=part[m.end():anchors[i+1].start() if i+1<len(anchors) else len(part)]
        rel=re.search(r'(今天|明天|后天|昨日|昨天)(?:就是|是|为|就|[，,（(])?$',left)
        if rel and (target-day).days!={'今天':0,'明天':1,'后天':2,'昨天':-1,'昨日':-1}[rel[1]]:
            return 'block','相对时间与日历日期冲突'
        end=bool(re.search(r'(?:截至|截止|最迟|结束时间|到|至)[:：为是]?$',left) or re.match(r'(?:前|将|报名|正式|活动)?(?:截至|截止|结束|关停|闭幕)',right))
        dates.append((target,end,bool(y)))
    if not _CONTEXT.search(part) and not any(x[1] for x in dates):return '',''
    if any(a[0]>b[0] and b[1] for a,b in zip(dates,dates[1:])):
        return 'review','起止日期倒置或跨年待核'
    ends=[x for x in dates if x[1]]
    if len(ends)>1 and len(set(x[0] for x in ends))>1:return 'review','存在多个截止日期'
    if ends:
        target,_,year=ends[-1]
        if target<day:
            if not year and (day-target).days>300:return 'review','跨年截止日待核'
            return 'block','活动截止日期已过'
        return 'pass',''
    if any(x[0]<day for x in dates) and re.search('即将|将于|报名中|请参加|招募中|倒计时|开抢',part):return 'review','活动时间待核'
    return '',''

def _calendar_frame(part,day,scope):
    month=day.month
    pending=''
    for m in _SEASON_NAME.finditer(part):
        season=m[1] or m[2]
        if month in _SEASONS[season]:continue
        area=part[max(0,m.start()-16):m.end()+14]
        if re.search('春天里|夏天里|四季|春夏|秋冬|冬天的衣服|什么时候|喜欢|讨厌|名字|歌词|歌名',area):continue
        if re.search('小说|番剧|电影|书名|片名|电视剧|校招|招聘|学期|联赛|赛季|春季班|秋季班|课程|制度|春季学期|秋季学期',part) and not re.search('风景|赏花|落叶|校园里',area):continue
        if _CLAIMS.search(area) or (scope=='current' and re.search('气温|学校|校园|操场|风景|天气|花开|开花|拍照',area)):
            return 'block','当前季节与%s季场景不符'%season
        if re.search('校园|学校|操场|校内|宿舍|风景|开花|赏花|照片',area):pending='季节场景时间待核'
    for m in _HOL_PERIOD.finditer(part):
        if '寒暑假' in part or re.search('实习招|兼职招|找实习|实习机会|准备找|假前|假计划|假打算',part):continue
        active,recent=_BREAKS[m[1]]
        if month not in active and re.search('带.{0,8}(?:走走|去玩|出去玩)|出国项目|就要走|假里|放假回家|就要去',part):pending='假期出行日期待核'
        if _RESULT.search(part) and not re.search("到现在|一直|以来",part):
            if month not in recent:return 'block','假期刚结束的结果与当前月份不符'
            return 'pass',''
        if month not in active:
            if re.search('放假中|假期过半|第.{1,3}天|放了.{1,5}个月|每天在家|好无聊|在家躺|过了一半',part):
                return 'block','假期进行时与当前月份不符'
            if re.search('在家|留校|返校|无聊|同学都|回校',part):pending='假期阶段不确定'
    sports=_SPORTS.search(part)
    if sports:
        if _EXPOSURE.search(part) and month not in (4,5,6,7,8,9,10):
            return 'block','运动会高温暴晒场景与月份不符'
        if re.search('求.{0,6}攻略|要注意什么|求推荐',part):pending='运动会日期需核对本校校历'
        if not re.search('项目怎么|怎么练|经验|技巧|一般|参加过|怎样训练',part) and (scope=='current' or re.search('这周|周[一二三四五六日]|报名|开幕|开始|下周|停课',part)):
            pending='运动会日期需核对本校校历'
    if _TEMP.search(part) and not re.search('发烧|体温|发热|洗澡|水温|空调|酒精|酒量|角度|暖气|室温',part):
        if scope=='current' or _EXPOSURE.search(part):pending='气温描述缺少本地实况确认'
    if pending:return 'review',pending
    return '',''


def _facts(text,day,origin):
    text=_ud.normalize('NFKC',text).replace('五二〇','520').replace('五二○','520').replace('五二零','520')
    text=re.sub(r'(?<!\d)(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)',r'\1年\2月\3日',text)

    review=''
    for line in re.split(r'[。！？!?\n；;]',text):
        if not line:continue
        # Do not let a recollection mask a separate current assertion.
        for part in re.split(r'不过|但是|然而|可是|[，,](?=现在|马上|明天|今天|后天|今年|即将|如今|这次|眼下|上学期|上个学期|去年|前年|回忆|以前|明年|下学期)',line):
            if not part:continue
            part=re.sub(r'(之前|当时|以前|从|自从)刚开学',r'\1那时',part)
            scope=_scope(part)
            if scope in ('past','future') and not re.search('(?:今天|明天|后天)(?:是|就是|要|就)?(?:520|[0-9]+月)',part):continue
            if re.search(r'开学前.{0,10}了|开学第一.{0,12}(?:了|一直|已经)|不想开学[了]?$|开学后.{0,10}(?:拍的|以前)|上个暑假|上个寒假',part) and scope!='current':continue
            if scope!='current' and (_PAST.search(part) or _FAR.search(part)) and not _RESULT.search(part) and not _SPORTS.search(part):continue
            phase,detail=_calendar_frame(part,day,scope)
            if phase=='block':return phase,detail
            if phase=='review':review=detail
            interval,why=_interval(part,day)
            if interval=='block':return interval,why
            if interval=='review':review=why
            if phase=='pass' and not _CONTEXT.search(part):continue
            issue=_legacy_date(part.replace('记得','') if scope=='current' else part,int(_dt.datetime.combine(day,_dt.time(12),_BJT).timestamp()))
            if issue:
                if issue.startswith('时效待核') or ('或日期待核' in issue and not re.search('520|五二零|5月20|5[.]20|七夕|国庆|端午|春节|圣诞|情人节|中秋|元旦',part)):review=issue
                else:return 'block',issue
            rel=_REL.search(part); explicit=_ANCHOR.search(part)
            ctx=_CONTEXT.search(part)
            if rel and ctx and abs(ctx.start()-rel.start())>14 and not explicit:rel=None
            if ctx and not re.search('返校回来|返校回到|网上看到|平时|之前就|考试结束了',part):
                if rel and origin and origin!=day:
                    return 'block','原帖相对日期已跨日'
                if explicit:
                    if interval=='review':review=why
                elif rel and not origin:review='相对日期缺少可核实的原帖日期'
                elif re.search(r'倒计时|还有\d+天|正在报名|报名中|即将截止',part):review='倒计时或截止时间缺少可靠依据'
            event=_ANNUAL.search(part)
            if event and event[0]=='520' and re.search(r'520(?:元|块|米|万|分|路|室|寝)|(?:给我|转了|打了|发了|花了|预算|价格)520',part):continue
            if event and re.search('寒暑假|每逢|一般来说|每学期',part):continue
            if event and (_LIVE.search(part) or rel):
                if event[0] in ('开学','新学期') and re.search('开学(?:后|以后|这么久|以来|到现在)',part) and not rel:continue
                if event[0] in ('开学','新学期') and day.month not in (2,3,8,9):
                    if re.search('开学了|刚开学|马上开学|明天开学|快开学',part):return 'block','开学当下与学期不符'
                    review='开学时间待核'
                if event[0] in ('暑假','寒假') and not re.search('假前|假后|假实习|假和.*了',part) and day.month not in ((6,7,8) if event[0]=='暑假' else (1,2)):
                    if re.search('正在放|现在是|刚放|终于放|放.{0,2}假了|在家.{0,5}无聊',part):return 'block','假期当下与月份不符'
                    review='假期时间待核'
                if event[0] in ('毕业季','毕业典礼','军训','新生报到') and day.month not in ((5,6,7) if '毕业' in event[0] else (8,9,10)):review='学校活动日期待核'
                if event[0] in ('五一假期','清明节','期中考','期末考','高考','考研初试','四六级','放假') and not explicit:review='实际校历或考试日待核'
            stamp=int(_dt.datetime.combine(day,_dt.time(12),_BJT).timestamp())
            if exam_soon_reason(part,stamp):review='请核对相对考试日期'
            if (DATEMD.search(part) or DATECN.search(part) or DATEEVT.search(part) or DATED.search(part)) and not explicit and not re.search(r'5[.]20',part):
                review='缺少可验证的日期上下文'
            if seasonal_reason(part) and not re.search('元旦|春节|中秋|端午|国庆|七夕|圣诞|情人节',part) and HOLIDAY_CONTEXT.search(part):review='节日日期待核实'
            for gate in (_calendar_facts,season_reason,term_start_reason,final_exam_reason,makeup_reason,winter_ticket_reason,graduate_adjustment_reason,freshman_reason):
                issue=gate(part,stamp)
                if issue:
                    if gate in (season_reason,makeup_reason,winter_ticket_reason,graduate_adjustment_reason,term_start_reason):
                        if gate==term_start_reason and re.search('开学要带|开学带|开学报到|开学典礼|开学第一周',part):return 'block',issue
                        if _LIVE.search(part) or rel or re.search('票|开学|开空调|电扇|风扇',part):review=review or issue
                        continue
                    return 'block',issue
    return ('review',review) if review else ('pass','')

@_cache(maxsize=16000)
def _temporal_cached(text,day,origin):
    return _facts(re.sub(r'\s+','',text),day,origin)

def temporal(value,at=None):
    if not isinstance(value,dict):value={'content':value}
    text=str(value.get('content') or '')
    origin=None
    for k in ('source_publish_at','source_published_at','local_history_source_at_ms'):
        try:
            x=float(value.get(k) or 0)
            if x>1e11:x/=1000
            if x>946684800:origin=_day(x);break
        except (ValueError,TypeError,OverflowError,OSError):pass
    try:
        if int(value.get('source_valid_until') or value.get('creation_valid_until') or 0) and int(value.get('source_valid_until') or value.get('creation_valid_until'))<=int(time.time() if at is None else at):
            return 'block','时效错位：素材有效期已过'
    except (TypeError,ValueError):return 'review','时效待核：有效期无法识别'
    day=_day(at)
    local=value.get('source_type') in ('local_history','local_channel')
    kind=value.get('kind') or value.get('suggested_kind') or ('anonymous' if value.get('source_anonymous') else 'normal')
    city=school_city(_cross_terms()[0]) if '来' in text and not local else ''
    blocks,checks,clean=_contexts(text,day,local,kind,city)
    state,reason=_temporal_cached(clean,day,origin)
    if blocks:return 'block','时效错位：'+'、'.join(dict.fromkeys(blocks))
    if state!='block' and checks:
        if any('匿名' in c or '普通工作日' in c for c in checks):return 'review','时效待核：'+'、'.join(checks)
        state,reason='review','、'.join(checks)
    if state=='review' and value.get('time_approved')==approval_key(text,at):return 'pass',''
    if state=='pass':return state,''
    return state,('时效待核：' if state=='review' else '时效错位：')+reason.split('：')[-1]

def temporal_job(con,circle,data,at):
    source=data.get('material_source') or data.get('id')
    base={}
    if source:
        row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,str(source))).fetchone()
        if row:base=json.loads(row[0])
    if base and base.get('content')!=data.get('content'):
        original=temporal({**base,'kind':data.get('kind') or base.get('suggested_kind')},at)
        if original[0]!='pass':return original
    return temporal({**base,**data},at)

def date_mismatch(text,now=None):
    state,reason=temporal(text,now)
    return reason if state=='block' else ''

def _legacy_date(text,now=None):
    text=re.sub(r'\s+','',str(text or ''))
    day=_dt.datetime.fromtimestamp(time.time() if now is None else now,_dt.timezone(_dt.timedelta(hours=8))).date()
    if '开学' in text:
        issue=_term_month_reason(text,now)
        if issue:return issue
    for m in _EVENT.finditer(text):
        w=m[0]; a=text[max(0,m.start()-15):m.start()]; b=text[m.end():m.end()+24]
        if w=='情人节' and a.endswith('七夕'):continue
        if re.search(r'(?:去年|明年|前年|回忆|上一个|上个|当年|那年|那次|以前|记得|曾经|过去的|计划明年|大[一二三四]那年)[^。！？；，]{0,6}$',a) or re.match(r'(?:的时候|那会|那天我|已经过去|过后|结束后|刚过|去过|去了|回了|曾经|赚的|的回忆)',b):continue
        if w in ('暑假','寒假'):
            if a.endswith(('寒','寒暑','每年','每到','每个','一到','如果','比如','明年放')) or b.startswith(('暑假','都','期间曾','实习机会')):continue
            if b.startswith("怎么过都行"):continue
            if day.month in ((6,7,8) if w=='暑假' else (1,2)):continue
            if re.search('正在放|现在是|快放|马上放|这个|正值|放了|还在放',a[-5:]) or re.match('被爸妈|对象|一个人每天|好无聊|在家好无聊|怎么过|过半|余额|还剩|已经过|马上|就要|快到了|开始了|到了|上班中|每天|了[，。！]|真的好|都快',b):
                return '时效错位：当前不是'+w+'，正文在描述假期当下'
            continue
        ahead=re.search(r'(今天|明天|后天)(?:就|要|就是|是|开始|就要|要到|就到)?$',a)
        imminent=bool(ahead or re.search(r'(马上|即将|快到|快要|快|临近|还有\d+天|迎来|准备过|正在)(?:就|又|也)?(?:到|是|开始|就要|要|就是|迎来|到了)?$',a) or re.match('将至|快到了|倒计时|马上|就要开始',b))
        if w in ('四六级','四级','六级','考研初试','高考','军训','新生报到','毕业典礼'):
            if not imminent:continue
            if w in ('军训','新生报到','毕业典礼'):
                if day.month not in ((5,6,7) if w=='毕业典礼' else (8,9,10)):return '时效错位：'+w+'不在校历窗口'
            elif ahead or day.month not in ((6,12) if '级' in w else (6,) if w=='高考' else (12,)):
                return '时效待核：请核实具体考试日 '+w
            continue
        if w[0] in '5五' and (re.match('元|块|万|米|分|室|号楼|寝|路|次|个人|红包|的红包',b) or re.search('给我$|转了|打了|花了|发了|收了|花费|价格|预算',a[-4:])):continue
        if not imminent and (re.search('准备了|送了|买了|说了|送过|发过|吵架|没给|没有给',b) or re.search('因为|当时',a[-4:])):continue
        if not (imminent or re.search('送|礼物|怎么过|咋过|去哪|放假|假期|安排|表白|脱单|快乐|有人一起|找对象|回家|活动|约会|有啥计划',b[:14]) or re.search('准备|怎么过|一起过|第一个|求个|求一个|庆祝',a[-6:])):continue
        event='520' if w[0] in '5五' else w.rstrip('节') if w not in ('春节','情人节') else w
        fixed={'520':(5,20),'情人节':(2,14),'圣诞':(12,25),'元旦':(1,1),'国庆':(10,1)}
        dates=[_dt.date(y,*fixed[event]) for y in (day.year,day.year+1)] if event in fixed else [_dt.date.fromisoformat(x) for x in _LUNAR.get(event,())]
        delta=[(x-day).days for x in dates]
        if ahead:
            if ('今天','明天','后天').index(ahead[1]) in delta:continue
        elif any((-6 if event in ('国庆','春节') else -2 if event in ('中秋','端午') else 0)<=x<=14 for x in delta):continue
        return '时效错位或日期待核：'+w+'与计划发布日期不符'
    return ''

def calendar_reason(text, now=None, source_type=None):
    """中国高校 12 个月校历强时令硬规则。

    新生入学/选床位/军训 8-10 月；毕业 5-7 月；盛夏/暑假 6-8 月；
    寒冬/寒假 11-2 月。仅拦当前/将要发生，明确回忆放行。
    三类来源使用同一时间语义判定。
    """
    text = str(text or '')
    return date_mismatch(text,now)

def _calendar_facts(text,now):
    if not text:
        return ''
    month = _bj_month(now)
    if month not in (8, 9, 10) and _calendar_current(FRESHMAN, text, FRESHMAN_PAST):
        return '时间错位：这是新生入学/选床位/军训季（仅 8–10 月）的内容，当前是%d月' % month
    if month not in (5, 6, 7) and _calendar_current(_GRADUATION, text, _GRADUATION_PAST):
        return '时间错位：这是毕业季（仅 5–7 月）的内容，当前是%d月' % month
    if month not in (6, 7, 8):
        summer = (SUMMER_CURRENT.search(text) or SUMMER_ACTIVITY.search(text)
                  or COOLING_USE.search(text) or contextual_cooling(text)
                  or SUMMER_WORD.search(text) or SUMMER_SUN.search(text)
                  or _SUMMER_WEAR.search(text))
        if summer and not SUMMER_PAST.search(text):
            return '时间错位：这是盛夏/暑假季（仅 6–8 月）的内容，当前是%d月' % month
    if month not in (11, 12, 1, 2) and _calendar_current(_WINTER_WEATHER, text, _WINTER_PAST):
        return '时间错位：这是寒冬/寒假季（仅 11–2 月）的内容，当前是%d月' % month
    return ''

def winter_ticket_reason(text, now=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    day = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo('Asia/Shanghai'))
    if day.month == 1 or (day.month == 12 and day.day >= 15):
        return ''
    if not re.search(r'抢(?:到|不到|不着|了)?(?:车|火车|高铁)?票|买(?:到|不到|了)?(?:车|火车|高铁)?票|(?:车票|高铁票|火车票).{0,12}(?:怎么买|什么时候|抢)', text):
        return ''
    if re.search(r'去年|前年', text):
        return ''
    explicit = re.search(r'寒假|春运|返乡|回家过年|放假回家|过年回家|回家的票', text)
    event = re.search(r'演唱会|音乐节|比赛|球赛|电影|景区|门票|国庆|五一|暑假|周末|元旦|清明|中秋|端午', text)
    timely = re.search(r'抢(?:到|不到)票|大家.{0,12}(?:抢票|买票)|(?:啥时候|什么时候|现在).{0,15}(?:买票|抢票)|(?:抢票|买票).{0,15}(?:啥时候|什么时候|要怎么走)', text)
    if explicit or (timely and not event):
        return '时间错位：寒假返乡抢票仅在 12 月 15 日至 1 月 31 日发布'
    return ''


# Official dates belong to a specific admissions year. An unverified season
# must not turn a time-bound archived result into a current campus post.
GRAD_ADJUSTMENT_WINDOWS = {}
GRAD_ADJUSTMENT = re.compile(
    r'调剂(?:系统|志愿|复试|名额|意向|缺额|通知|到.{0,12}(?:学校|院校|大学))'
    r'|(?:考研|研究生|报考|一志愿|第一志愿|没考上|未考上|考不上|落榜|进不了复试|国家线|待录取).{0,32}调剂'
    r'|调剂.{0,24}(?:考研|研究生|一志愿|第一志愿|国家线|没考上|未考上|复试|待录取)')
GRAD_OUTCOME = re.compile(
    r'没考上|未考上|落榜|没过国家线|未过国家线|没进复试|复试(?:被刷|没过|未通过)'
    r'|(?:一志愿|第一志愿).{0,12}(?:被刷|没录取|未录取|没上|未上)'
    r'|(?:收到|正在等|还没收到).{0,10}(?:调剂通知|调剂复试|待录取)')
OTHER_ADJUSTMENT = re.compile(
    r'(?:宿舍|寝室|床位|课表|课程|选课|排课|上课时间|工位|场地|教室).{0,8}调剂'
    r'|调剂.{0,8}(?:宿舍|寝室|床位|课表|课程|选课|教室)'
    r'|高考.{0,10}(?:服从|专业)调剂|服从专业调剂')


def graduate_adjustment_reason(text, now=None):
    text = str(text or '')
    if not GRAD_ADJUSTMENT.search(text):
        return ''
    if OTHER_ADJUSTMENT.search(text) and not re.search(
            r'考研|研究生|国家线|调剂(?:复试|系统)|待录取', text):
        return ''
    # A completed failure or a concrete fallback choice is time-bound even
    # when the post uses tentative wording or omits the word 考研.
    if not GRAD_OUTCOME.search(text) and not re.search(
            r'调剂(?:到|去|系统|志愿|复试|名额|意向|缺额|通知)|(?:现在|今天|刚|已经).{0,12}调剂', text):
        return ''
    day = time.gmtime((time.time() if now is None else now) + 8 * 3600)
    window = GRAD_ADJUSTMENT_WINDOWS.get(day.tm_year)
    if window and window[0] <= (day.tm_mon, day.tm_mday) <= window[1]:
        return ''
    return '时间错位：研究生调剂结果及当期操作须符合已核实的招生调剂时段'


WINTER_FAN=re.compile(
    r'(?:开|关|吹|用).{0,8}(?:电扇|风扇)'
    r'|(?:电扇|风扇).{0,8}(?:开|关|吹|用|吵|声音|睡不着)')

WINTER_BREAK=re.compile(r'寒假')
WINTER_BREAK_PAST=re.compile(
    r'去年寒假|上个寒假|上一个寒假|前年寒假|寒假的时候|寒假期间|寒假结束|寒假过完|寒假过后|寒假里|寒假那会|'
    r'寒假前|寒假后|寒假刚|寒假回忆|寒假(?:去|回)了|寒假在|我是寒假|'
    r'寒假工(?:赚|挣|攒)的|寒假工(?:的)?经历|寒假(?:打|做)过|大[一二三四][^，。！？]{0,20}寒假')

def winter_break_reason(text, now=None, source_type=None):
    """寒冬/寒假只在 11-2 月成立；其他月份把寒假写成当下/将要发生一律拦。"""
    text=str(text or '')
    if str(source_type or '') in CALENDAR_LOCAL_EXEMPT:return ''
    month=_bj_month(now)
    if month in (11,12,1,2):return ''
    if WINTER_BREAK_PAST.search(text):return ''
    if WINTER_BREAK.search(text):
        return '时间错位：现在不是寒假/寒冬季（11–2月），不发把寒假写成当下/将要发生的内容'
    return ''

def season_reason(text, now=None, source_type=None):
    """季节内容与实际月份不符时返回拦截原因，否则空串。"""
    text=str(text or '')
    if str(source_type or '') in CALENDAR_LOCAL_EXEMPT:return ''
    month=_bj_month(now)
    if 6<=month<=8:return ''
    if WINTER_FAN.search(text) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容在说开/关电扇或风扇'
    if SUMMER_ACTIVITY.search(text) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容在说夏天开空调/制冷或避暑'
    if (COOLING_USE.search(text) or contextual_cooling(text)) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容在说空调制冷/冷风/调低温度'
    if AC_USAGE.search(text) and not AC_HEATING.search(text) and not AC_PAST_CONTEXT.search(text) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容在说开/关空调'
    if SUMMER_WORD.search(text) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容提到夏天/夏季'
    if SUMMER_SUN.search(text) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容在说遮阳伞/防晒/晒黑这类夏季内容'
    if _SUMMER_WEAR.search(text) and not SUMMER_PAST.search(text):
        return '季节时间错位：当前不是夏季，内容在说短袖/中暑/热死这类盛夏内容'
    if not SUMMER_CURRENT.search(text):return ''
    if SUMMER_PAST.search(text):return ''
    return '季节时间错位：当前是%d月，内容仍在说暑假当下/将要发生'%month

# 答疑承诺类：填充号不能真的替学长学姐答疑，也不能承诺回复所有评论。
# 强命中直接拦；弱命中只在不是「请教学长学姐」时才拦。
SOLICIT_STRONG=re.compile(
    r'我是.{0,10}(?:学姐|学长|师兄|师姐).{0,24}(?:有问题|可以问|问我|答疑|解答|回答|咨询)'
    r'|(?:大[一二三四]|研[一二三]|博[一二三四]).{0,4}(?:学姐|学长|师兄|师姐).{0,16}(?:可以问|问我|答疑|解答|回答|帮你们)'
    r'|(?:帮|给).{0,4}(?:你们|大家|学弟学妹).{0,6}(?:解答|答疑|回答)'
    r'|作为(?:学长|学姐|师兄|师姐).{0,12}(?:解答|回答|答疑)'
    r'|回复.{0,6}(?:所有|全部|每一条)评论'
    r'|评论.{0,8}(?:全部|一一|逐条|都会|所有).{0,4}(?:回复|解答|回答)'
    r'|评论区.{0,12}(?:都会|全部|一一|逐条).{0,4}(?:回答|解答|回复)'
    r'|有问必答|知无不言|在线答疑|欢迎提问|随便问(?=$|[。！？!?，,\s]|吧|啥|什么)|答疑帖|解答帖'
    r'|每个问题.{0,6}(?:解答|回答)|挑战回复每一条评论|敢评论就敢回答'
    r'|开个楼.{0,8}有问题|有问题.{0,8}(?:留一下|留言|评论区).{0,8}(?:回复|解答|回答)')
SOLICIT_WEAK=re.compile(
    r'(?:学姐|学长|师兄|师姐).{0,10}(?:帮|解答|答疑|回答|回复)'
    r'|有问题.{0,8}(?:问我|私信我|留言|评论区)'
    r'|(?:都会|一一|逐条|全部|所有).{0,4}(?:回复|解答|回答).{0,6}(?:评论|留言|问题)')
SOLICIT_ASK=re.compile(
    r'请教|想问|请问|求助|求帮|帮我|帮忙|分析|怎么回复|给点建议|有没有|求问|问一下|咨询一下|'
    r'求推荐|求学长|求学姐|可以回答一下|能回答|能聊聊|有经验的学长学姐')

def solicit_reason(text):
    """承诺答疑/包回复类内容；请教学长学姐的提问放行。"""
    text=str(text or '')
    if not (SOLICIT_STRONG.search(text) or SOLICIT_WEAK.search(text)):return ''
    if SOLICIT_ASK.search(text) and not SOLICIT_STRONG.search(text):return ''
    return '答疑承诺类内容：以学长/学姐身份包揽回答问题，填充号无法兑现'

# 校内计划/选拔类：各校计划设置不同，填充号无法核实，也不能替学校报名或介绍。
PROGRAM=re.compile(
    r'拔尖计划|强基计划|卓越计划|择优计划|保研计划|推免计划|拔尖班|强基班|'
    r'卓越工程师(?:班|计划)|'
    r'(?:实验班|基地班|精英班|创新班|特色班|卓越班).{0,20}(?:报名|选拔|名额|入选|竞争|面试|考核|培养|申请|怎么样|条件|政策|区别|介绍|了解|准备)|'
    r'(?:报名|选拔|名额|入选|竞争|考核|培养|申请|怎么样|条件|政策).{0,20}(?:实验班|基地班|精英班|创新班|特色班|卓越班)|'
    r'(?:本硕|本博|硕博|联合培养|中外合作).{0,12}(?:班|项目|计划).{0,20}(?:报名|选拔|名额|入选|竞争|培养|申请|怎么样|条件|政策)')

def program_reason(text):
    """校内计划、选拔班型等校校不同的内容；没有本校通知依据就不发。"""
    text=str(text or '')
    if PROGRAM.search(text):
        return '校内计划/选拔类内容：各校计划设置不同，填充号无法核实，也不能替学校报名或介绍'
    return ''

# 代招/资源对接类：发出去必须有人继续联系、报名、安排，填充号无法兑现。
REFERRAL=re.compile(
    r'(?:招聘|招募|急招|代招|招收).{0,16}(?:家教|兼职|代理|校园代理)|'
    r'(?:招个|招几个|招一批).{0,16}(?:家教|老师|兼职|代理|校园代理)|'
    r'(?:家长|学生|生源|单子).{0,24}(?:资源|单子|生源).{0,24}(?:找|招|介绍|推荐|对接|帮忙).{0,24}(?:家教|老师|兼职)|'
    r'(?:家长|学生|生源|单子|资源).{0,24}(?:想让我|让我|帮忙).{0,12}(?:找|招|介绍|推荐|对接).{0,24}(?:家教|老师|兼职)|'
    r'帮忙(?:多)?(?:找|招|介绍|推荐|对接)(?:几个|一些|个)?(?:家教|老师|兼职)|'
    r'(?:想做|想找|需要|有意|可以).{0,12}(?:家教|兼职).{0,20}(?:私信我|联系我|加我|报名)|'
    r'(?:家教|兼职).{0,12}(?:私信我|联系我|加我)')

def referral_reason(text):
    """代招、资源对接、需要后续真人联系的内容；避免把普通经历和提问误伤。"""
    text=str(text or '')
    if REFERRAL.search(text):
        return '代招/对接类内容：需要后续真人联系、报名或安排，填充号无法兑现'
    return ''

# 征集校园公共意见类：填充号不能征集、收集、汇总学校/校园网/后勤/食堂/宿舍/教务等
# 公共事务的问题、意见、吐槽，也不能发起对学校的集体评价或投诉。
# 个人送礼、购物、关系/活动征集不含公共事务对象，放行。
OPINION_SUBJECT=(
    r'(?:校园网|校园网络|学校网络|校园\s*WiFi|校园wifi|'
    r'学校(?!附近|周边|门口|旁边|对面|外面|外侧|里的情侣|里的同学|里的生活|里的美食|里的风景|里的活动|里的社团|里的比赛|恋爱|情侣)|'
    r'校方|学校领导|校领导|校长|'
    r'后勤|食堂|'
    r'宿舍.{0,4}(?:热水|空调|电费|水费|水电|门禁|查寝|断电|楼道|走廊|垃圾桶|卫生|维修|设施|条件|分配|搬迁|调整|管理|楼层|高楼)|'
    r'寝室.{0,4}(?:热水|空调|电费|水费|水电|门禁|查寝|断电|楼道|走廊|垃圾桶|卫生|维修|设施|条件|分配|搬迁|调整|管理|楼层|高楼)|'
    r'教务处|教务|辅导员|'
    r'校园卡|热水|空调|快递(?:站|点|服务|柜|中心)|图书馆|校医院|校车|'
    r'校园环境|校园设施|校园建设|校园管理|校园服务|校园安全|学校政策|'
    r'学费|住宿费|收费|奖学金|助学金|评优|评奖|门禁|查寝|断电|晚归)'
)
OPINION_WORD=(
    r'(?:问题|意见|建议|看法|吐槽|反馈|反映|投诉|举报|评价|体验|改进|改善|'
    r'满意|不满|情况|毛病|槽点|需求|诉求|心声|想法|态度|感受|避雷|怎么看|如何看|怎么评价)'
)
OPINION_COLLECT=r'(?:征集|收集|征求|汇总|调查|问卷|投票|接龙|统计|做个问卷|发起投票|开个接龙)(?!我们|我|咱们)'
OPINION_ASK=r'(?:大家|同学们|有没有人|朋友们|各位|校友|室友们|姐妹们|兄弟们|评论区|帖子下方|一起|都来|畅所欲言|大胆提|你们)'

PUBLIC_OPINION_PATTERNS=[
    # 征集/收集 + 公共事务 + 问题/意见
    re.compile(OPINION_COLLECT + r'.{0,30}' + OPINION_SUBJECT + r'.{0,30}' + OPINION_WORD),
    re.compile(OPINION_SUBJECT + r'.{0,30}' + OPINION_WORD + r'.{0,24}' + OPINION_COLLECT),
    re.compile(OPINION_SUBJECT + r'.{0,24}' + OPINION_COLLECT + r'.{0,30}' + OPINION_WORD),
    re.compile(OPINION_COLLECT + r'.{0,16}(?:大家|同学们|各位)?.{0,10}'
               r'(?:避雷|吐槽|不满|意见|问题|反馈|投诉|举报|差评).{0,12}' + OPINION_SUBJECT),
    # 大家 + 对/关于 + 公共事务 + 问题/意见/看法
    re.compile(OPINION_ASK + r'.{0,12}(?:对|关于|针对).{0,8}' + OPINION_SUBJECT + r'.{0,24}' + OPINION_WORD),
    # 大家 + 觉得/认为 + 公共事务 + 怎么样/差/慢/贵...
    re.compile(OPINION_ASK + r'.{0,12}(?:觉得|认为|感觉).{0,12}' + OPINION_SUBJECT +
               r'.{0,20}(?:怎么样|如何|好不好|有什么问题|有哪些问题|满意|不满|合理|不合理|'
               r'差|烂|坑|慢|卡|贵|难用|有问题|不行|不好|太差)'),
    # 想听大家评价学校好坏
    re.compile(r'(?:想听|听听|大家).{0,12}(?:认为|觉得|感觉).{0,8}(?:学校|校园)'
               r'.{0,6}(?:比较好|不好|差|烂|不行|不错)'),
    # 想听/聊聊 + 对公共事务的看法
    re.compile(r'(?:想听|听听|聊聊|说说|讨论).{0,12}(?:大家|你们|同学们)?'
               r'(?:对|关于|针对).{0,8}' + OPINION_SUBJECT +
               r'.{0,24}(?:看法|想法|意见|感受|评价|不满|满意|吐槽|问题|怎么看|如何看)'),
    # 大家一起向学校反映/投诉
    re.compile(r'(?:大家|一起|都|咱们|我们).{0,12}(?:向|找|去).{0,6}'
               r'(?:学校|校方|后勤|教务|校长|校领导).{0,12}(?:反映|反馈|投诉|举报|提意见)'),
    # 希望学校改善什么 / 大胆提
    re.compile(r'(?:最希望|希望|期待).{0,10}(?:学校|校园).{0,10}(?:改善|改进|改变|提升)'
               r'.{0,20}(?:什么|哪些|大家|你们|你|大胆提|说说|意见|建议)'),
    re.compile(r'(?:下学期|这学期|今年|明年).{0,10}(?:最希望|希望|期待).{0,10}'
               r'(?:学校|校园).{0,10}(?:改善|改进|改变|提升)'),
    # 公共事务 + 帖子下方/评论区/大家 + 吐槽/提意见
    re.compile(OPINION_SUBJECT + r'.{0,24}(?:帖子下方|评论区|大家).{0,24}(?:吐槽|提意见|反馈|反映)'),
    re.compile(r'(?:帖子下方|评论区|大家).{0,24}' + OPINION_SUBJECT +
               r'.{0,24}(?:吐槽|提意见|反馈|反映)'),
    # 公共事务 + 问题/意见 + 征集/收集/汇总/接龙
    re.compile(OPINION_SUBJECT + r'.{0,20}(?:问题|意见|建议|吐槽|反馈).{0,20}'
               r'(?:征集|收集|汇总|统计|接龙|问卷|调查)'),
    # 给学校提意见/反映问题
    re.compile(r'(?:大家|同学们|一起|咱们|我们).{0,12}(?:给|向).{0,8}'
               r'(?:学校|校方|后勤|教务|校长|校领导).{0,16}(?:提意见|提建议|反映|反馈|投诉|举报)'),
    # 一起投诉/举报学校
    re.compile(r'(?:大家|一起|咱们|我们).{0,8}(?:投诉|举报|反映|反馈).{0,8}'
               r'(?:学校|校方|后勤|教务|校长|校领导)'),
    # 大家知道学校有什么问题
    re.compile(OPINION_ASK + r'.{0,10}' + OPINION_SUBJECT + r'.{0,10}(?:有什么问题|有哪些问题|存在什么问题)'),
    # 把校园网问题打在评论区
    re.compile(r'(?:大家|同学们|各位).{0,12}(?:把|将).{0,8}' + OPINION_SUBJECT +
               r'.{0,20}(?:问题|意见|吐槽|反馈|避雷).{0,12}'
               r'(?:打在|发在|留在|写在|放到|贴在|评论区|帖子下方|留言)'),
    re.compile(r'(?:评论区|帖子下方|留言区).{0,10}(?:说说|聊聊|留下|打出|发出|写下).{0,10}' +
               OPINION_SUBJECT + r'.{0,16}(?:问题|意见|吐槽|反馈|避雷)'),
    # 问题反馈贴、吐槽大会、意见箱
    re.compile(OPINION_SUBJECT + r'.{0,16}(?:问题反馈贴|问题反馈帖|意见反馈贴|意见反馈帖|'
               r'意见箱|问题箱|留言板|反馈墙|吐槽大会|吐槽群|吐槽贴|吐槽帖|吐槽楼|'
               r'避雷贴|避雷帖|集合贴|集合帖|汇总贴|汇总帖|征集贴|征集帖|'
               r'收集贴|收集帖|接龙贴|接龙帖|接龙表)'),
]


# 他校名称：填充号不能提及其他学校（含简称/全称），避免把外校内容搬到本校。
CROSS_SCHOOL_EXTRA=('山财','山东财经','海都','海都学院','烟大','山理','南开大学','内蒙古农业大学','肇庆学院','青大','青农','鲁东','山师','山建','山科','山农','山医','济大','聊大','临大','德院','滨院','潍院','枣院','菏院','山商','山青','山政','山警','山艺','山体','山工艺','齐鲁工大','第一医科','康复大学','西理工','西理','中南林','林科大','西财','川农','川师','重邮','重交','重医','重师','西政','湖大','湖师','湘大','长沙理工','湖科大','南华','吉首','湖南工商','湖南理工','湖南工程','湖南人文','漯医','罗医','漯河医专','漯医专','漯河医学高等专科学校','漯河医学院','罗河医学院')
_CROSS_CACHE={'at':0,'host':'','terms':()}
def _core_name(name):
    s=str(name or '').split('@')[-1]
    return re.sub(r'(校园圈子|校园圈|圈子|校友圈|交流圈|校园论坛|论坛|百事通|万能圈|校园|圈)$','',s).strip()
def _cross_terms():
    now=time.time()
    if now-_CROSS_CACHE['at']<300:return _CROSS_CACHE['host'],_CROSS_CACHE['terms']
    host=''
    terms=set(CROSS_SCHOOL_EXTRA)
    try:
        sid=os.environ.get('HUYOU_SCHOOL','')
        reg=os.environ.get('HUYOU_REGISTRY',(_data_home() + '/registry/registry.sqlite3'))
        con=sqlite3.connect('file:'+reg+'?mode=ro',uri=True,timeout=1)
        try:
            rows=con.execute('select id,name from schools').fetchall()
        finally:
            con.close()
        host=next((str(name or '') for i,name in rows if str(i)==str(sid)),'')
        for i,name in rows:
            if str(i)==str(sid):continue
            c=_core_name(name)
            if len(c)>=4:terms.add(c)
    except Exception:
        pass
    _CROSS_CACHE.update(at=now,host=host,terms=tuple(sorted(terms)))
    return host,tuple(sorted(terms))
def _is_host_alias(term,host):
    if not host:return False
    if term in host or host in term:return True
    if len(term)<=5:
        it=iter(host);return all(ch in it for ch in term)
    return False
# Explicit school aliases must match their intended school, even if it is not in the registry.
SCHOOL_ALIAS_OWNERS = {}
# 官方校名资料核验过的中文简称。避免把有多重含义的短词直接加入。
SCHOOL_ALIAS_OWNERS.update({
    '浙工大':'浙江工业大学','浙科大':'浙江科技大学','杭电':'杭州电子科技大学',
    '浙工贸':'浙江工贸职业技术学院','浙传':'浙江传媒学院','温大':'温州大学',
    '华南师大':'华南师范大学','华中师大':'华中师范大学','湖南师大':'湖南师范大学',
    '浙师大':'浙江师范大学','浙江师大':'浙江师范大学','广外':'广东外语外贸大学',
    '西安科大':'西安科技大学','西安交大':'西安交通大学',
})
SCHOOL_ALIAS_PATTERN = re.compile('|'.join(map(re.escape, sorted(SCHOOL_ALIAS_OWNERS,key=len,reverse=True))))


def school_alias_violations(text,host):
    host=_core_name(host)
    text=str(text or '')
    hits={}
    for m in SCHOOL_ALIAS_PATTERN.finditer(text):
        alias=m.group()
        if host==SCHOOL_ALIAS_OWNERS[alias]:
            continue
        # 两字简称前面同字多半是普通词：二手烟大、油烟大，不是烟大。
        if len(alias)==2 and m.start()>0 and text[m.start()-1]==alias[0]:
            continue
        # “烟大”还会出现在“二手烟大/油烟大/抽烟大”里，这些不是烟台大学。
        if alias=='上交' and re.match(r'(?:给|作业|材料|报告|资料|手机|文件|申请|表格|试卷|论文|证件|学校|老师)',text[m.end():]):
            continue  # “上交作业”等用作动词
        if alias=='烟大':
            prefix=text[max(0,m.start()-2):m.start()+1]
            if any(prefix.endswith(x) for x in ('二手烟','油烟','抽烟','吸烟','香烟','烤烟','旱烟','水烟','电子烟')):
                continue
        hits[alias]=SCHOOL_ALIAS_OWNERS[alias]
    return hits


def _target_school_for_alias(con,circle,text):
    if SCHOOL_ALIAS_PATTERN.search(text):
        import material_store
        return material_store.school_name(con,circle) or None
    return None


_CAMPUS_ALIAS_CONTEXT = re.compile(
    r'(?:^|(?:觉得|问问|请问|听说|在|去|参观)\s*)([\u4e00-\u9fff]院|上大|广大)'
    r'\s*(?:的\s*)?(?:(?:最\s*(?:具|有)?\s*(?:代表性|标志性)\s*(?:的\s*)?)?(?:建筑(?:物)?|校门|校训|地标)|(?:主|东|西|南|北)校区)'
)
_ORDINARY_COLLEGE_WORDS = frozenset(('学院','本院','我院','该院','各院','全院','分院','医院','影院','法院','剧院','庭院','大院','书院'))

def unresolved_campus_alias(text):
    for m in _CAMPUS_ALIAS_CONTEXT.finditer(text):
        alias=m.group(1)
        if alias not in _ORDINARY_COLLEGE_WORDS and alias not in SCHOOL_ALIAS_OWNERS:
            return '涉及未确认的高校简称与校园信息：'+alias
    return ''


def cross_school_reason(text, host=None):
    text=str(text or '')
    if not text:return ''
    unresolved=unresolved_campus_alias(text)
    if unresolved:return unresolved
    default_host,terms=_cross_terms()
    host=default_host if host is None else host
    violations=school_alias_violations(text,host)
    for alias,school in violations.items():
        return '外校简称：'+alias+'（'+school+'），只能在对应学校的圈子发布'
    for term in terms:
        if term and term not in SCHOOL_ALIAS_OWNERS and term in text and not _is_host_alias(term,host):
            return '涉及其他学校名称：'+term
    return ''


# 地名需要结合本地生活语境判定，单纯旅游或讨论路线不命中。
_CITY_NAMES = tuple("北京 上海 天津 重庆 无锡 西安 苏州 南京 杭州 宁波 广州 深圳 成都 武汉 长沙 郑州 济南 青岛 烟台 潍坊 日照 淄博 临沂 济宁 泰安 德州 滨州 聊城 菏泽 枣庄 威海 长春 沈阳 大连 哈尔滨 合肥 南昌 上饶 南宁 桂林 福州 厦门 泉州 昆明 贵阳 兰州 银川 西宁 呼和浩特 乌鲁木齐 太原 石家庄 保定 秦皇岛 荆州 淮安 淮阴 周口 宝鸡 咸阳 延安 榆林 安康 商洛 汉中 渭南 铜川 徐州 常州 南通 扬州 盐城 镇江 泰州 宿迁 连云港 襄阳 宜昌 洛阳 开封 南阳 珠海 佛山 东莞 惠州 中山 汕头 湛江 珠海".split())
_CITY_ALTERNATIVES = '|'.join(sorted(set(_CITY_NAMES), key=len, reverse=True))
_CITY_AS_HOME = re.compile(
    r'(?P<addressed>'+_CITY_ALTERNATIVES+r')(?:市)?[，、：,： ]{0,2}你.{0,18}(?:我|我们)'
    r'|(?:我|我们|本人|自从|来|到了|搬到|在)(?:现在|这几天|已经|一直|平时|就)?(?:在|到|来)?'
    r'(?P<living>'+_CITY_ALTERNATIVES+r')(?:市)?(?:上学|读书|念书|住|生活|待|吃了|吃饭|上课|念大学|.{0,8}不习惯)'
    r'|(?P<campus>'+_CITY_ALTERNATIVES+r')(?:市)?(?:这边|这里|这儿|本地).{0,12}(?:上课|上学|宿舍|食堂|我们学校|校区|日常|生活)')
_TRAVEL_CONTEXT = re.compile(r'旅游|出差|旅行|转机|景点|旅游攻略')


def school_city(name):
    name = _core_name(name)
    aliases = {}
    for alias, city in aliases.items():
        if alias in name:return city
    return next((city for city in _CITY_NAMES if name.startswith(city)), '')


def cross_city_reason(text, host):
    city = school_city(host)
    for match in _CITY_AS_HOME.finditer(text or ''):
        mentioned = next(value for value in match.groupdict().values() if value)
        if mentioned == city:
            continue
        if not match.group('addressed') and _TRAVEL_CONTEXT.search(text):
            continue
        if not city:
            return '地理错位：文中以'+mentioned+'为本地，目标圈子所在城市未核实'
        return '地理错位：文中以'+mentioned+'为本地，目标圈子在'+city
    return ''


# 涉校负面舆论（最高优先级硬拦）：凡吐槽学校基础设施（交通/食堂/宿舍/水电/网络/门禁）、教学质量、管理水平、收费，不论措辞多委婉一律拦截。
CAMPUS_VENT_STRONG=re.compile(r'不便|不方便|难走|太差|很差|差劲|糟糕|拉胯|烂|离谱|吐槽|抱怨|太慢|很慢|太卡|很卡|太挤|很挤|太脏|很脏|太乱|很乱|难吃|又贵|太贵|贵死|涨价|乱收费|坑人|黑心|没热水|没有热水|不让放|不合理|敷衍|糊弄|乱搞|不管|没人管|学校不管|不作为|形式主义|官僚|强制|逼着|剥削|压迫|人文关怀|寒心|倒闭|烦死了|气死了|无语|真绝|一言难尽|活着好累|压死骆驼|饥寒交迫|最后一根稻草|想死|抑郁|包办婚姻|皇位|男女平等|歧视')
CAMPUS_VENT_SCENE=re.compile(r'学校|学院|校方|校园|交通|出行|通勤|校车|班车|路况|道路|校门|门禁|宿舍|寝室|宿舍楼|食堂|餐厅|饭堂|水电|停水|停电|断电|限电|断网|网络|校园网|WiFi|wifi|热水|空调|暖气|供暖|楼道|澡堂|浴池|电梯|教学|教务|选课|排课|管理|制度|后勤|辅导员|校领导|宿管|保安|军训|体测|查寝|住宿费|学费|书费|教材费|补考费|重修费|水费|电费|网费|收费|物价|超市|快递|外卖|奖学金|助学金|生活费')
CAMPUS_VENT_PHRASES=('活着好累','压死骆驼','饥寒交迫','最后一根稻草','资本的剥削','人文关怀','寒心','交通不便','出行不便','管理混乱','收费不合理','教学质量差','后勤太差')
def campus_vent_reason(text):
    text=str(text or '')
    if not text:return ''
    if any(p in text for p in CAMPUS_VENT_PHRASES):
        return '涉校负面舆论（红线硬拦）：禁止发布吐槽学校基础设施、教学质量、管理水平或收费的内容'
    if not CAMPUS_VENT_SCENE.search(text):return ''
    if CAMPUS_VENT_STRONG.search(text):
        return '涉校负面舆论（红线硬拦）：禁止发布吐槽学校基础设施、教学质量、管理水平或收费的内容'
    return ''

COURSE_OPINION_BAIT=re.compile(
    r'(?:最讨厌|最烦|最恨|最恶|最该取消|最应该取消|应该取消|最没用|最垃圾|最水).{0,8}(?:什么|哪门|哪个|的)?(?:课|课程|学科|专业)'
    r'|(?:课|课程|学科|专业).{0,6}(?:最讨厌|最该取消|最应该取消|应该取消|最没用|最垃圾)'
    r'|一人说一个.{0,8}(?:取消|讨厌|最水|最没用).{0,6}(?:课|课程)'
)

def public_opinion_reason(text):
    if COURSE_OPINION_BAIT.search(text or ''):
        return '舆论风险：禁止发布诱导抨击或取消课程/学科的话题'
    """征集/收集校园公共事务意见；个人送礼、购物、关系和活动征集放行。"""
    text=str(text or '')
    for rx in PUBLIC_OPINION_PATTERNS:
        if rx.search(text):
            return '征集校园公共意见类内容：填充号不能征集、收集或发起学校/校园网/后勤/食堂/宿舍/教务等公共事务的问题、意见或吐槽'
    return ''

# 作息时间：睡眠/室友吵闹类只在 23:00 后发；起床/刚醒类只在 06:30 后发。
SLEEP_NOW=re.compile(
    r'(?:这个点|现在|今晚|刚刚|刚才|这都).{0,20}(?:室友|舍友|寝室|宿舍).{0,30}(?:吵|翻身|打呼|呼噜|磨牙|说梦话|声音|动静).{0,20}(?:睡不着|睡不了|没法睡)'
    r'|(?:打呼|呼噜|翻身|翻床).{0,24}(?:被吵醒|吵醒我|吵醒|睡不着|睡不了|没法睡)'
    r'|(?:室友|舍友).{0,20}(?:翻身|翻床).{0,20}(?:特别响|很响|响|吵).{0,20}(?:睡不着|清醒)'
    r'|(?:想|要|准备)(?:去|马上|就|赶紧|准备|开始)?睡(?:个)?觉'
    r'|(?:现在|今晚|这个点|这都).{0,8}(?:睡不着|失眠|还没睡|没睡着|睡意)'
    r'|(?:准备|打算|要|该|去|马上|关灯|熄灯)(?:去|回|好好|赶紧|准备|开始)?(?:睡觉|睡了|睡)'
    r'|(?:^|[。！？!?，,\s])晚安(?:各位|大家|世界|啦)?(?:[。！？!?，,\s]|$)'
    r'|(?:今晚|现在).{0,6}(?:熬夜|通宵|修仙)')
HABITUAL=re.compile(r'每次|每天|经常|总是|已经好几天|有时候|半夜|凌晨')
PRESENT=re.compile(r'这个点|现在|今晚|刚刚|刚才|这都')
WAKE_NOW=re.compile(
    r'(?:刚|今天|现在|这么早|一大早).{0,6}(?:醒|起床|起来|爬起来)'
    r'|(?:被|闹钟).{0,6}(?:吵醒|叫醒)'
    r'|(?:^|[。！？!?，,\s])(?:早上好|早安)(?:[。！？!?，,\s]|$)')
SLEEP_START=23*60
WAKE_START=6*60+30

def _next_at(now,hour,minute):
    lt=time.localtime(now)
    target=time.mktime((lt.tm_year,lt.tm_mon,lt.tm_mday,hour,minute,0,0,0,-1))
    if target<=now:target+=86400
    return int(target)


# 只认「回顾刚过去的周末」这种句式；「下周末」「周末愉快」「周末打算」不算。
WEEKEND_RECAP=re.compile(
    r'周末.{0,10}(?:有(?:发生|什么|没有|啥)|过得|怎么过|去哪|'
    r'干了(?:什么|啥)|做了(?:什么|啥)|发生(?:了)?(?:什么|啥))')

def time_reason(text, now=None):
    """按发布时刻检查作息类内容；返回拦截原因，否则空串。"""
    text=str(text or '')
    now=int(time.time() if now is None else now)
    lt=time.localtime(now);minutes=lt.tm_hour*60+lt.tm_min
    issue=date_mismatch(text,now)
    if issue:return issue
    if SLEEP_NOW.search(text):
        if minutes>=SLEEP_START or minutes<WAKE_START:return ''
        if not (HABITUAL.search(text) and not PRESENT.search(text)):
            return '时间错位：现在还不是睡觉时间，睡眠/室友吵闹类内容只能在 23:00 后发'
    if WAKE_NOW.search(text) and minutes<WAKE_START:
        return '时间错位：起床/刚醒类内容只能在 06:30 后发'
    if WEEKEND_RECAP.search(text):
        # 周六日、周一、周二回顾刚过去的周末合理；周三到周五说不通。
        wd=lt.tm_wday
        if wd in (2,3,4):
            return '时间错位：今天是周%s，内容在回顾周末，只能周六日或周一二发'%'一二三四五六日'[wd]
    return ''

def time_hold_until(text, now=None):
    """命中作息规则时，返回该素材/帖子下一次允许发布的时间戳；否则 0。"""
    text=str(text or '')
    now=int(time.time() if now is None else now)
    lt=time.localtime(now);minutes=lt.tm_hour*60+lt.tm_min
    if SLEEP_NOW.search(text):
        if minutes>=SLEEP_START or minutes<WAKE_START:return 0
        if not (HABITUAL.search(text) and not PRESENT.search(text)):
            return _next_at(now,23,0)
    if WAKE_NOW.search(text) and minutes<WAKE_START:
        return _next_at(now,6,30)
    return 0


# 大半夜/半夜 23:30 后；凌晨 00:00–06:30；早上/起床 06:30 后。
LATE_WORD=re.compile(r'大半夜|半夜')
DAWN_WORD=re.compile(r'凌晨')
MORNING_WORD=re.compile(r'早上|早安|起床|刚醒')
PAST_TIME=re.compile(r'昨天|昨晚|前天|前几天|上次|之前|去年|当时|那时候|记得|回忆|曾经')

_CLOCK_COLON=re.compile(r'(?<!\d)(\d{1,2})\s*[:：]\s*(\d{2})(?!\d)')
_CLOCK_DIAN=re.compile(r'(?<!\d)(\d{1,2})\s*点\s*(半|\d{1,2})?')
_CLOCK_CN=re.compile(r'(?<!\d)(十[一二]?|[一二两三四五六七八九]|二十[一二三四])\s*点\s*(半|\d{1,2})?')
_CLOCK_HOUR_PREFIX=re.compile(r'(?:快|都|已经|现在|这个点|这么晚|凌晨|半夜|夜里)\s*(\d{1,2}|十[一二]?|[一二两三四五六七八九]|二十[一二三四])\s*点\s*(半|\d{1,2}|多|了)?')
_CLOCK_HOUR_SUFFIX=re.compile(r'(?<!\d)(\d{1,2}|十[一二]?|[一二两三四五六七八九]|二十[一二三四])\s*点\s*(多|了)')
_CN_NUM={'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,
         '十':10,'十一':11,'十二':12,'二十':20,'二十一':21,'二十二':22,'二十三':23}

def _clock_minutes(text):
    values=[]
    for m in _CLOCK_COLON.finditer(text):
        h=int(m.group(1));mi=int(m.group(2))
        if 10<=h<=12:h+=12
        if 0<=mi<60:values.append((h*60+mi,m.group(0)))
    for rx in (_CLOCK_DIAN,_CLOCK_CN):
        for m in rx.finditer(text):
            raw_h=m.group(1);raw_m=m.group(2) or ''
            if not raw_m:continue
            h=int(raw_h) if raw_h.isdigit() else _CN_NUM.get(raw_h)
            if h is None:continue
            mi=30 if raw_m=='半' else int(raw_m)
            if not 0<=mi<60:continue
            if 10<=h<=12:h+=12
            values.append((h*60+mi,m.group(0)))
    return values

def _late_hour_reason(text, now):
    text=str(text or '')
    now=int(time.time() if now is None else now)
    lt=time.localtime(now);current=lt.tm_hour*60+lt.tm_min
    for rx in (_CLOCK_HOUR_PREFIX,_CLOCK_HOUR_SUFFIX):
        for m in rx.finditer(text):
            raw_h=m.group(1);raw_m=m.group(2) or ''
            h=int(raw_h) if raw_h.isdigit() else _CN_NUM.get(raw_h)
            if h is None:continue
            if h==12:h=0
            if not (0<=h<=6 or 22<=h<=23):continue
            mi=30 if raw_m=='半' else int(raw_m) if raw_m.isdigit() else 0
            target=h*60+mi
            if h<=6 and current>=18*60:target+=1440
            if current<target-10:
                return '时间错位：正文写“%s”，实际发布时间早于该时间' % m.group(0)
    return ''

def _late_clock_reason(text, now=None):
    text=str(text or '')
    if not text:return ''
    now=int(time.time() if now is None else now)
    lt=time.localtime(now);current=lt.tm_hour*60+lt.tm_min
    for target,raw in _clock_minutes(text):
        if 22*60<=target<24*60 and current<target-10:
            return '时间错位：正文写“%s”，实际发布时间早于该时间' % raw
    return _late_hour_reason(text,now)

def late_time_reason(text, now=None):
    """时间词和实际发布时间不一致时拦截；明确过去回忆的放行。"""
    text=str(text or '')
    if not text:return ''
    now=int(time.time() if now is None else now)
    lt=time.localtime(now);minute=lt.tm_hour*60+lt.tm_min
    weekday = re.search(
        r'^\s*(?:今天(?:是)?\s*)?(?:周|星期|礼拜)([一二三四五六日天])'
        r'(?:\s*(?:了|的)?\s*(?:[，,：:\s]*(?:无心|无事|没事|好无聊|太无聊|闲着|闲得|闲来|摸鱼|不想学习|打卡|现在|今天))'
        r'|(?<=今天))', text)
    explicit = re.search(r'今天\s*(?:是)?\s*(?:周|星期|礼拜)([一二三四五六日天])', text)
    claimed = explicit or weekday
    if claimed and '一二三四五六日'.index(claimed[1].replace('天','日')) != time.gmtime(now+8*3600).tm_wday:
        return '时间错位：正文描述的星期与北京时间实际发布日不一致'
    if PAST_TIME.search(text):return ''
    if LATE_WORD.search(text) and not (minute>=23*60+30 or minute<6*60+30):
        return '时间错位：内容写“大半夜/半夜”，实际发布时间不在 23:30 后'
    if DAWN_WORD.search(text) and not (0<=minute<6*60+30):
        return '时间错位：内容写“凌晨”，实际发布时间不在 00:00–06:30'
    return _late_clock_reason(text,now)

def publish_reason(con,circle,value,at):
    """发布/排期前统一审核：内容合规 + 实际发布时间。返回第一条原因。"""
    _v=value if isinstance(value,dict) else {}
    _trusted=(_v.get('source_type')=='local_channel' and str(_v.get('source_circle_id') or '')==str(circle))
    result=assess(con,circle,value,now=at,trusted_local=_trusted)
    if result.get('blocked'):return result.get('reason') or ''
    text=str((value or {}).get('content') if isinstance(value,dict) else (value or ''))
    return time_reason(text,at) or late_time_reason(text,at)

# 新生季：入学前/报到这段时间才成立的问题，只在 8-10 月允许。
FRESHMAN=re.compile(
    r'(?:新生|大一新生|准大一|(?<![科保])研0|研一新生|研究生新生).{0,16}(?:报到|入学|开学|军训|宿舍|住宿|分班|录取|通知书|迎新|迷路|找不到|怎么走|要带|准备|求问|请教|答疑|群|地图)'
    r'|(?:报到|入学|迎新|新生季|录取通知书|军训).{0,16}(?:新生|大一|准大一|学校|校园|宿舍|流程|需要|准备|注意|迷路|找不到)'
    r'|(?:刚|第一次)(?:来|到).{0,10}(?:学校|校园).{0,10}(?:迷路|找不到|怎么走|不熟悉)'
    r'|(?:学校|校园).{0,10}(?:迷路|找不到路|怎么走).{0,10}(?:新生|大一|第一次|刚来)'
    r'|(?:咱|我们|咱们)?学校.{0,6}(?:住宿|宿舍)(?:条件|环境|情况).{0,8}(?:怎么样|如何|好不好|咋样)'
    r'|(?:住宿|宿舍)(?:条件|环境).{0,10}(?:怎么样|如何|好不好|咋样)'
    r'|(?:新生|大一新生|准大一).{0,12}(?:住|宿舍|寝室).{0,6}(?:几人间|四人间|六人间|八人间)'
    r'|竞选班委|班委竞选|竞选班长|竞选团支书|竞选学委|竞选班干部|班干部竞选'
    r'|(?:目前|现在|已经|刚|正在).{0,6}(?:军训|教官|班委|班长|团支书|学委).{0,6}(?:负责人|竞选|任职|当|选|中)'
    r'|军训|选几号床|几号床(?:好|合适|舒服|推荐|怎么选)|选床位|床位怎么选|选宿舍|宿舍怎么选|怎么选宿舍|'
    r'新生报到|入学清单|开学带什么|新生要带什么|迎新'
    r'|新生季|迎新季|入学季')
FRESHMAN_PAST=re.compile(r'去年|前年|当时|那时候|记得|回忆|结束了|参加过|去过|的时候|那年|之前|往年|以前|曾经|军训过|军训结束|军训已经(?:结束|过去|完了)|军训回忆|怀念军训|军训期间|军训那会|军训前|军训后|军训的时候|去年军训|当时军训|不参加.{0,6}竞选|没参加.{0,6}竞选|没竞选|不竞选|不想竞选|放弃竞选')

def _term_start_window(now=None):
    return _bj_month(now) in (8,9,10)


def out_of_season_freshman(text, now=None, source_type=None):
    if str(source_type or '') in CALENDAR_LOCAL_EXEMPT:return False
    return not _term_start_window(now) and bool(re.search(r'新生(?!儿|代|物|命|长)', str(text or '')))


def freshman_reason(text, now=None, source_type=None):
    """非迎新窗口拦截依赖新生报到时间的内容。"""
    text=str(text or '')
    if str(source_type or '') in CALENDAR_LOCAL_EXEMPT:return ''
    if _term_start_window(now):return ''
    if not FRESHMAN.search(text):return ''
    if FRESHMAN_PAST.search(text):return ''
    return '时间错位：这是新生季（8–10 月）的内容，当前不是新生季'

# 开学季：开学后算成绩/绩点、开学第一周、我要开学、新学期准备等，
# 只在 1-3 月（春季开学）和 8-10 月（秋季开学）成立；其他月份属于时间错位。
TERM_START=re.compile(
    r'开学后.{0,24}(?:会|要|将|打算|准备|什么时候|多久|怎么|是否|会不会|有没有|高多少|低多少|重新|开始|算|计算|成绩|绩点|考试|补考|选课|课表|教材|班委|班会|返校|报到)'
    r'|(?:我要|想|快|要|马上|即将|还有.{0,4}天).{0,4}开学'
    r'|新学期.{0,20}(?:开始|开学|打算|计划|准备|目标|课表|教材|选课|绩点|成绩)'
    r'|开学第一周|开学第一天|开学第一课|开学季|开学典礼|开学报到|开学返校'
    r'|(?:刚|才|现在|这两天)开学|开学(?:第[一二三四五六七八九十0-9]+周|.{0,12}(?:要带|得带|需要|准备|办卡|带.{0,7}够|考英语))'
    r'|(?:现在|今天|提前|来早了).{0,14}(?:宿舍楼|寝室楼).{0,8}(?:能进|让进|开放).{0,16}(?:来早|报到|返校)'
    r'|(?:提前|来早了).{0,8}(?:宿舍楼|寝室楼).{0,8}(?:能进|让进|开放)'
    r'|开学.{0,10}(?:成绩|绩点|考试|补考|选课|课表|教材|班委|班会|报到)'
    r'|(?:这|本|下)学期.{0,10}(?:开学|开始|新)')
TERM_START_PAST=re.compile(
    r'去年|前年|上学期|上个学期|当时|那时候|记得|回忆|往年|以前|曾经|之前|'
    r'开学的时候|开学那会|开学以来|已经开学|开学后.{0,8}(?:就|已经|一直|再也没|没再)|'
    r'大一(?:刚)?开学|大二(?:刚)?开学|大三(?:刚)?开学|大四(?:刚)?开学|'
    r'从(?:刚)?开学.{0,12}(?:就|已经|一直|开始)|开学第一周.{0,6}(?:就|已经|一直|开始)|开学到现在|这学期开学.{0,6}(?:以来|开始|就)')

def term_start_reason(text, now=None, source_type=None):
    """按春秋两季开学窗口检查。"""
    text=str(text or '')
    issue=_term_month_reason(re.sub(r'\s+','',text),now)
    if issue:return issue
    if _bj_month(now) in (2,3,8,9):return ''
    # 历史叙述只能豁免自身语句，不能放过后面的当期报到问题。
    for clause in re.split(r'[。！？；;\n]+',text):
        if TERM_START.search(clause) and not TERM_START_PAST.search(clause):
            return '时间错位：这是开学季（2–3、8–10 月）的内容'
    return ''

EXAM_SOON=re.compile(
    r'(?:明天|后天|下周|下周一|下周二|下周三|下周四|下周五|下周末|下个星期)'
    r'.{0,16}(?:考试|裸考|四六级|四级|六级|期末|补考|重修|机考|笔试)')

def exam_soon_reason(text, now=None):
    """填充号不能核实学校考试安排，相对时间 + 考试类内容一律不发。"""
    if EXAM_SOON.search(str(text or '')):
        return '时间错位：内容在说明天/后天/下周的考试安排，填充号无法核实'
    return ''


# 吃瓜/爆料类：不搬。这类内容对圈子没有价值，还容易惹事。
GOSSIP=re.compile(
    r'吃瓜|大瓜|惊天大瓜|爆料|塌房|瓜田|瓜条|吃个瓜|坐等听众|扣1.*爆料|避雷.*瓜')

# 过时事件：出现具体年份或「去年/前年」的，基本是旧事重提。
DATED=re.compile(r'20(?:1\d|2[0-5])\s*年|去年|前年|上个月')

# 只匹配活动本身，不匹配单纯提到「红包」（有人是在吐槽）。
PRIZE=re.compile(
    r'有奖问答|有奖(?!学金)|抽奖|开奖|兑奖|领奖|中奖|集赞'
    r'|抽\s*[一二三四五六七八九1-9]\s*[个位名人]|评论区\s*抽|抽人送|点赞\s*抽|抽奖送|转发\s*抽'
    r'|有奖征集|评论有奖|转发有奖|点赞有奖|关注有奖|参与有奖|获奖名单|领取奖品|评论抽'
    r'|(?:抽|送|发|领|拿)\s*(?:奖品|大奖)')
# 具体日期：X月X日 / X.X号 / 「8号才结束」这类，过了就废，不能当常态内容发。
DATEMD=re.compile(r'(?<!\d)\d{1,2}\s*月\s*\d{1,2}\s*[日号]|(?<!\d)\d{1,2}[.．]\d{1,2}\s*[日号]')
DATECN=re.compile(r'[一二三四五六七八九十]{1,3}\s*月\s*[一二三四五六七八九十\d]{1,3}\s*[日号]')
DATEEVT=re.compile(r'(?<!\d)\d{1,2}\s*[日号]\s*(?:才|就|结课|结束|开始|考完|考试|放假|开学|截止|返校|报名|出成绩|结业)')


# Strip editorial labels from the edges while preserving the post body.
_COLUMN_LABEL = r'(?:(?:今日|每日|有奖|小|本日|当天|每天|每周|本周|每月|本月|圈子|本圈|校园|官方|管理员|互动|趣味|热门)\s*(?:话题|调查|分享|讨论|投票|问答))'
_COLUMN_TAG = r'(?:【{0}】|\[{0}\]|（{0}）|\({0}\)|「{0}」|『{0}』|《{0}》|#{0}#)'.format(r'\s*'+_COLUMN_LABEL+r'\s*')
_COLUMN_SEP = r'[\s:：—–\-|｜·]+'
_COLUMN_HEAD = re.compile(r'^\s*(?:'+_COLUMN_TAG+r'|'+_COLUMN_LABEL+r'(?='+_COLUMN_SEP+r'|$))(?:'+_COLUMN_SEP+r')?')
_COLUMN_TAIL = re.compile(r'(?:'+_COLUMN_SEP+r')?'+_COLUMN_TAG+r'\s*$')

_TOPIC_HASHTAG = re.compile(r'(?<![A-Za-z0-9])[#＃][ \t]*[\u3400-\u9fffA-Za-z][\u3400-\u9fffA-Za-z0-9_]*')
_TOPIC_COLUMN = re.compile(
    r'(?:^|[【\[（(「『《\n]|[。！？；：:])\s*(?:今日|每日|本日|当天|每天|校园|圈子|本圈|官方|管理员|互动|热门|微)\s*(?:微)?话题'
)

def topic_label_reason(text):
    value=str(text or '').strip()
    if _TOPIC_HASHTAG.search(value):
        return '含井号话题标签，填充素材不可发布'
    if _TOPIC_COLUMN.search(value):
        return '含今日、每日或其他栏目式话题，填充素材不可发布'
    return ''

def ambiguous_school_reason(text):
    if '湖工' in str(text or ''):
        return '高校简称「湖工」指代不唯一，无法确认目标学校，填充素材不可发布'
    return ''

def strip_today_title(text):
    value = str(text or '').strip()
    while value:
        clean = _COLUMN_TAIL.sub('', _COLUMN_HEAD.sub('', value, count=1), count=1).strip()
        if clean == value:
            break
        value = clean
    return value


def recommendation_topic(text):
    request = r'(?:求(?:推荐|安利)?|推荐|安利|分享|征集|想看|想听|想找|想追|找|晒|说说|一人.{0,5}(?:说|留|发|分享)|(?:说|留|发)(?:一部|一首|一句|一个|一张))'
    film = r'(?:动漫|动画(?:片)?|番剧|新番|电视剧|剧集|电影|片单|好看的剧)'
    song = r'(?:歌词|歌单|歌曲|音乐|歌(?:吧|呀|啊|吗|呢|[！!？?。】\]]|$))'
    song_context = re.compile(
        r'(?:收藏|存着|存了|一直听|循环|推荐|分享|征集|有没有|有无|找|求).{0,10}(?:歌曲|歌单|歌词|歌(?!喉|手|声|唱|舞|剧|曲|词|单))'
        r'|(?:歌曲|歌单|歌词|(?<!听)歌(?!喉|手|声|唱|舞|剧|曲|词|单)).{0,10}(?:收藏|推荐|分享|征集|top1|第一|循环)'
        r'|(?:歌荒|歌穷|缺歌|求歌|推歌|听什么歌|一人一首|一人来一首|一人留一首|情歌接龙|歌词接龙|歌词楼)')
    if re.search(r'默写.{0,16}(?:单词|词汇)|(?:接龙|接个龙).{0,12}(?:单词|词汇)|(?:单词|词汇).{0,12}接龙', text):
        return '单词接龙互动'
    if re.search(request + r'[^，,。！？!?；;]{0,16}' + film + r'|看什么(?:番|剧|电影)|(?:动漫|动画片|番剧|电视剧|电影)(?:呢|吗|呀|啊)?[，, ]{0,2}(?:推荐|有推荐|求推荐|推荐一下)', text):
        return '影视动漫推荐互动'
    if song_context.search(text) or re.search(r'(?:蹲蹲?|求|征集|分享|推荐|说说|留).{0,18}(?:一句|一段|一首).{0,8}(?:歌词|歌曲|歌(?:[，,。！？!?吧呀啊]|$))', text):
        return '歌曲歌词推荐互动'
    if re.search(request + r'[^，,。！？!?；;]{0,18}' + song + r'|单曲循环|听什么歌|(?:歌曲|歌单|歌词)(?:呢|吗|呀)?[，, ]{0,2}(?:有推荐|求推荐|推荐一下)', text):
        return '歌曲歌词推荐互动'
    if re.search(request + r'[^，,。！？!?；;]{0,25}(?:一句[^，,。！？!?；;]{0,15}(?:话|台词|文案)|句子|语录)|(?:分享|说说|留下一句)[^，,。！？!?；;]{0,22}(?:支撑|陪伴|撑过)[^，,。！？!?；;]{0,18}(?:一句话|句子|的话)', text):
        return '分享句子互动'
    if re.search(r'(?:晒|想看|看看|分享|发一张)[^，,。！？!?；;]{0,16}(?:小猫|小狗|猫猫|狗狗|猫咪|狗子|猫狗|狗猫|宠物|毛孩子)', text):
        return '晒宠物互动'
    return ''
def editorial_voice_reason(text):
    campus = re.search(r'学校|校内|校区|校园|校方|学院', text)
    provision = re.search(
        r'(?:开|增设|新增|引进|入驻|添|建|设)(?:[^。！？!?；;\n]{0,14})'
        r'(?:店|网吧|商铺|设施|场馆|服务点|食堂|窗口|品牌|咖啡馆|超市|便利店|奶茶|外卖柜)'
        r'|(?:店|网吧|商铺|设施|场馆|食堂|超市|品牌).{0,10}(?:入驻|开进|开到)', text)
    solicits = re.search(
        r'(?:大家|你们|同学们|各位).{0,12}(?:希望|想要|想开|想加|想选|会选|最想|觉得|建议)'
        r'|(?:大家|你们|同学们|各位).{0,12}(?:希望|最想|想要|会选|建议).{0,8}(?:什么|哪家|哪种|哪个)'
        r'|(?:征集|投票|留言|评论区).{0,12}(?:意见|建议|想法|选|店|开|设施)'
        r'|(?:想|希望|建议|最想|该|适合).{0,10}(?:开|增设|新增|引进|建).{0,10}(?:什么|哪家|哪种|哪个)'
        r'|(?:开|增设|引进).{0,8}(?:什么|哪家|哪种|哪个).{0,8}(?:店|网吧|设施|品牌|场馆)', text)
    conditional_question = re.search(
        r'(?:如果|假如|要是|假设)[^。！？!?；;\n]{0,26}(?:开|增设|新增|引进|入驻|添|建)'
        r'[^。！？!?；;\n]{0,18}(?:店|网吧|商铺|设施|场馆|服务点|食堂|窗口|品牌|咖啡馆|超市|便利店|奶茶|外卖柜)'
        r'[^。！？!?；;\n]{0,20}(?:希望|最想|想要|会选|建议)[^。！？!?；;\n]{0,8}(?:什么|哪家|哪种|哪个)', text)
    if campus and ((provision and solicits) or conditional_question):
        return '校园建设与商业设施征集：填充帖不得征集开店、入驻或增建设施的意愿'
    if re.search(r'(?:留言|评论|意见|建议).{0,14}(?:被|作为|供|会|将).{0,8}(?:参考|采纳|选用|纳入)', text):
        if re.search(r'欢迎|大家|你们|你的|您的|征集|收集|投稿|评论区|学校|本校', text):
            return '官方征集口吻：填充号不得承诺参考或采纳留言'
    if '音乐会' in text and re.search(r'学校|校内|本校|校方|学院|校园|下学期|这学期|征集曲目', text):
        return '校园音乐会题材暂停通过素材发布'
    return ''



# 只针对「指向学校/老师/领导/收费/校园事件」，私人情绪（舍友、恋爱）不在此列。
SCHOOL_HARD=re.compile(
    r'(?:傻逼|傻B|煞笔|脑残|人渣|混蛋|畜生|去死|滚蛋|下贱|无耻|黑心|腐败|贪污|不作为|踢皮球)'
    r'.{0,6}(?:学校|学院|老师|教师|导员|辅导员|班主任|院长|校长|书记|领导|后勤|教务|校方|食堂)'
    r'|(?:学校|学院|老师|教师|导员|辅导员|班主任|院长|校长|书记|领导|后勤|教务|校方)'
    r'.{0,6}(?:傻逼|脑残|人渣|混蛋|黑心|腐败|贪污|去死|不作为)'
    r'|(?:学校|学院|老师|教师|导员|辅导员|院长|校长|书记|领导).{0,4}垃圾(?!桶|袋|分|堆|场|话|食)'
    r'|(?:举报|投诉|曝光|上访|维权|联名|请愿|抗议|罢课)'
    r'.{0,10}(?:学校|学院|老师|教师|导员|辅导员|班主任|院长|校长|书记|领导|后勤|教务|食堂|收费|规定|政策)'
    r'|教育局|教育厅|12345|市长热线|校长信箱|举报信|上热搜'
    r'|党宣|党委|党组织|维稳|封校|封寝|游行|静坐|罢餐|政治任务|上面来检查'
    r'|食物中毒|吃出(?:虫|异物|头发|铁丝|玻璃|塑料)'
    r'|(?:食堂|饭菜|宿舍|寝室).{0,6}(?:老鼠|蟑螂|苍蝇|发霉|变质)'
    r'|甲醛超标|漏电|起火|火灾|跳楼|坠楼|自杀|轻生|割腕|猝死'
    r'|霸凌|校园暴力|性骚扰|猥亵|强奸|偷拍|偷窥|围殴'
    r'|(?:学校|学院|校方|学费|住宿费|教材费|补考费).{0,8}(?:乱收|多收|不退|退费|涨价|太贵)'
    r'|发到网上|发微博|发抖音|找媒体|记者采访|曝光给媒体'
    r'|呼吁.{0,12}(?:校方|学校|领导|老师)|写信给(?:校方|校长|学校)'
    r'|集体(?:反映|投诉|签名|请愿)|联名(?:信|反映)|找(?:校方|学校)反映')



# 拆成 6 组，既能分级拦截，也能在导出表格里标出「为什么被拦」。
SENSITIVE_GROUPS=[
 ('politics','涉政涉稳',re.compile(
    r'党宣|党委|党组织|党支部|政治任务|政治站位|意识形态|维稳|舆情'
    r'|封校|封寝|封楼|静默管理|封控|闭环管理|管控区'
    r'|游行|静坐|示威|拉横幅|堵门|聚众|喊口号|围堵'
    r'|批评.{0,6}(?:学校|校方|领导|政策|规定)|抵制.{0,6}(?:学校|规定)')),
 ('politics','党政团类',re.compile(
    r'入党|入党积极|积极分子|党员|预备党员|正式党员|党组织|党委|党总支|党支部'
    r'|党支部书记|党委书记|党总支书记|党政|党政机关|党政办|党建|党建工作'
    r'|党课|党课学习|党性|党纪|党章|党费|党旗|党徽|党的|党中央|党委会'
    r'|支部大会|组织生活|政治面貌|政治学习|思想政治|发展对象'
    r'|思想汇报|推优入党|三会一课|两个维护|四个意识|四个自信|意识形态'
    r'|政治任务|政治站位|共青团|共青团员|团员|团委|团总支|团支部'
    r'|团组织|团干部|团课|团日|主题团日|青年大学习|智慧团建|入团|团费'
    r'|团旗|团徽|少先队|少先队员|红领巾|两会|政协|党代会|团代会'
    r'|全国人大|人大代表|人大常委会|党的二十大|二十大|学习强国|红色教育'
    r'|红色活动|主题教育|主题党日|组织生活会|民主生活会|民主评议')),
 ('group','群体事件',re.compile(
    r'联名|签名请愿|集体(?:反映|投诉|签名|请愿|维权|请假|罢课|抗议)'
    r'|维权群|投诉群|拉.{0,4}群.{0,6}(?:维权|投诉|反映)|罢课|罢餐|静坐请愿')),
 ('escalate','升级举报动作',re.compile(
    r'教育局|教育厅|12345|市长热线|校长信箱|举报信|信访|上访|巡视组'
    r'|纪委|发微博|发抖音|发小红书|发B站|上热搜|买热搜|找媒体|记者采访|曝光给媒体')),
 ('campus','校园舆情',re.compile(
    r'(?:傻逼|傻B|煞笔|脑残|人渣|混蛋|畜生|去死|滚蛋|下贱|无耻|黑心|腐败|贪污|不作为|踢皮球|官僚)'
    r'.{0,8}(?:学校|学院|老师|教师|导员|辅导员|班主任|院长|校长|书记|领导|后勤|教务|校方|食堂|宿舍)'
    r'|(?:学校|学院|老师|教师|导员|辅导员|班主任|院长|校长|书记|领导|后勤|教务|校方|食堂|宿舍)'
    r'.{0,8}(?:傻逼|脑残|人渣|混蛋|黑心|腐败|贪污|去死|不作为|太差|真差|离谱|恶心)'
    r'|(?:学校|学院|老师|教师|导员|辅导员|院长|校长|书记|领导).{0,4}垃圾(?!桶|袋|分|堆|场|话|食)'
    r'|(?:举报|投诉|曝光|上访|维权|联名|请愿|抗议|罢课|吐槽)'
    r'.{0,12}(?:学校|学院|老师|教师|导员|辅导员|班主任|院长|校长|书记|领导|后勤|教务|食堂|收费|规定|政策)'
    r'|食物中毒|吃出(?:虫|异物|头发|铁丝|玻璃|塑料|指甲)'
    r'|(?:食堂|饭菜|宿舍|寝室|超市).{0,8}(?:老鼠|蟑螂|苍蝇|发霉|变质|过期|馊)'
    r'|甲醛|漏电|起火|火灾|跳楼|坠楼|自杀|轻生|割腕|猝死|死亡|身亡'
    r'|霸凌|欺凌|校园暴力|性骚扰|猥亵|强奸|偷拍|偷窥|围殴|(?:打架|斗殴)(?!玩耍|闹着玩|嬉闹)'
    r'|(?:学校|学院|校方|学费|住宿费|教材费|补考费|书本费).{0,10}(?:乱收|多收|不退|退费|涨价|太贵|收钱)'
    r'|发到网上|找媒体|曝光给媒体'
    r'|呼吁.{0,12}(?:校方|校领导|学校领导|领导|老师)|写信给(?:校方|校长|学校)'
    r'|找(?:校方|学校|领导)反映')),
 ('epidemic','疫政医疗',re.compile(
    r'疫苗|核酸|疫情|健康码|行程码|方舱|抗原|阳性|隔离(?!霜|乳|膜|妆前|防晒|产品|类|带)|防控|停课|线上上课')),
 ('conflict','拉踩对立',re.compile(
    r'地域黑|地域歧视|野鸡大学|学校排名|大学排名|排名榜|专科不如本科|专升本歧视'
    r'|招生.{0,6}(?:拉踩|歧视|黑幕|gua|骗)|民族问题|宗教活动|清真'
    r'|男女对立|性别对立|彩礼|重男轻女'
    r'|(?:要|开始|搞|挑起|引发|又来).{0,8}(?:南北|地域)对立'
    r'|(?:南方|北方|外地|本地|南边|北边)(?:人|舍友|室友|同学).{0,10}(?:都|就是|天生|果然).{0,8}(?:没素质|素质差|不讲理|自私|没教养|不配|低人一等)'
    r'|(?:南方|北方)(?:人|舍友|室友|同学).{0,90}(?:没素质|不考虑别人|不考虑还在睡觉|吵得|噪音非常大).{0,30}(?:南方|北方)人(?:就|可)不会')),
 ('academic','学术不端',re.compile(
    r'代考|替考|代写论文|论文代写|代发论文|买卖答案|卖答案|作弊神器|包过'
    r'|考试作弊|作弊被抓|作弊被查|作弊处分|取消期末成绩|期末成绩取消|成绩作废'
    r'|小抄|夹带|带小抄|抄答案|缩印答案'
    r'|查重.{0,6}(?:降重服务|代降)|挂科.{0,4}(?:找人|代)')),
 ('illegal','涉法涉警',re.compile(
    r'报警|立案|拘留|行拘|刑拘|派出所|警察来|辅导员不管|校方不管'
    r'|校园贷|裸贷|高利贷|赌博|赌球|网贷催收')),
 ('campus','宿舍卫浴',re.compile(
    r'(?:在|去)(?:宿舍|寝室|公寓)(?:里|内|中)?(?:的)?[^。！？\n]{0,6}(?:洗澡|淋浴|上厕所|上大号|上小号|蹲坑)'
    r'|(?:宿舍|寝室|公寓)(?:里|内|中)(?:洗澡|淋浴|上厕所|上大号|上小号|蹲坑)'
    r'|(?:宿舍|寝室|公寓)(?:楼)?(?:的|里|内)?[^。！？\n]{0,6}(?:厕所|卫生间|洗手间|马桶|蹲坑|蹲位|浴室|淋浴|独立卫浴|独卫|卫浴|隔间|热水器|花洒|澡堂)'
    r'|(?:宿舍|寝室|公寓)[^。！？\n]{0,15}(?:独立卫浴|独卫|卫浴)')),
 ('campus','侮辱攻击',re.compile(
    r'傻逼|傻B|煞笔|脑残|人渣|畜生|贱人|婊子|狗东西|去死|滚蛋|下贱|智障|低能|神经病'
    r'|(?:破|烂|垃圾|坑爹)(?:学校|宿舍|食堂|设施|教学楼|图书馆|操场|厕所|澡堂)'
    r'|(?:吐槽|骂|喷|辱骂|侮辱).{0,6}(?:学校|校方|领导|校长|书记|老师|辅导员)'
    r'|(?:学校|校方|领导|校长|书记|老师|辅导员).{0,6}(?:真垃圾|太垃圾|烂透了|不要脸|缺德)')),
 ('campus','辱骂室友同学',re.compile(
    r'(?:室友|舍友|宿友|同宿舍|同学|室友们|舍友们).{0,8}'
    r'(?:傻逼|傻B|煞笔|脑残|人渣|畜生|贱人|婊子|狗东西|废物|去死|滚蛋|下贱|无耻|变态|神经病|智障|低能|恶心玩意)'
    r'|(?:傻逼|煞笔|脑残|人渣|畜生|贱人|婊子|狗东西|废物|神经病|智障|低能).{0,8}'
    r'(?:室友|舍友|宿友|同宿舍|同学)'
    r'|(?:造谣|污蔑|诽谤|编排|传谣|散布谣言).{0,10}(?:室友|舍友|宿友|同学)'
    r'|(?:室友|舍友|宿友|同学).{0,10}(?:造谣|污蔑|诽谤|编排|传谣)')),
 ('campus','质问管理/骂领导',re.compile(
    r'(?:领导|校领导|校方|学校|校长|书记|院长|导员|辅导员).{0,10}'
    r'(?:干什么吃|吃干饭|白吃饭|不干人事|尸位素餐|混日子|拿钱不干活|白拿工资)'
    r'|(?:学费|住宿费|学校的?钱|收的?钱).{0,8}(?:都|全)?(?:弄|花|用|去|跑)哪(?:儿|里|了)'
    r'|学费.{0,10}(?:这么高|太高|白交|花哪|喂狗)'
    r'|线路老化|电线老化|线路改造|老化线路|电线裸露')),
]


# 维护学校、劝人别骂的正面帖，不能被「骂学校」这类词误判成攻击。
DEFEND=re.compile(r'停止谩骂|不要骂|别骂|不该骂|反对.{0,6}骂|维护学校|别诋毁|不要诋毁|停止攻击')


def sensitive_reason(text):
    """返回 (code, name, 命中片段)；没命中返回 None。"""
    text=str(text or '')
    defend=bool(DEFEND.search(text))
    for code,name,rx in SENSITIVE_GROUPS:
        if defend and name=='侮辱攻击':
            continue
        m=rx.search(text)
        if m:
            return code,name,m.group(0)[:24]
    return None

# 升学资格：专升本/保研/考研要按学校层次和保研资格区分。
ZHUANSHENGBEN=re.compile(r'专升本|专转本|专插本|专接本|专科升本科')
ZHUANKE_ONLY=re.compile(r'大专(?:生|院校|毕业|学历|三年|生活|学校)?|专科(?:生|院校|毕业|学历|三年|学校)|高职(?:院校|扩招|单招|生)?|单招|三年制(?:大专|专科)|实训服|参加月考|月考')
BAOYAN=re.compile(r'保研|推免|推免生|保研资格|夏令营|预推免|九推')
SELECTION=re.compile(r'选调生|选调|定向选调|中央选调')
KAOYAN=re.compile(r'考研|研究生考试|初试|复试|调剂|学硕|专硕')
QUALIFY_DEFEND = re.compile(
    r'(?:本校|我们学校|咱们学校)(?:目前|暂时)?(?:没有|不具备|无)(?:保研|推免)(?:资格|名额)[。！!]?',
)


def qualification_reason(profile,text):
    text=str(text or ''); level=str((profile or {}).get('level') or ''); baoyan=bool((profile or {}).get('baoyan')); selection=bool((profile or {}).get('select'))
    if SELECTION.search(text) and not selection:return '升学资格不符：本校不是 211/985，不发选调生内容'
    if level=='本科' and ZHUANSHENGBEN.search(text):
        return '升学资格不符：本科院校不发专升本内容'
    if level=='本科' and ZHUANKE_ONLY.search(text):
        return '学校层次不符：本科院校不发大专/专科/高职专属内容'
    if level=='专科' and (BAOYAN.search(text) or KAOYAN.search(text)):
        return '升学资格不符：专科院校不发考研/保研内容'
    if level=='本科' and not baoyan and BAOYAN.search(text) and not QUALIFY_DEFEND.fullmatch(text.strip()):
        return '升学资格不符：本校没有保研资格，不发保研/推免内容'
    return ''

# 学位/毕业政策：挂科是否发学位证、毕业证等，各校规定不同，填充号不能回答或断言。
DEGREE_POLICY=re.compile(
    r'(?:挂科|补考|重修|清考).{0,16}(?:学位证|毕业证|学位|毕业)'
    r'|(?:学位证|毕业证|学位授予|毕业要求).{0,16}(?:挂科|补考|重修|清考|不发|不给|取消)'
    r'|不发学位证|不给学位证|取消学位|学位证.{0,8}(?:挂科|补考)')

def degree_reason(text):
    if DEGREE_POLICY.search(str(text or '')):
        return '学位/毕业政策：各校规定不同，填充号不能回答或断言'
    return ''

# 期末季：期末/期末周/期末成绩只在 12、1、6、7 月成立。
FINAL_CURRENT=re.compile(
    r'(?:这个|这|本|本学期|这学期|马上|快|就要|正在|已经|最近).{0,8}期末'
    r'|期末(?:了|周|月|成绩|复习|卷|均分|绩点|排名)')
FINAL_PAST=re.compile(r'上学期期末|去年期末|前年期末|期末的时候|期末那会|之前期末|以前期末|期末结束|期末过后')

def final_exam_reason(text, now=None):
    month=int(time.localtime(time.time() if now is None else now).tm_mon)
    if month in (12,1,6,7):return ''
    text=str(text or '')
    if FINAL_PAST.search(text):return ''
    if FINAL_CURRENT.search(text):
        return '时间错位：现在不是期末季（12/1/6/7 月），不发期末/期末成绩内容'
    return ''

# 补考/重修季：只在 1-3 月、7-9 月成立。
MAKEUP=re.compile(r'补考|重修(?!旧好|旧情|旧缘|旧梦|旧约|旧友|旧爱)|清考')
MAKEUP_CURRENT=re.compile(
    r'(?:现在|这次|今天|明天|下周|马上|要|正在|已经|刚|这学期|本学期).{0,10}(?:补考|重修|清考)'
    r'|(?:补考|重修|清考)(?:的时候|期间|考试|报名|时间|安排|过了|没过|通过|挂了|怎么办|咋办)')
MAKEUP_ASK=re.compile(
    r'(?:补考|重修|清考).{0,6}(?:好过|难吗|难不难|好考吗|怎么过|能过|稳过|必过|卡人|老师卡|给分|多少分|出成绩|啥时候考|几号考|怎么报名)')

MAKEUP_PAST=re.compile(r'上学期补考|去年补考|前年补考|之前补考|以前补考|补考结束|补考过后')

def makeup_reason(text, now=None):
    month=int(time.localtime(time.time() if now is None else now).tm_mon)
    if month in (1,2,3,7,8,9):return ''
    text=str(text or '')
    if MAKEUP_PAST.search(text):return ''
    if MAKEUP.search(text) and (MAKEUP_CURRENT.search(text) or MAKEUP_ASK.search(text)):
        return '时间错位：现在不是补考/重修季（1-3/7-9 月），不发补考内容'
    return ''

# 宿舍人数：只保留六人寝；八/四/二/单/十/十二人间都不要。
DORM_SIZE=re.compile(
    r'八人寝|八人间|八人宿舍|八人寝室|8人寝|8人间|'
    r'四人寝|四人间|四人宿舍|四人寝室|4人寝|4人间|'
    r'二人寝|二人家|2人寝|2人间|单人间|单人寝|'
    r'十人寝|十人间|10人寝|10人间|十二人寝|十二人间|12人寝|12人间')

def dorm_size_reason(text):
    if DORM_SIZE.search(str(text or '')):
        return '宿舍人数：只保留六人寝，其他人数内容不发'
    return ''

_DINING_CONTEXT = re.compile(r'食堂|餐厅|窗口|饭|粉|面|砂锅|饺|馄饨|盖浇|烧烤|米线|吃|好吃|推荐')
_FLOOR_OR_WINDOW = re.compile(r'(?:第)?[一二三四五六七八九十两〇零0-9０-９]+\s*(?:楼|层|号?窗口|号?档口)')

_DINING_LOCATOR = re.compile(r'(?:[一二三四五六七八九十两0-9０-９]+\s*(?:楼|层|号窗口|号档口)|(?:[东南西北]区|[一二三四五六七八九十0-9０-９]+)食堂)')
_NAMED_DINING = re.compile(r'(?:^|[\s，。！？、：；,.!?]|推荐|去|在|试试|尝尝)([\u4e00-\u9fffA-Za-z]{2,12})(?:餐厅|食堂|餐馆|饭店|档口)')
_SHORT_LOCATOR = re.compile(r'^[\u4e00-\u9fffA-Za-z]{2,10}[一二三四五六七八九十两0-9０-９]+(?:楼|层)(?:$|[。！])')
_GENERIC_DINING = {'学校','学校的','校园','本校','本校的','校内','校内的','附近','附近的','哪个','哪个的','这家','那家','一家','有家','有个','哪个学校的','我们学校的','你们学校的','好吃的','便宜的','想去','我在','学校有几个'}


def identifiable_dining_location(text):
    if _FLOOR_OR_WINDOW.search(text):
        return True
    if _SHORT_LOCATOR.fullmatch(text.strip()):
        return True
    if _DINING_CONTEXT.search(text) and _DINING_LOCATOR.search(text):
        return True
    return any(name not in _GENERIC_DINING and not name.endswith(('推荐一下','推荐下','有没有','哪家','哪个'))
               for name in _NAMED_DINING.findall(text))


def exam_result_claim(text):
    if not re.search(r'法考|司法考试|法律职业资格|考研|法硕|考公|考编|教资|护考', text):
        return False
    if re.search(r'都上岸|已上岸|顺利上岸|有过了的|(?:恭喜|祝贺).{0,16}(?:过了|通过|上岸)|(?:已经|成功|顺利).{0,6}(?:通过了|考过了|拿到证)', text):
        return True

    # 考上了、拿证了）全漏，要花两次模型调用才被规则词表拦住，白烧钱又卡住排期。
    if re.search(r'上岸了|上岸啦|上岸成功|一次上岸|一战上岸|二战上岸'
                 r'|一次过|一把过|裸考过|一次考过|全过了'
                 r'|拿证了|拿到证|证书到手|证到手'
                 r'|考上了|考上啦|已考上|过线了|已过线', text):
        return True
    # 规则里还有一句：无偿或免费分享考研、法考、考公等经验资料。
    if re.search(r'(?:免费|无偿|白嫖|送|领).{0,12}(?:分享|领取|赠送)?.{0,12}(?:考研|法考|考公|考编|教资|真题|笔记|资料)', text):
        return True
    return False


_SPECIALIZED_EXAM = re.compile(r'法硕|法考|司法考试|法律职业资格|护考|医师资格|教资|教师资格|注册会计师|注会|考公|考编|考研|专升本|主观题.{0,12}客观题')
_OWN_EXAM_EXPERIENCE = re.compile(
    r'(?:我|本人).{0,32}(?:终于体会|考过|考完|二战|一战|备考.{0,8}(?:了|以来)|复习了|背了|上岸)'
    r'|(?:之前|这几个月|这段时间).{0,10}(?:一直在背|一直在学|一直在复习|一直都在|才摸清)'
    r'|(?:一直在背|背了).{0,18}(?:一直在忘|忘客观|忘主观|才发现)')


def personalized_exam_experience(text):
    return bool(_SPECIALIZED_EXAM.search(text) and _OWN_EXAM_EXPERIENCE.search(text))


# 通用素材（腾讯文档/基础包/旧狐友包）的高考时令与院校层次硬规则。
# local_history/local_channel 不走这两条，避免误伤本校旧帖和频道采集。
_GAOKAO = re.compile(
    r'高考|高考生|高考出分|高考成绩|高考查分|高考分数|高考题|高考志愿|志愿填报|填报志愿|'
    r'分数线|一本线|二本线|特招线|高考录取|高考作文|高考报名|高考结束|高考完')
_GAOKAO_STRONG = re.compile(
    r'高考生|高考出分|高考成绩|高考查分|高考分数|高考题|高考志愿|志愿填报|填报志愿|'
    r'分数线|一本线|二本线|特招线|高考录取|高考作文|高考报名|高考结束')
_GAOKAO_IRRELEVANT = re.compile(
    r'高考完.{0,10}(?:已经|都)?(?:大[一二三四]|毕业|工作)')
_VOC_TIER = re.compile(r'985|211|双一流|保研|推免|直博|硕导|博导|研究生|考研')
_VOC_SCORE = re.compile(
    r'(?<!\d)(?:5[5-9]\d|6\d\d|7[0-5]\d)\s*分'
    r'|(?:五|六|七)百(?:[零一二三四五六七八九十百]*)?(?:多)?分?')
_VOC_SCORE_CTX = re.compile(r'高考|分数|成绩|考了|考到|录取|志愿|分数线|分')


def generic_material(value):
    value = value if isinstance(value, dict) else {}
    source_type = str(value.get('source_type') or '')
    source = str(value.get('source') or value.get('id') or value.get('material_source') or '')
    return source_type in ('package', 'huyou') or source.startswith('tdoc-')


_BUILDING_PREFIX = r'(?:女寝|男寝|宿舍|寝室|公寓|教学楼|实验楼|东区|西区|南区|北区|东苑|西苑|南苑|北苑|竹园|梅园|兰园|菊园|桃园|杏园|松园|桂园|榕园|教|综)'
_BUILDING_NUM = r'[A-Za-z0-9一二三四五六七八九十零两]{1,3}'
_BUILDING_SUFFIX = r'(?:栋|号楼|号宿舍|楼|座|舍|斋|寓|区)'
_SPECIFIC_BUILDING = re.compile(
    _BUILDING_PREFIX + r'\s*' + _BUILDING_NUM + r'\s*' + _BUILDING_SUFFIX +
    r'|(?<![A-Za-z0-9一二三四五六七八九十零两])' + _BUILDING_NUM + r'\s*(?:号楼|号宿舍|栋)(?!(?:教学楼|宿舍楼|寝室楼|公寓楼|楼))' +
    r'|(?<![A-Za-z0-9])[A-Za-z]\s*(?:栋|号楼|楼|座|舍)' +
    r'|(?<![研])' + _BUILDING_NUM + r'\s*舍(?![友得弃不])' +
    r'|(?<![A-Za-z0-9])(?:阳|阴)\s*[0-9A-Za-z]{1,2}(?![A-Za-z0-9])' +
    r'|(?:[一二三四五六七八九十零两]|[0-9]{1,2})\s*教\s*(?:楼)?\s*[A-Za-z]?\d{2,4}',
    re.I)


def specific_building_reason(text):
    """Reject only building/dorm labels with a concrete number/alias."""
    match = _SPECIFIC_BUILDING.search(str(text or ''))
    if not match:
        return ''
    return '跨校通用素材含具体楼栋/宿舍/建筑编号（%s），禁止跨校发布' % match.group(0)


def gaokao_window_reason(value, now=None):
    if not generic_material(value):
        return ''
    text = str((value or {}).get('content') or '')
    if not _GAOKAO.search(text):
        return ''
    if _GAOKAO_IRRELEVANT.search(text) and not _GAOKAO_STRONG.search(text):
        return ''
    now = int(time.time() if now is None else now)
    month = time.localtime(now).tm_mon
    if 6 <= month <= 9:
        return ''
    return '通用素材高考时令不符：当前为%d月，高考类内容只允许6–9月发布' % month


def vocational_tier_reason(con, circle, value):
    if not generic_material(value):
        return ''
    try:
        if school_level.level(con, circle) != '专科':
            return ''
    except Exception:
        return ''
    text = str((value or {}).get('content') or '')
    if not text:
        return ''
    if _VOC_TIER.search(text) and not re.search(r'专升本|专转本|专插本|专接本|职业本科', text):
        return '专科院校层次错位：通用素材含 985/211/双一流/保研/直博等表述'
    if _VOC_SCORE.search(text) and _VOC_SCORE_CTX.search(text):
        return '专科院校层次错位：通用素材含 550–750 分高考分数表述'
    return ''


def region_reason(con,circle,value):
    import region_guard
    return region_guard.reason(con,circle,value)


def assess(con,circle,value,now=None,include_time=True,stage='publish',trusted_local=False):
    value=value if isinstance(value,dict) else {'content':str(value or '')}
    text=str(value.get('content') or '')
    _src_type=str(value.get('source_type') or '')
    import content_guard_b2
    _assumed=content_guard_b2.assumed_comment_reason(text)
    if _assumed:
        return {'blocked':True,'why':'assumed_comments','subjects':[],'reason':_assumed}
    _hardware=content_guard_b2.hardware_conflict_reason(text,con=con,circle=circle)
    if _hardware:
        return {'blocked':True,'why':'campus_hardware','subjects':[],'reason':_hardware}
    _low_quality=content_guard_b2.low_quality_reason(text)
    if _low_quality:
        return {'blocked':True,'why':'low_quality','subjects':[],'reason':_low_quality}
    _kind=str(value.get('kind') or value.get('suggested_kind') or '')
    _anonymous=_kind=='anonymous' or value.get('source_anonymous') is True
    if _anonymous:
        _hard_topic=content_guard_b2.anonymous_hard_topic_reason(text)
        if _hard_topic:
            return {'blocked':True,'why':'anonymous_hard_topic','subjects':[],'reason':_hard_topic}
        _season=content_guard_b2.seasonal_guard_reason(text,now)
        if _season:
            return {'blocked':True,'why':'seasonal_guard','subjects':[],'reason':_season}
    if stage!='intake':
        _duplicate=content_guard_b2.history_duplicate_reason(
            con,circle,text,exclude_job=value.get('exclude_job') or value.get('queue_id') or value.get('job'))
        if _duplicate:
            return {'blocked':True,'why':'duplicate_content','subjects':[],'reason':_duplicate}
    if generic_material(value):
        _building=specific_building_reason(text)
        if _building:
            return {'blocked':True,'why':'specific_building','subjects':[],'reason':_building}
    import club_material
    _club = club_material.reason(value, circle)
    if _club:
        return {'blocked':True,'why':'generic_club','subjects':[],'reason':_club}
    _region = region_reason(con,circle,value)
    if _region:
        return {'blocked':True,'why':'region_mismatch','subjects':[],'reason':_region}
    _gaokao = gaokao_window_reason(value, now)
    _tier = vocational_tier_reason(con, circle, value)
    if _gaokao or _tier:
        return {'blocked':True,'why':'gaokao_window' if _gaokao else 'level','subjects':[],
                'reason':'；'.join(part for part in (_gaokao, _tier) if part)}
    # 红线 1（最高优先级）：涉校负面舆论硬拦，优先于其他所有规则
    _vent = campus_vent_reason(text)
    if _vent:
        return {'blocked':True,'why':'campus_vent','subjects':[],'reason':_vent}
    # 校历强时令：通用素材按真实月份硬拦反季节内容，本校历史/频道素材豁免
    _calendar=calendar_reason(text,now,_src_type) if include_time else ''
    if _calendar:
        return {'blocked':True,'why':'calendar','subjects':[],'reason':_calendar}
    # 红线 2：当地实时天气硬校验（不依赖模型兜底）
    if stage != 'intake':
        import local_weather, material_store
        try:
            _host_w = material_store.school_name(con, circle) or _cross_terms()[0]
        except Exception:
            _host_w = _cross_terms()[0]
        _weather_why = local_weather.weather_reason(text, _host_w, now=now)
        if _weather_why:
            return {'blocked':True,'why':'local_weather','subjects':[],'reason':_weather_why}
    for why,reason in (('school_alias_ambiguous',ambiguous_school_reason(text)),('topic_label',topic_label_reason(text))):
        if reason:
            return {'blocked':True,'why':why,'subjects':[],'reason':reason}
    if stage != 'intake':
        editorial_reason = editorial_voice_reason(text)
        if editorial_reason:
            return {'blocked':True,'why':'editorial_voice','subjects':[],'reason':editorial_reason}
    if stage != 'intake' and re.search(
        r'(?<!推)单招|高职自主招生|专科(?:层次)?(?:依法)?自主招生|专科提前招生',
        text,
    ):
        return {
            'blocked': True,
            'why': 'admissions_unverified',
            'subjects': [],
            'reason': '单招及专科自主招生须核对目标学校、招生年份及官方招生安排，暂停通过素材发布',
        }
    clean = strip_today_title(text)
    if text.strip() and not clean:
        return {'blocked':True,'why':'empty_topic','subjects':[],'reason':'移除今日标题后没有正文'}
    text = clean
    value = dict(value,content=text)
    import content_precision
    precision=content_precision.reason(value,now,trusted_local=trusted_local)
    if precision:
        return {'blocked':True,'why':'content_precision','subjects':[],'reason':precision}
    if re.search(r'(?:宿舍|寝室|公寓|舍|栋|幢|号楼)\s*[#＃号：:楼栋-]?\s*[A-Za-z]?[0-9０-９]{3,4}(?![0-9０-９])', text):
        return {'blocked':True,'why':'dorm_room','subjects':[],'reason':'隐私信息：含可定位的具体宿舍房号'}
    if (re.search(r'学校|校园|宿舍|寝室|后勤|教务|食堂|供热中心|校园网|校方', text)
            and re.search(r'跟帖|留言|评论区|大家.{0,8}(?:意见|问题|吐槽)|收集|征集|统计|有同样问题', text)
            and re.search(r'反映|反馈|投诉|哪儿不好|哪里不好|问题|不合理|吐槽|供暖|供热|暖气|(?:宿舍|寝室).{0,8}(?:太冷|冷的|不热)', text)):
        return {'blocked':True,'why':'public_opinion','subjects':[],'reason':'涉校舆情：征集或集中反馈校园公共事务问题'}
    _ritual=ritual_reason(text)
    if _ritual:
        return {'blocked':True,'why':'ritual','subjects':[],'reason':_ritual}
    _course=course_reason(text)
    if _course:
        return {'blocked':True,'why':'course','subjects':[],'reason':_course}
    _campus=campus_registry.reason(circle,text)
    if _campus:
        return {'blocked':True,'why':'campus','subjects':[],'reason':_campus}
    _location=campus_registry.location_reason(circle,text)
    if _location:
        return {'blocked':True,'why':'campus_location','subjects':[],'reason':_location}
    if personalized_exam_experience(text):
        return {'blocked':True,'why':'exam_experience','subjects':[],'reason':'填充内容冒用具体专业或考试的第一人称备考经历'}
    if exam_result_claim(text):
        return {'blocked':True,'why':'experience','subjects':[],'reason':'考试通过、上岸或拿证的结果未经证实'}
    if not trusted_local and identifiable_dining_location(text):
        return {'blocked':True,'why':'campus_location','subjects':[],'reason':'含可定位的楼层、窗口、档口或校园餐饮地点'}
    _exp=experience_reason(text)
    if _exp:
        return {'blocked':True,'why':'experience','subjects':[],'reason':_exp}
    if stage != 'intake' and (
            any('半' not in literal for _, literal in _clock_minutes(text))
            or re.search(r'[零一二三四五六七八九十两0-9]{1,3}(?:点|时)[零一二三四五六七八九十0-9]{1,3}分', text)):
        return {'blocked':True,'why':'precise_time','subjects':[],'reason':'正文包含精确到分钟的时间，填充内容须使用大致时段'}
    _solicit=solicit_reason(text)
    if _solicit:
        return {'blocked':True,'why':'solicit','subjects':[],'reason':_solicit}
    if include_time:
        if out_of_season_freshman(text,now,_src_type):
            return {'blocked':True,'why':'freshman','subjects':[],'reason':'时间错位：非新生季禁止系统发布新生题材'}
        _freshman=freshman_reason(text,now,_src_type)
        if _freshman:
            return {'blocked':True,'why':'freshman','subjects':[],'reason':_freshman}
    _program=program_reason(text)
    if _program:
        return {'blocked':True,'why':'program','subjects':[],'reason':_program}
    _referral=referral_reason(text)
    if _referral:
        return {'blocked':True,'why':'referral','subjects':[],'reason':_referral}
    if stage != 'intake':
        location=cross_city_reason(text,_cross_terms()[0])
        if location:
            return {'blocked':True,'why':'cross_city','subjects':[],'reason':location}
        _cross=cross_school_reason(text,_target_school_for_alias(con,circle,text))
        if _cross:
            return {'blocked':True,'why':'cross_school','subjects':[],'reason':_cross}
    _vent=campus_vent_reason(text)
    if _vent:
        return {'blocked':True,'why':'campus_vent','subjects':[],'reason':_vent}
    _opinion=public_opinion_reason(text)
    if _opinion:
        return {'blocked':True,'why':'opinion','subjects':[],'reason':_opinion}
    if GOSSIP.search(text):
        return {'blocked':True,'why':'gossip','subjects':[],'reason':'吃瓜爆料类内容，不搬'}
    if PRIZE.search(text):
        return {'blocked':True,'why':'prize','subjects':[],'reason':'有奖/抽奖类内容，普通号发出去没人能兑奖'}
    _degree=degree_reason(text)
    if _degree:
        return {'blocked':True,'why':'degree','subjects':[],'reason':_degree}
    _dorm=dorm_size_reason(text)
    if _dorm:
        return {'blocked':True,'why':'dorm_size','subjects':[],'reason':_dorm}
    _hit=sensitive_reason(text)
    if _hit:
        return {'blocked':True,'why':_hit[0],'subjects':[],'reason':'敏感内容（%s）：%s'%(_hit[1],_hit[2])}
    profile=school_profile.load(con,circle)
    allowed=set(profile.get('subjects') or [])
    subjects={k for k,r in RULES.items() if r.search(text)}
    tagged=value.get('subject')
    if tagged in school_profile.SUBJECTS:subjects.add(tagged)
    # 专业与层次属于“能不能在本校发”的问题，素材可以入库，发布时才拦。
    if stage=='publish':
        _major=specific_reason(profile,text)
        if _major:
            return {'blocked':True,'why':'subject','subjects':sorted(subjects),'reason':_major}
        # No setting/preset means specialized context is unverified, never unrestricted.
        missing=sorted(subjects-allowed)
        if missing:
            return {'blocked':True,'why':'subject','subjects':sorted(subjects),
                    'reason':'与本校专业不符：'+ '、'.join(missing)}
        _senior=school_level.senior_reason(con,circle,text)
        if _senior:
            return {'blocked':True,'why':'level','subjects':sorted(subjects),'reason':_senior}
        if school_level.level(con,circle)=='专科' and school_level.offtopic(text):
            return {'blocked':True,'why':'level','subjects':sorted(subjects),'reason':'与本校层次不符：考研保研内容'}
        _qual=qualification_reason(dict(profile, level=school_level.level(con,circle)),text)
        if _qual:
            return {'blocked':True,'why':'qualification','subjects':sorted(subjects),'reason':_qual}
    return {'blocked':False,'why':'ok','subjects':sorted(subjects),'reason':''}

def skip_source(con,circle,source,reason,now=None,*,permanent=False):
    now=int(time.time() if now is None else now)
    row=con.execute('SELECT state,reason FROM material_catalog WHERE circle=? AND source=?',(circle,str(source))).fetchone()
    if not row:return 0
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone() and con.execute(
        "SELECT 1 FROM posting_queue q JOIN material_catalog m ON m.circle=q.circle AND m.job=q.id "
        "WHERE m.circle=? AND m.source=? AND q.state IN ('scheduled','pending_review') "
        "AND json_extract(q.value,'$.force_send')=1 "
        "AND (json_extract(q.value,'$.manual_schedule_id') IS NOT NULL OR json_extract(q.value,'$.explicit_actor')=1)",
        (circle,str(source))).fetchone():
        return 0
    # Record local invalidation only; never delete a platform post or erase history.
    if str(reason).startswith('时效待核'):
        changed=con.execute("UPDATE material_catalog SET state='disputed',reason=?,scheduled=NULL,job=NULL WHERE circle=? AND source=? AND state IN ('pending','drafted','disputed')",(reason,circle,str(source))).rowcount
    elif permanent:
        import material_store
        digest=con.execute("SELECT digest FROM material_catalog WHERE circle=? AND source=?",(circle,str(source))).fetchone()
        material_store.block(con,circle,source,digest[0] or '')
        changed=con.execute("UPDATE material_catalog SET state='deleted',reason=?,scheduled=NULL WHERE circle=? AND source=? AND state!='deleted'",
            (reason,circle,str(source))).rowcount
    else:
        changed=con.execute("UPDATE material_catalog SET state='skipped',reason=?,scheduled=NULL WHERE circle=? AND source=? AND state NOT IN ('skipped','deleted')",
            (reason,circle,str(source))).rowcount
    tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'posting_queue' in tables:
        for job,raw in con.execute("SELECT id,value FROM posting_queue WHERE circle=? AND state IN ('scheduled','pending_review')",(circle,)).fetchall():
            try:d=json.loads(raw)
            except (ValueError,TypeError):continue
            if str(d.get('material_source') or '')==str(source):
                if str(reason).startswith(('时效待核','时效错位')):d['season_refill']=1
                d.update(send_detail=reason,school_filter=True,cancel_reason=reason,cancelled_at=now,
                         displaced=True,refill=bool(d.get('auto_schedule') and d.get('planned_slot')))
                con.execute("UPDATE posting_queue SET state='cancelled',value=? WHERE circle=? AND id=?",(json.dumps(d,ensure_ascii=False),circle,job))
                # 草稿被取消，跨校占位一起退掉，别让一条没发出去的素材占着别校。
                try:
                    import content_usage
                    # 本地取消先落库，再去释放共享库。
                    con.commit()
                    content_usage.release(job)
                except Exception:
                    pass
    if changed and 'events' in tables:
        con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",
            (circle,'posting',now,json.dumps({'action':'时效审核' if reason.startswith('时效') else '学科筛查跳过素材','source':str(source),'result':'待审核' if reason.startswith('时效待核') else '已跳过','reason':reason},ensure_ascii=False)))
    return changed

_SWEEP_AT={}
_SWEEP_ID={}   # circle -> 已扫到的最大 material_catalog.id
SWEEP_MIN=300
def sweep(con,circle,history=False,force=False):

    # 单次要 5 秒，页面 10 秒开不出来。改成同圈 5 分钟最多扫一次；要立即生效传 force=True。
    key=(str(circle),bool(history))
    now=time.time()
    if not force and now-_SWEEP_AT.get(key,0)<SWEEP_MIN:return 0
    _SWEEP_AT[key]=now
    if not history and str(circle) not in _SWEEP_ID:
        # 重启后从库里恢复扫描位置：不然每个学校重启后第一次开页面都要重扫一遍全库
        try:
            row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='sweep_state'",(str(circle),)).fetchone()
            if row:
                data=json.loads(row[0]) or {}
                last=int(data.get('id') or 0)
                top=con.execute('SELECT COALESCE(MAX(id),0) FROM material_catalog WHERE circle=?',(str(circle),)).fetchone()[0]
                if 0<last<=int(top):
                    _SWEEP_ID[str(circle)]=last
        except Exception:
            pass
    return _sweep_impl(con,circle,history)

def _sweep_impl(con,circle,history=False):
    tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'material_catalog','hot_sources'}<=tables:return 0
    count=0
    clause="m.state!='deleted'" if history else ("m.state IN ('pending','drafted','disputed') "
            "AND NOT (m.state='disputed' AND json_extract(s.value,'$.source_type')='local_channel')")
    if history:
        rows=con.execute("SELECT m.source,s.value FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND "+clause,(circle,)).fetchall()
    else:
        # 增量：只看新入库的行，库涨到上万条也不用每次全扫
        since=_SWEEP_ID.get(str(circle),0)
        rows=con.execute("SELECT m.source,s.value,m.id FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND "+clause+" AND m.id>?",(circle,since)).fetchall()
        if rows:
            last=max(r[2] for r in rows)
            if last>_SWEEP_ID.get(str(circle),0):
                _SWEEP_ID[str(circle)]=last
                try:
                    con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                        (str(circle),'sweep_state',json.dumps({'id':int(last),'at':int(time.time())})))
                    con.commit()
                except Exception:
                    pass
        rows=[(r[0],r[1]) for r in rows]
    for i,(source,raw) in enumerate(rows,1):
        value=json.loads(raw)
        trusted=(value.get('source_type')=='local_channel'
                 and str(value.get('source_circle_id') or '')==str(circle))
        decision=assess(con,circle,value,trusted_local=trusted)
        if decision['blocked']:
            count+=skip_source(con,circle,source,decision['reason'])
            # 每 100 条提交一次。原来整轮只提交一次，一万多条时一次攥着写锁几十秒，
            # 后台所有请求排队等锁 —— 圈主看到的就是「页面转圈、进不去」。
            if i%100==0:
                con.commit()
    con.commit()
    return count

EDITOR_FACT_ACTIONS = {'public_feedback', 'graduate_adjustment', 'ac_cooling', 'holiday_return_ticket',
                       'room_privacy', 'academic_fraud', 'group_bait',
                       'recruiting', 'guaranteed_answers', 'military_training', 'personal_exam_experience', 'campus_dining_location'}


def valid_editor_facts(text, facts):
    result = []
    if not isinstance(facts, list):
        return result
    for item in facts[:8]:
        if not isinstance(item, dict):
            continue
        action, when, evidence = (item.get(key) for key in ('action', 'when', 'evidence'))
        if (isinstance(action, str) and action in EDITOR_FACT_ACTIONS
                and when in ('past', 'current', 'future', 'unknown')
                and isinstance(evidence, str) and 2 <= len(evidence) <= 150
                and evidence.strip() and evidence in text):
            result.append({'action': action, 'when': when, 'evidence': evidence})
    return result


def editor_fact_reason(text, facts, now=None, source_type=None):
    day = time.gmtime((time.time() if now is None else now) + 8 * 3600)
    _local = str(source_type or '') in CALENDAR_LOCAL_EXEMPT
    for fact in valid_editor_facts(text, facts):
        action, when = fact['action'], fact['when']
        if action == 'personal_exam_experience':
            return '填充内容冒用具体专业或考试的第一人称备考经历'
        if action == 'campus_dining_location':
            return '含可定位的楼层、窗口、档口或校园餐饮地点'
        if action == 'public_feedback':
            return '舆论征集：填充帖收集校园公共问题并集中反馈'
        if action == 'room_privacy':
            return '隐私信息：含可定位的具体宿舍房号'
        if action == 'academic_fraud':
            return '学术不端：代写、代考或作弊'
        if action == 'group_bait':
            return '拉踩对立：内容贬低学校、专业、性别或地域群体'
        if action == 'recruiting':
            return '代招/资源对接：组织校园代理或招募拉客'
        if action == 'guaranteed_answers':
            return '答疑承诺：填充帖承诺逐条回答或包揽答疑'
        if action == 'military_training':
            if _local or when == 'past':
                continue
            if day.tm_mon in (8, 9, 10):
                continue
            return '时间错位：军训内容仅 8–10 月发布'
        if when == 'past':
            continue
        if action == 'ac_cooling' and not 6 <= day.tm_mon <= 8:
            return '季节时间错位：非夏季制冷场景'
        if action == 'holiday_return_ticket' and not (day.tm_mon == 1 or day.tm_mon == 12 and day.tm_mday >= 15):
            return '时间错位：当前不在寒假返乡抢票时段'
        if action == 'graduate_adjustment':
            window = GRAD_ADJUSTMENT_WINDOWS.get(day.tm_year)
            if not window or not window[0] <= (day.tm_mon, day.tm_mday) <= window[1]:
                return '时间错位：研究生调剂未到已核实的招生时段'
    return ''


def _topic_cap(con, circle):
    """当天同一题材最多发几条：按当日额度摊到 7 个题材，至少 3 条。"""
    try:
        import activity
        setting = activity.cfg(con, circle, 'posting')
        total = int(setting.get('normal_daily_limit') or 20) + int(setting.get('anonymous_daily_limit') or 8)
    except Exception:
        total = 28
    return max(3, -(-total // 7))


_PHONE_DEVICE = re.compile(r'手机|换机|安卓|Android|iPhone|苹果(?:手机|机|转)|华为|小米|红米|荣耀|OPPO|vivo|一加|三星', re.I)
_PHONE_BUY_INTENT = re.compile(r'换机|想换(?:新)?手机|苹果转安卓|安卓转苹果|从.{0,8}(?:转|换成)(?:安卓|苹果|iPhone)|手机(?:型号|推荐)|(?:推荐|买|选|换).{0,12}(?:手机|安卓|iPhone)|(?:使用|用户|用机)体验|怎么选|哪个好|哪款|用.{0,8}(?:丢人|掉价)', re.I)

def _phone_choice_topic(text):
    return bool(_PHONE_DEVICE.search(text) and _PHONE_BUY_INTENT.search(text))


def _short_repeat_topic(text):
    if _phone_choice_topic(text):
        return '手机选购、换机或系统体验'
    if (re.search(r'今天.{0,5}生日|我生日|过生日',text) and re.search(r'祝|快乐',text)
            or re.search(r'(?:收集|征集|求).{0,14}(?:祝福|生日快乐)',text)):
        return '征集生日祝福'
    if re.search(r'歌荒|求歌|推歌|留一首.{0,12}(?:歌|歌曲)|(?:推荐|分享|求|留).{0,14}(?:歌单|歌曲|一首歌)|(?:一人|每人).{0,6}一首歌',text):
        return '征集歌曲推荐'
    if re.search(r'(?:求|推荐|有(?:什么|没有)|想看).{0,15}(?:电影|电视剧|动漫)|(?:电影|电视剧|动漫).{0,12}(?:推荐|哪部好看)',text):
        for kind in ('电影','电视剧','动漫'):
            if kind in text:
                return kind+'推荐'
    return ''



_SONG_TOPIC = re.compile(
    r"歌词|歌名|歌单|歌曲|音乐|推歌|歌荒|求歌|点歌|单曲循环|循环播放|听什么歌|"
    r"一人一首|留一首|分享一首|收藏.{0,6}歌|歌(?:吧|呀|啊|吗|呢|[！!？?。]|$)")
_SONG_CTX = re.compile(r"推荐|安利|分享|征集|求|有没有|有什么|有啥|想听|想找|一人|留一|说一|发一|大家|评论区|接龙|收藏|循环|点歌|歌荒|换一")
_FILM_RECOMMEND = re.compile(
    r"剧荒|片单|看什么剧|"
    r"(?:推荐|求|分享|安利|有没有|有什么|有啥).{0,14}(?:电影|电视剧|动漫|动画片|番剧|综艺|纪录片)|"
    r"(?:电影|电视剧|动漫|动画片|番剧|综艺|纪录片).{0,14}(?:推荐|安利|分享|求|有没有|好看)")
_GAME_RECOMMEND = re.compile(
    r"游戏荒|求游戏|推荐.{0,12}游戏|游戏.{0,12}推荐|"
    r"(?:有没有|有什么|有啥|大家).{0,18}(?:好玩的|好玩|简单|好玩且).{0,8}游戏|"
    r"游戏搭子|开黑|一起打.{0,6}游戏|Steam.{0,8}游戏|手游推荐|端游推荐|想玩.{0,6}游戏|找.{0,6}游戏", re.I)
_BOOK_STRONG = re.compile(r"书单|推书|书荒|求书|文学作品|读书笔记|诗集|散文集|名著")
_BOOK_RECOMMEND = re.compile(
    r"(?:推荐|求|分享|安利|有没有|有什么|有啥).{0,14}(?:小说|(?<![图背教科])书(?!店)|名著|散文|诗集|诗歌|文学作品|书单)|"
    r"(?:小说|(?<![图背教科])书(?!店)|名著|散文|诗集|诗歌|文学作品|书单).{0,14}(?:推荐|安利|分享|求|有没有|好看|书荒)")
_COPY_TOPIC = re.compile(r"文案|头像|壁纸|网名|昵称|签名|朋友圈文案")
_COPY_CTX = re.compile(r"征集|推荐|分享|求|有没有|有什么|有啥|一人|留一个|发一个|换一|评论区")


def topic_bucket(text):
    """Deterministic coarse bucket for the 15-day anti-repeat rule."""
    text = str(text or "")
    if not text:
        return ""
    if _SONG_TOPIC.search(text) and _SONG_CTX.search(text):
        return "歌曲歌词歌单"
    if _FILM_RECOMMEND.search(text):
        return "影视动漫推荐"
    if _GAME_RECOMMEND.search(text) and not re.search(r"不打游戏|不玩游戏|不想打游戏|不爱玩游戏", text):
        return "游戏推荐"
    if _BOOK_STRONG.search(text) or _BOOK_RECOMMEND.search(text):
        return "小说文学作品书单"
    if _COPY_TOPIC.search(text) and _COPY_CTX.search(text):
        return "文案头像壁纸征集"
    return ""


def topic_bucket_reason(con, circle, text, now=None, exclude_job=None):
    """Hard 15-day bucket check across published and pending queue rows."""
    bucket = topic_bucket(text)
    if not bucket:
        return ""
    now = int(time.time() if now is None else now)
    try:
        rows = con.execute(
            "SELECT id,state,json_extract(value,'$.content'),"
            "json_extract(value,'$.published_at'),json_extract(value,'$.scheduled_at') "
            "FROM posting_queue WHERE circle=? AND json_valid(value)", (circle,)
        ).fetchall()
    except Exception:
        return ""
    published = []
    queued = []
    for job, state, content, published_at, scheduled_at in rows:
        if exclude_job is not None and str(job) == str(exclude_job):
            continue
        if not content or topic_bucket(content) != bucket:
            continue
        if state in ("submitted", "verified", "unknown", "submitting"):
            if int(published_at or 0) >= now - 15 * 86400:
                published.append(job)
        elif state in ("pending_review", "scheduled"):
            # 待审稿没有具体时点，视为即将进入 15 天窗口；已排期只算未来 15 天。
            when = int(scheduled_at or 0)
            if state == "pending_review" or when <= now + 15 * 86400:
                queued.append(job)
    if published:
        return "同一圈子15天内已发过同主题桶：" + bucket
    if queued:
        return "同圈待发队列已有同主题桶：" + bucket
    return ""


def recent_topic_reason(con, circle, text, now, exclude_job=None):
    normalize = lambda value: re.sub(r'[\W_]+', '', value.casefold())
    allowance = re.compile(r'生活费.{0,18}(?:多少|够用|够花)|(?:多少|多少钱|够用|够花).{0,18}生活费')
    text = strip_today_title(text)
    candidate = normalize(text)
    topic = recommendation_topic(text)
    short_topic = _short_repeat_topic(text)
    if not candidate:
        return ''
    _bucket = topic_bucket_reason(con, circle, text, now, exclude_job=exclude_job)
    if _bucket:
        return _bucket
    # 题材配额：一天要发 20–50 条，题材只有 7 类，平均每类 3–8 条。
    # 原来「15 天内同题材满 2 条就拦」在正常额度下必然填不满排期，
    # 改成「当天同题材不超过 cap 条」，跨天不再限题材；
    # 真正重复的内容仍由下面的 30 天相同/相近话题规则兜住。
    cap = _topic_cap(con, circle)
    today = int(time.mktime((time.localtime(now).tm_year, time.localtime(now).tm_mon,
                             time.localtime(now).tm_mday, 0, 0, 0, 0, 0, -1)))
    recent = 0
    rows = con.execute("""SELECT DISTINCT id,json_extract(value,'$.content'),json_extract(value,'$.published_at') FROM posting_queue
        WHERE circle=? AND json_valid(value)
          AND json_extract(value,'$.published_at')>? 
          AND json_extract(value,'$.published_at')<=?""", (circle, now-30*86400, now))
    for job, previous, published in rows:
        if exclude_job is not None and str(job) == str(exclude_job):
            continue
        previous = strip_today_title(previous)
        if short_topic and int(published)>=now-15*86400 and _short_repeat_topic(previous)==short_topic:
            return '同一圈子15天内已发过同类话题：'+short_topic
        if topic and int(published) >= today and recommendation_topic(previous)==topic:
            recent += 1
            if recent >= cap:
                return '当天同题材已发满 '+str(cap)+' 条「'+topic+'」'
        prior = normalize(previous)
        if not prior:
            continue
        if candidate == prior or (allowance.search(candidate) and allowance.search(prior)):
            return '同一圈子30天内已经发布过相同或相近的话题'


        # 「今天我生日可以说句生日快乐嘛各位」，相似度 0.571，被判为两条不同内容，
        # 一小时内发了两条求生日祝福。
        # 现在：15 天内 ≥0.55 就拦；30 天内仍按 ≥0.90 兜严格重复。
        # 0.55 是用真实帖子校准的：57 条里只有那一对到 0.571，其余最高 0.452。
        if min(len(candidate),len(prior)) >= 8:
            ratio = SequenceMatcher(None,candidate,prior,autojunk=False).ratio()
            if ratio >= .90:
                return '同一圈子30天内已经发布过相同或相近的话题'
            if int(published) >= now-15*86400 and ratio >= .55:
                return '同一圈子15天内已经发布过相近的话题'
    return ''


def valid_until_reason(con,circle,data,at=None):
    """Return a hard expiry reason for a local_channel item at the target time."""
    value=dict(data or {})
    source=str(value.get('material_source') or '')
    prior={}
    if source:
        try:
            row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,source)).fetchone()
            if row:prior=json.loads(row[0]) or {}
        except Exception:
            prior={}
    stamp=int(at or time.time())
    _,issue=temporal_job(con,circle,value,stamp)
    if issue:return issue
    for item in (prior,value):
        if item.get('source_type')!='local_channel':
            continue
        try:until=int(item.get('source_valid_until') or 0)
        except (TypeError,ValueError):until=0
        if until and stamp>=until:
            return '频道采集素材已超过有效期'
    return ''


def dispatch_reason(con,circle,data,now=None):
    _valid=valid_until_reason(con,circle,data,now)
    if _valid:return _valid
    value=dict(data)
    source=str(data.get('material_source') or '')
    if source:
        row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,source)).fetchone()
        if row:
            prior=json.loads(row[0])
            if prior.get('source_type')=='local_original' and prior.get('creation_valid_until'):
                if int(time.time() if now is None else now)>=int(prior['creation_valid_until']):
                    return '创作素材已超过近期发布时限'
            _trusted=(prior.get('source_type')=='local_channel' and str(prior.get('source_circle_id') or '')==str(circle))
            if data.get('exclude_job') or data.get('queue_id') or data.get('job'):
                prior['exclude_job']=data.get('exclude_job') or data.get('queue_id') or data.get('job')
            original=assess(con,circle,prior,now,trusted_local=_trusted)
            if original['blocked']:return original['reason']
            value['subject']=prior.get('subject')
            if prior.get('source_type'):
                value['source_type']=prior['source_type']
    _final_trusted=(value.get('source_type')=='local_channel' and str(value.get('source_circle_id') or '')==str(circle))
    return (assess(con,circle,value,now,trusted_local=_final_trusted)['reason']
            or editor_fact_reason(str(value.get('content') or ''),value.get('semantic_facts'),now,
                                  source_type=value.get('source_type')))


# GN00066: classify assertions independently of implicit date anchors.
_VISIT=re.compile(r'(?:带.{1,8}来|来)(?P<city>'+_CITY_ALTERNATIVES+r')(?:市)?(?:找我|看我|陪我|玩|走走|逛|旅游|上学|读书)')
_FIELD=re.compile(r'律所|律师事务所|带教律师|法院|检察院|手术室|病区|口腔科|住院部|麻醉科|工地测量|教学查房')
_ROLE=re.compile(r'见习|实习|带教|轮转|跟诊|值夜班|出庭|写诉状|跟岗|规培')
_SCHOOL_CONTEST=re.compile(r'(?:[一二三四五六七八九〇零\d]{2,8}|校园|全校|校内|学院|院系|我们学校|校级|校际).{0,10}(?:单挑赛|比赛|大赛|联赛|杯赛|锦标赛|决赛)|[\u4e00-\u9fff]{2,6}杯.{0,6}赛')
_SEAT=re.compile(r'抢(?:到|了|上|不到|完|考位|名额)|放名额|开抢|补录|捡漏|名额没了|报名通道开')
_PRIV=re.compile(r'(?:室友|舍友|同寝|同宿舍).{0,50}(?:不洗|没洗|脚臭|卫生差|异味|偷用|偷拿)|(?:追我|追了我|追过我|表白).{0,100}(?:闺蜜|好友|好(?:的)?朋友|吊着|劈腿|暧昧|脚踏两条船)')

# GN00067: a campus facility premise is independent of privacy and post type.
_ROOM66=re.compile(r'宿舍|寝室|舍友|室友|同寝|同宿')
_APPLIANCE66=re.compile(r'洗衣机|烘干机|干衣机|电冰箱|小冰箱|电磁炉|电饭[锅煲]')
_PERSONAL66=re.compile(r'脚气|脚臭|臭脚|内裤|内衣.{0,8}(?:换|洗)|不(?:太)?(?:爱|想|肯|愿意)?洗(?:澡|脚|头)|不讲卫生|不换袜子|体味|狐臭')
def _room_context(t):
    # Scope the claim to the appliance. A public laundry or a general
    # question about permission does not establish private possession.
    for m in _APPLIANCE66.finditer(t):
        span=t[max(0,m.start()-38):m.end()+38]
        if not _ROOM66.search(span):continue
        before=t[max(0,m.start()-22):m.start()]
        after=t[m.end():m.end()+24]
        if re.search('公共|公用|共享|洗衣房|扫码|家里|出租屋',before):continue
        claim=re.search('买了|买的|购置了|装了|配了|合资|平摊|凑钱|自带|集资|合买|合购|众筹|一起买|宿舍里有|寝室里有',before) or re.search('均摊|平摊|大家都[aA]|[aA]了|凑钱|一起付|一起出|每人出|搬进宿舍|装在寝室',after)
        if claim and not re.search('能不能|让不让|可不可以|能否|允许吗|可以.{0,10}吗',span):return True
    return False

@_cache(maxsize=50000)
def _contexts(text,day,local,kind,city):
    t=_ud.normalize('NFKC',re.sub(r'\s+','',text))
    blocks=[];checks=[]
    if not local:
        if _room_context(t):blocks.append('通用素材预设宿舍允许自购或安装电器，缺少本校依据')
        if _FIELD.search(t) and _ROLE.search(t):blocks.append('通用素材强绑定专业实践')
        if _SCHOOL_CONTEST.search(t):blocks.append('未证实本校存在该具体赛事')
        if _SEAT.search(t) and re.search('四级|六级|四六级|CET[46]',t,re.I):blocks.append('考位供给和抢报日期未经本校核实')
        for match in _VISIT.finditer(t):
            if match['city']!=city:
                (blocks if city else checks).append('来访目的地'+match['city']+'与本校所在地不匹配或未核实')
    if kind!='anonymous' and (_PRIV.search(t) or (re.search('室友|舍友|同寝|同宿',t) and _PERSONAL66.search(t))):checks.append('涉及室友隐私或感情纠纷，须匿名复审')
    m=day.month
    clauses=[]
    for p in re.split(r'[。！？!?；;]|但是|不过|然而|，(?=今天|现在|明天|下周)',t):
        if not p:continue
        past=re.search('去年|前年|以前|回忆|那年|当时|上学期|上个学期|大一那',p) and not re.search('今天|现在|这次|刚刚|眼下',p)
        if '每年运动会' in p:p=p.replace('每年运动会','历年活动')
        if _PRIV.search(t):p=re.sub(r'现在开学(?=男生|女生|他|她)','后来',p)
        if not past:
            if re.search(r'(延迟|推迟|延期|延后)(开学|返校)|(开学|返校)(将|要|会)?(延期|推迟|延迟)',p):
                (checks if local and m in (2,3,8,9) else blocks).append('延期需有当期校历变动依据')
            if re.search('运动会|校运会',p) and not re.search('明年|下学期|每次|一般|往年|每年',p):
                if m not in (4,5,6,9,10) and not re.search('热|晒',p):blocks.append('运动会场景超出常见校历窗口')
            for token,months in [('暑',(5,6,7,8)),('寒',(12,1,2))]:
                if re.search(token+'[假期]',p) and m not in months and not re.search('寒暑假|明年|下学期|每年|往年|每逢|打算提前|去年|上个暑假|上个寒假',p):
                    if re.search('实习|实训|跟岗|旅游|出行|出国|来.{1,4}走走|带.{1,5}来|就要走',p):blocks.append(token+'期活动与当前月份不符')
            for x in re.finditer(r'(十一|十二|十|[一二三四五六七八九]|1[012]|0?[1-9])月(?:底|初|中旬|上旬|下旬|\d+日)?(?:马上|很快|就|快)(?:要|得|走|出发|开始|结束|截止)',p):
                a=x[1];month=int(a) if a.isdigit() else ' 一二三四五六七八九十'.find(a) if len(a)==1 else {'十一':11,'十二':12}[a]
                if (month-m)%12>1:blocks.append('临近事件措辞与目标月份相距过远')
            if '放假' in p and not re.search('每次放假|偶尔放假|每逢放假|平时放假|一到放假|每年放假',p):
                if re.search('放假.{0,12}(无聊|发霉|待腻|呆腻|长草|闲疯|在家.{0,5}几天了)',p):
                    if m not in (1,2,7,8):blocks.append('持续居家长假与当前月份不符')
                elif re.search('放假.{0,10}(干什么|干嘛|做什么|怎么过|去哪玩|做啥|干啥|去哪儿|有什么安排|怎么安排)',p):
                    if day.weekday()<5 and m not in (1,2,7,8) and (m,day.day) not in ((1,1),(5,1),(10,1),(10,2),(10,3)):
                        checks.append('普通工作日，需核实是否实际放假')
                    p=p.replace('放假','休息')
            if re.search('之前一直.{0,12}今天突然.{0,10}(考研|考公)',p):p=p.replace('今天突然','突然')
        p=re.sub(r'(每次|偶尔|每逢|平时|一到|每年)放假',r'\1休息',p)
        p=re.sub(r'(?:自从|自|从)开学(?:以来|来|到现在|至今)','一直',p)
        p=re.sub(r'之前刚开学|当初刚开学','当初',p)
        if _PRIV.search(t):p=re.sub(r'现在开学(?=男生|女生|他|她)','后来',p)
        clauses.append(p)
    return tuple(blocks),tuple(checks),'。'.join(clauses)
