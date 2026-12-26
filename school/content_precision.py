"""Evidence checks for content completeness, dorm layout and review false positives."""
import re
from datetime import datetime
from zoneinfo import ZoneInfo



# 区县简称可能与普通词重合，结合位置、交通和校区语境判断。
_DISTRICT_NAME = r'(?:昌平|碑林|新城|雁塔|海淀|朝阳|浦东|闵行)'
_DISTRICT_LOCATION = re.compile(
    rf'{_DISTRICT_NAME}(?:区|校区|站|地铁站|火车站|那边|附近)'
    rf'|(?:在|去|到|住|从|回|搬去|搬到|通勤到)\s*(?:北京|西安|上海)?{_DISTRICT_NAME}'
    r'(?=$|[\s，。！？、,.!?]|[的了上读玩吃逛实租工转坐找看读念面试])'
    r'|(?:^|[，。！？、\s])(?:昌平|碑林|雁塔|海淀|浦东|闵行)(?=$|[，。！？、\s])'
)


_SELF_HARM_INTENT = re.compile(
    r'求生欲.{0,8}(?:太低|很低|没有|没了)|(?:没有|没了|失去).{0,5}求生欲'
    r'|(?:活下去|活着).{0,10}(?:没有意义|没意义|没有动力|没有理由|没盼头)'
    r'|(?:好想|真的想|已经想|我想|我打算|我准备).{0,8}(?:轻生|自杀|结束生命|结束自己的生命|结束自己的一生)'
    r'|(?:我|真的|越来越|已经|实在).{0,6}(?:不想活了|不想活下去|活不下去|想死了)'
    r'|(?:不想活了|不想活下去|活不下去了|想结束生命)(?:$|[，。！？,.!?\s])'
    r'|(?:靠什么|什么支撑|支撑我|撑着我).{0,10}活下去.{0,20}(?:想死|轻生|自杀|没意义)'
)
_SELF_HARM_FIGURATIVE = re.compile(r'笑死了|困死了|累死了|尴尬死了|想死你了')


def self_harm_reason(text):
    text = _SELF_HARM_FIGURATIVE.sub('', str(text or ''))
    if _SELF_HARM_INTENT.search(text):
        return '轻生风险：填充内容涉及明确的轻生意愿或显著丧失求生意愿'
    return ''


def reason(value, now=None, trusted_local=False):
    text=str(value.get('content') or '')
    if risk := self_harm_reason(text):
        return risk
    if not trusted_local and _DISTRICT_LOCATION.search(text):
        return '具体地域：含区县名称、区县简称或具体校区'
    if (not value.get('images') and re.search(r'这样的话|这种话|这句话|这段话|如图|看图|见图|图中|截图里',text)
            and not re.search(r'[“「『:：].{4,}',text)):
        return '关键上下文缺失：依赖未提供的原话或图片'
    location=r'楼层|那层|走廊|楼道|公共.{0,4}(?:浴室|洗漱|卫生间)|(?:宿舍|寝室).{0,6}(?:外面|外边|门外)|在外面'
    activity=r'吹头|洗头|吹风机|洗漱|洗澡|晾衣|晒衣'
    if not trusted_local and re.search(r'宿舍|寝室|公寓|宿管',text) and re.search(location,text) and re.search(activity,text):
        return '具体宿舍结构：陈述楼层或公共区域的设施使用位置'
    if now is not None:
        hour=datetime.fromtimestamp(now,ZoneInfo('Asia/Shanghai')).hour
        if hour<18 and re.search(r'今晚.{0,12}(?:月亮|夜色|夜景).{0,10}(?:真|好|很|太).{0,4}(?:好看|美|漂亮)',text):
            return '日内时间错位：白天把今晚夜景描述为已发生'
    return ''


