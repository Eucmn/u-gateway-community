"""Evidence gates for useful campus knowledge; never learns an unanswered question."""
import datetime
import hashlib
import json
import re
import time
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Shanghai')
VERSION = 2
TOPIC = re.compile(r'奖学金|助学金|宿舍|网络|宽带|教材|专业|学费|住宿费|洗衣|饮水|热水|校车|公交|奖助|证书|图书|报到|毕业|学籍|学位|快件|开门|关门|营业|开放|开到|几点|时间|在哪|哪里|地点|地址|路线|怎么走|如何|流程|办理|补办|预约|申请|报修|缴费|规定|通知|公告|选课|课程|老师|教学|学分|平时分|期末|占比|考试|报名|放假|校历|图书馆|打印|澡堂|食堂|餐厅|校医院|快递|门禁|校区|操场|校园卡')
PERSONAL = re.compile(r'(?:借|租|求购).{0,12}(?:计算器|充电器|自行车|电动车)|丢.{0,4}鞋|鞋.{0,4}丢|(?:转让|出售|求购).{0,20}(?:元|块钱|私聊|有意|价格)|拼单|搭子|分手|舍友.{0,8}(?:吵|不洗)')
AD = re.compile(r'加.{0,4}(?:微信|vx|v信)|扫码.{0,6}(?:下单|购买|领取)|优惠券|团购|代刷|接单|私信.{0,6}(?:价格|购买|下单)|推广|软广')
NO_ANSWER = re.compile(r'(?:原帖|帖子|原文|评论|来源).{0,35}(?:未提供|没有提供|未说明|没有说明|未明确|没有明确|未给出|没有给出|未提及)|(?:位置|时间|信息|渠道).{0,10}(?:未在|不在).{0,12}(?:说明|提供)|暂无.{0,8}(?:答案|信息)|无法(?:确定|确认|得知)|不知道|仅(?:表达|描述|提出).{0,25}(?:困扰|问题|求助)|但未提供')
AI_TEXT = re.compile(r'AI\s*回复|人工智能.{0,5}(?:生成|回复)|基于圈子动态及评论总结生成|我是.{0,5}(?:AI|机器人)')
TEMPORARY = re.compile(r'今天|今日|今晚|明天|明晚|昨天|昨日|临时|暂停|恢复开放|暂时|本周|这周|本次')
ALLOWED = {'地点路线','开放时间','办事流程','课程学习','通知安排','设施服务'}
ACCESS_ANECDOTE = re.compile(r'(?:校园卡|学生卡).{0,15}(?:朋友|给他|给她)|(?:朋友|给他|给她).{0,15}(?:校园卡|学生卡)|代刷|代扫|帮.{0,8}扫脸|保安.{0,8}不(?:拦|管)')
VENT = re.compile(r'树洞|表白墙|表白|征友|找对象|处对象|CPDD|扩列|分手|失恋|吵架|宿舍关系|舍友.{0,8}(?:吵|矛盾|不洗|打呼)|想家|破防|emo|心情|孤独|寂寞|吐槽|气死|烦死|崩溃|难受|伤心|喜欢的人|暗恋|恋爱|情绪|发泄|忍着|别说了')
JOKE = re.compile(r'楼梯间|自己悟|你猜|问就是|懂的都懂|笑死|哈哈哈|离谱|绝了|很难评|建议退学|退学吧|重生|穿越|下辈子|买彩票|自己想办法|自己找找|随便|都可以|看你')
TRANSACTION = re.compile(r'二手|闲置|转让|求购|出售|出闲置|拼车|拼单|兼职|招聘|代课|代写|代拿|代取|有偿|跑腿|广告|推广|私聊|有意者|加.{0,4}(?:微信|vx|v信)|扫码.{0,6}(?:下单|购买|领取)|优惠券|团购|(?:出|卖|收).{0,12}(?:自行车|电动车|书|票|卡|闲置)')
UNCERTAIN = re.compile(r'不清楚|不知道|不确定|不一定|可能|也许|大概|好像|估计|说不准|没准|应该吧|可能吧|看情况')
VAGUE_GUIDE = re.compile(r'问辅导员|问老师|问学院|去问|咨询一下|自己看|看官网|看通知|自己找')
CONCRETE = re.compile(r'\d|楼|馆|中心|办公室|窗口|系统|网址|公众号|小程序|周一|周二|周三|周四|周五|周六|周日|上午|下午|晚上|教学楼|图书馆|食堂|宿舍|快递|校医院|行政|教务|学院|学生处|一卡通|校园卡|电话|地址|入口|大门|开放|营业|时间|流程|材料|证件')


def empty_answer(text):
    text=str(text or '').strip()
    if not NO_ANSWER.search(text):return False
    # Keep substantive facts accompanied by a parenthetical limitation for review.
    def strip_note(match):
        return '' if NO_ANSWER.search(match.group(0)) else match.group(0)
    remainder=re.sub(r'[（(][^（）()]*[）)]',strip_note,text).strip(' ，,。.;；')
    if remainder!=text and len(remainder)>=6 and not NO_ANSWER.search(remainder):return False
    return True


def obvious_noise(post):
    text=str(post.get('content') or '')
    # General safety notices / institutional processes can mention the same words.
    if re.search(r'谨防|警惕|防骗|诈骗|补办流程|挂失流程|失物招领处|统一交到',text):return False
    return bool(PERSONAL.search(text) or AD.search(text) or VENT.search(text) or TRANSACTION.search(text))


