"""Use verified applicability dates before treating school material as current."""
from datetime import date, datetime
import re
from zoneinfo import ZoneInfo

PILOT = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
SHANGHAI = ZoneInfo('Asia/Shanghai')
SCHEDULE = re.compile(r'考试|四六级|雅思|托福|考研|测验|测试|竞赛|报名|选课|补考|体测|放假|校历|缴费|招聘|讲座|开学|停课|停水|停电|活动')
TIMING = re.compile(r'什么时候|哪[一几]天|几月|几点|日期|时间|安排|截止|日程|开始|结束|20\d{2}|\d{1,2}\s*月|本学期|上学期|下学期|今年|去年|明年')
DATED = re.compile(r'20\d{2}\s*(?:年|[-/.])|\d{1,2}\s*月\s*\d{1,2}\s*(?:日|号)|本学期|上学期|下学期|今年|去年|明年')


def today():
    return datetime.now(SHANGHAI).date().isoformat()


def needs_dates(question, answer=''):
    text = question + ' ' + answer
    return bool(SCHEDULE.search(text) and TIMING.search(text) or DATED.search(text) or re.search(r'今天|今日|今晚|明天|明晚|昨天|昨日|临时|暂停|暂时|本周|这周|本次',text) or re.search(r'(?:课程|老师|学期).{0,30}(?:平时分|期末分|评分|占比)',text))


def schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS knowledge_validity(
        id TEXT NOT NULL,circle TEXT NOT NULL,mode TEXT NOT NULL,valid_from TEXT NOT NULL,
        valid_until TEXT NOT NULL,PRIMARY KEY(circle,id))''')


def load(con, circle):
    schema(con)
    return {uid: (mode, start, end) for uid,mode,start,end in con.execute(
        'SELECT id,mode,valid_from,valid_until FROM knowledge_validity WHERE circle=?',(circle,))}


def normalize(body, question, answer):
    mode = body.get('validity_mode') or ('unverified' if needs_dates(question,answer) else 'permanent')
    if mode not in {'permanent','dated','unverified'}:
        raise ValueError('请选择资料时效')
    if mode != 'dated':
        return mode,'',''
    try:
        start = date.fromisoformat(str(body.get('valid_from',''))).isoformat()
        end = date.fromisoformat(str(body.get('valid_until',''))).isoformat()
    except ValueError:
        raise ValueError('请填写完整的适用起止日期，包含年份') from None
    if end < start:
        raise ValueError('适用截止日期不能早于起始日期')
    years = set(re.findall(r'(20\d{2})(?:\s*年\s*\d{1,2}\s*月|[-/.]\d{1,2}[-/.]\d{1,2})', answer))
    if SCHEDULE.search(question+' '+answer) and len(years)==1 and not start[:4]<=next(iter(years))<=end[:4]:
        raise ValueError('答案里的年份与适用日期不一致，请核对原通知')
    return mode,start,end


def write(con,circle,uid,validity):
    schema(con)
    con.execute('INSERT OR REPLACE INTO knowledge_validity VALUES (?,?,?,?,?)',(uid,circle,*validity))


def describe(metadata, question, answer, day=None):
    mode,start,end = metadata or ('unverified' if needs_dates(question,answer) else 'permanent','','')
    day=day or today()
    status=mode
    if mode=='dated':
        status='expired' if day>end else 'future' if day<start else 'current'
    return {'validity_mode':mode,'valid_from':start,'valid_until':end,'validity_status':status}


def usable(info,question='',day=None):
    day=day or today()
    if info['validity_status']=='current':
        if needs_dates(question):
            years=re.findall(r'(?<!\d)(20\d{2})(?!\d)',question)
            target=years[0] if len(set(years))==1 else day[:4] if not years else ''
            if not years and ('去年' in question or '明年' in question):
                return False
            return bool(target and info['valid_from'][:4]<=target<=info['valid_until'][:4])
        return True
    return info['validity_status']=='permanent' and not needs_dates(question)