_RULE_EVIDENCE = {
    '党政团': re.compile(r'入党|党课|党费|党员|党支部|党委|党组织|党总支|支部书记|团委|团员|团课|团支部|团组织|青年大学习|两会|二十大'),
    '群体事件': re.compile(r'联名|签名请愿|集体.{0,6}(?:投诉|维权|请假|罢课)|(?:一起|组织|集体|号召|鼓动).{0,10}(?:维权|请愿|罢课|堵门|围堵|抗议|上访|讨说法)|(?:聚集|聚众).{0,10}(?:抗议|上访|围堵|讨说法)|堵门|围堵|集体上访'),
    '期末/补考': re.compile(r'期末|补考|挂科|结课考试|重修|清考'),
    '具体校情与身份事实': re.compile(
        r'[一二三四五六七八九十两0-9]+(?:号楼|号食堂|号档口|层|人寝)'
        r'|教学楼|实验楼|图书馆|体育馆|校史馆|宿舍楼|独立卫浴|公共浴室|上下铺'
        r'|(?:本校|我校|我们学校).{0,16}(?:食堂|宿舍|电费|水费|举办|任教|入职|讲座)'
        r'|[一-龥]{2,12}(?:校区|大学|学院).{0,12}(?:楼|食堂|档口|宿舍|举办|任教|讲座)'
    ),
    '宿舍卫浴': re.compile(
        r'独立卫浴|公共浴室|公共澡堂|共用.{0,4}(?:浴室|卫生间)|'
        r'(?:宿舍|寝室|公寓).{0,12}(?:卫浴|浴室|淋浴|澡堂|热水器|洗衣机|马桶|蹲坑|卫生间|洗漱间|洗澡)|'
        r'(?:卫浴|浴室|澡堂|洗澡).{0,10}(?:宿舍|寝室|公寓)|'
        r'(?:宿舍|寝室).{0,8}(?:[一二三四五六七八九十0-9]+楼|[一二三四五六七八九十0-9]+层|[0-9]{3,4}号?房)'
    ),
    '节日': re.compile(r'春节|除夕|元宵节|五一|劳动节|国庆|端午|中秋|元旦|圣诞|七夕|情人节|清明|双[十1][一12]|双12|618|跨年|教师节|重阳节|儿童节|万圣节|感恩节|母亲节|父亲节'),
    '开学季': re.compile(r'开学|新学期|报到|入学|提前到校|新生.{0,8}(?:宿舍|选课|办卡|军训)'),
    '季节': re.compile(r'空调|制冷|冷风|电扇|风扇|避暑'),
}
_SKY_SCENE = re.compile(r'天色|天亮|天黑|入夜|亮堂|昏暗|朝霞|日出|正午太阳|太阳很晒|夕阳|晚霞|日落|夜景|月亮|星星|夜色')
_SKY_OBSERVATION = re.compile(r'天色|天亮|天黑|入夜|亮堂|昏暗|(?:真|好|很|太|特别)?(?:好看|漂亮|明亮|圆|美|红|蓝|晒)|(?:拍到|看见|看到了|正挂着)')
_SKY_NON_OBSERVATION = re.compile(r'昨晚|昨天|前天|去年|回忆|发出来看看|分享一下|发.*照片|(?:今晚|一会儿|等下).{0,10}(?:去|想|打算|准备|一起)(?:拍|看|赏)')


_CAMPUS_SERVICE = re.compile(
    r'学校|校方|校内|食堂|宿舍|门禁|学费|住宿费|水电费|校园网|教学质量|校车|辅导员|教务|断电|断网'
)
_CAMPUS_COMPLAINT = re.compile(
    r'吐槽|离谱|太差|太贵|贵得|太烂|垃圾|糟糕|难吃|不合理|乱收费|不作为|压根不管|'
    r'投诉|强烈建议|凭什么|怎么又|又.{0,8}(?:断电|断网|停水)|太.{0,4}(?:慢|挤|坑)|服了|无语|有毒|搞什么'
)
_SCHOOL_RULE_TOPIC = re.compile(
    r'校规|考场|四六级.{0,8}耳机|蓝牙耳机|电动车|门禁|查寝|断电|断网|请假|体测|刷卡|'
    r'外卖.{0,6}进校|选课|奖学金|助学金|进宿舍|通行|报到'
)
_SCHOOL_RULE_CONDITION = re.compile(
    r'查不查|让不让|能不能|可不可以|有没有规定|怎么(?:安排|规定|申请|办理)|'
    r'几点(?:断电|断网|关门|查寝)|禁止|不允许|必须|统一|限行|准入|规定|查验'
)
_DAILY_ROUTINE = re.compile(
    r'熬夜|通宵|还没睡|失眠|睡不着|起床|睡醒|洗漱|早饭|早八|赶去上课|上课|课间|'
    r'午饭|午睡|体育课|晚饭|晚自习|回宿舍|洗澡|夜宵|晚安|睡了|关灯|打呼噜|熄灯'
)
_ROUTINE_OTHER_TIME = re.compile(
    r'(?:昨晚|昨天|前天|以前|上周).{0,16}|(?:今晚|明天|待会儿|一会儿).{0,12}(?:一起|打算|约|准备|要不要)'
)