def worth_reading(post):
    text = str(post.get('content') or '')
    return bool(TOPIC.search(text) and not obvious_noise(post))


def timestamp(value):
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if n > 10**12:
        n //= 1000
    return n if 946684800 < n < int(time.time()) + 86400 else 0


def schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS knowledge_followups(
        circle TEXT,feed TEXT,value TEXT,next_check INTEGER,expires INTEGER,
        PRIMARY KEY(circle,feed))''')


def remember(con, circle, post):
    """A bounded seven-day wait for new human answers, separate from candidates."""
    if not str(post.get('id','')).isdigit() or not worth_reading(post):
        return
    now = int(time.time())
    published = timestamp(post.get('published_at'))
    expires = (published or now) + 7*86400
    if expires <= now:
        return
    schema(con)
    con.execute('''INSERT INTO knowledge_followups VALUES(?,?,?,?,?)
        ON CONFLICT(circle,feed) DO UPDATE SET value=excluded.value,next_check=excluded.next_check''',
        (circle,str(post['id']),json.dumps(post,ensure_ascii=False),now+1800,expires))


def enrich(session, con, circle, post):
    post = dict(post)
    evidence = [{'id':'post','text':post.get('content',''),'at':timestamp(post.get('published_at'))}]
    comments = []
    status = 'unavailable'
    own = {str(getattr(session,'uid',''))}
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'personas' in tables:
        own.update(str(r[0]) for r in con.execute('SELECT identity FROM personas WHERE circle=?',(circle,)))
    # Close any write transaction before waiting on platform HTTP.
    con.commit()
    if session is not None:
        seen = set()
        score = 0
        status = 'ok'
        def add(node, depth=0):
            if depth > 3:
                return
            ident = str(node.get('commentId') or '')
            text = str(node.get('content') or '').strip()
            if (ident.isdigit() and ident not in seen and text and not AI_TEXT.search(text)
                    and str(node.get('userId') or '') not in own and not AD.search(text)):
                seen.add(ident)
                comments.append({'id':'comment:'+ident,'text':text[:1500],
                                 'at':timestamp(node.get('timeId'))})
            replies = node.get('replies') or {}
            children = replies.get('list',[]) if isinstance(replies,dict) else replies if isinstance(replies,list) else []
            for child in children[:20]:
                if isinstance(child,dict):
                    add(child, depth+1)
        for _ in range(2):
            r = session.core('/v8/comment/list',{'feed_id':str(post['id']),
                'stpl':'1,2,3,4,7,9,11,12,13,16','count':20,'page':1,'score':score})
            if r.get('status') != 100000:
                status = 'failed'
                break
            data = r.get('data') or {}
            for item in data.get('list') or []:
                if isinstance(item,dict):
                    add(item)
            info = data.get('pageInfo') or {}
            nxt = info.get('score')
            if not info.get('hasMore') or not nxt or nxt == score:
                break
            score = nxt
    evidence.extend(comments[:60])
    post.update(evidence=evidence,comments=comments[:60],comments_status=status,
                learning_policy=VERSION)
    return post


def digest(post):
    data = {k:post.get(k) for k in ('content','evidence','learning_policy')}
    return hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def validate(candidate, post, document=False):
    answer = str(candidate.get('answer') or '').strip()
    question = str(candidate.get('question') or '').strip()
    if candidate.get('should_keep') is False:
        return None
    quality = candidate.get('quality')
    if isinstance(quality,dict):
        if quality.get('should_keep') is False:
            return None
        if any(quality.get(flag) is False for flag in ('reusable_fact','specific_answer','not_joke_or_ad')):
            return None
    if not answer or empty_answer(answer) or AI_TEXT.search(answer):
        return None
    if VENT.search(question+' '+answer) or JOKE.search(question+' '+answer) or TRANSACTION.search(question+' '+answer):
        return None
    if UNCERTAIN.search(answer):
        return None
    if VAGUE_GUIDE.search(answer) and not CONCRETE.search(answer):
        return None
    if candidate.get('category') == '办事流程' and ACCESS_ANECDOTE.search(answer):
        return None
    if candidate.get('useful') is not True or candidate.get('category') not in ALLOWED:
        return None
    try:
        if float(candidate.get('confidence',0)) < .7:
            return None
    except (TypeError,ValueError):
        return None
    citations = candidate.get('evidence')
    sources = {x['id']:x for x in post.get('evidence',[])}
    if document:
        sources = {'post':{'id':'post','text':post.get('content',''),'at':0}}
    if not isinstance(citations,list) or not citations:
        return None
    verified = []
    for item in citations[:8]:
        if not isinstance(item,dict):
            return None
        source = sources.get(str(item.get('source_id') or ''))
        quote = str(item.get('quote') or '').strip()
        if not source or len(quote)<2 or quote not in source['text'] or NO_ANSWER.search(quote):
            return None
        # A question is not evidence that the requested service/fact exists.
        if re.search(r'[?？]|(?:吗|么|呢)\s*$|哪里|在哪|如何|怎么|几点|是否|能否|有没有|求问',quote):
            return None
        verified.append({'source_id':source['id'],'quote':quote,'at':source.get('at',0)})
    if not verified:
        return None
    return verified