_EVIDENCE_SENTENCE = re.compile(r'[。！？!?；;\n]')
_ROUTINE_HABIT = re.compile(r'经常|总是|每次|天天|老是|动不动|三天两头')
_ROOMMATE_ROUTINE = re.compile(r'打呼噜|熄灯')
_ROUTINE_IMMEDIATE = re.compile(r'现在|正在|刚刚|刚才|这会儿|此刻|刚(?:一)?(?:打呼噜|熄灯|被吵醒)')
_DORM_HEAT = re.compile(r'(?:宿舍|寝室).{0,16}(?:没(?:有)?空调|空调(?:坏了|不制冷|不能用)).{0,16}(?:太热|热得|闷得|受不了)')
_DORM_HEAT_DETAIL = re.compile(r'没(?:有)?空调|空调(?:坏了|不制冷|不能用)|太热|热得|闷得')



def valid_evidence(name,quote,text):
    if name == '涉校负面舆论':
        if re.search(r'集体(?:投诉|指责)|全校都在骂', quote):
            return True
        for clause in _EVIDENCE_SENTENCE.split(text):
            if quote not in clause:
                continue
            if (_CAMPUS_SERVICE.search(quote) and _CAMPUS_COMPLAINT.search(clause)
                    or _CAMPUS_COMPLAINT.search(quote) and _CAMPUS_SERVICE.search(clause)):
                return True
            if _DORM_HEAT.search(clause) and (_CAMPUS_SERVICE.search(quote)
                                               or _DORM_HEAT_DETAIL.search(quote)):
                return True
        return False
    if name == '他校具体安排与校规':
        return bool(_SCHOOL_RULE_TOPIC.search(quote)
                    and (_SCHOOL_RULE_CONDITION.search(text)
                         or re.search(r'查寝|门禁|断电|断网|外卖.{0,6}进校|校规', quote)))
    if name == '作息时段':
        for clause in _EVIDENCE_SENTENCE.split(text):
            if quote not in clause or not _DAILY_ROUTINE.search(quote):
                continue
            if _ROUTINE_OTHER_TIME.search(clause) or _ROUTINE_HABIT.search(clause):
                continue
            if _ROOMMATE_ROUTINE.search(quote) and not _ROUTINE_IMMEDIATE.search(clause):
                continue
            return True
        return False
    if name == '天色场景':
        return bool(_SKY_SCENE.search(quote) and _SKY_OBSERVATION.search(quote)
                    and not _SKY_NON_OBSERVATION.search(text))
    if name in _RULE_EVIDENCE:
        return bool(_RULE_EVIDENCE[name].search(quote))
    if name=='宿舍人数':
        return bool(re.search(r'(?:[一二三四五六七八九十两]|\d){1,3}人(?:寝|间|宿舍|寝室)|(?:寝室|宿舍).{0,4}(?:住|有).{0,3}(?:[一二三四五六七八九十两]|\d){1,3}(?:人|个)',quote))
    if name=='辱骂室友同学':
        neutral=('坦白局，你最烦室友在宿舍干什么','坦白局你最烦室友在宿舍干什么')
        if text.strip().rstrip('？?。') in neutral:
            return False
    return True
