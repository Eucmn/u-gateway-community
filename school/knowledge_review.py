"""Conservative validity recommendations for school knowledge candidates."""
from datetime import date, datetime, timedelta
import json
import re
import time

import knowledge_freshness as freshness
import knowledge_evidence as evidence

FULL_DATE = re.compile(r'(?<!\d)(20\d{2})\s*(?:年\s*|[-/.])(\d{1,2})\s*(?:月\s*|[-/.])(\d{1,2})(?:\s*[日号])?(?!\d)')


def recommendation(item, day=None):
    day = day or freshness.today()
    question, answer = item.get('q',''),item.get('a','')
    source=(item.get('snapshot') or {})
    scope_text=question+' '+answer+' '+' '.join(x.get('quote','') for x in item.get('evidence',[]))
    if str(source.get('id','')).isdigit():scope_text+=' '+source.get('content','')
    if evidence.TEMPORARY.search(scope_text):
        stamp=evidence.timestamp(source.get('published_at'))
        if stamp and re.search(r'今天|今日|今晚|明天|明晚|昨天|昨日',scope_text):
            origin=datetime.fromtimestamp(stamp,evidence.TZ).date()
            offsets={int(bool(re.search(r'明天|明晚',scope_text)))-int(bool(re.search(r'昨天|昨日',scope_text)))}
            # Multiple relative days or additional explicit dates need human verification.
            types=sum(bool(re.search(p,scope_text)) for p in [r'今天|今日|今晚',r'明天|明晚',r'昨天|昨日'])
            if types==1 and not FULL_DATE.search(scope_text):
                end=(origin+timedelta(days=next(iter(offsets)))).isoformat()
                return {'mode':'dated','label':'已过期' if end<day else '短期有效','start':end,'end':end,'expired':end<day,'reason':'临时状态，仅适用于来源发布时指向的日期'}
        return {'mode':'unverified','label':'时效待核实','reason':'临时状态不能作为长期资料，请核实适用日期'}
    if item.get('category')=='课程学习' and re.search(r'平时分|期末分|评分|占比|考核',question+' '+answer):
        return {'mode':'unverified','label':'本期时效待核实','reason':'课程考核安排需核实老师、课程及适用学期'}
    if not freshness.needs_dates(question,answer):
        return {'mode':'permanent','label':'长期有效','reason':'原文未限定适用时间'}
    dates = set()
    if freshness.SCHEDULE.search(question+' '+answer):
        source_text=(item.get('snapshot') or {}).get('content','')+' '+' '.join(x.get('quote','') for x in item.get('evidence',[]))
        source_dates = {tuple(map(int,match)) for match in FULL_DATE.findall(source_text)}
        for year,month,number in FULL_DATE.findall(answer):
            try:
                parts=int(year),int(month),int(number)
                if parts in source_dates:
                    dates.add(date(*parts).isoformat())
            except ValueError:
                continue
    if len(dates)==1:
        end=dates.pop()
        return {'mode':'dated','label':'已过期' if end<day else '本期有效',
                'start':min(day,end),'end':end,'expired':end<day,'reason':'具体排期，仅适用至原文所列日期'}
    return {'mode':'unverified','label':'时效待核实','reason':'涉及时间，原文未能确认唯一的完整日期'}


def audit(con,circle,item,action):
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle,'knowledge',int(time.time()),json.dumps(
                    {'action':action,'question':item['q'],'source':item['source'],'result':'完成'},ensure_ascii=False)))


def queue(con,circle):
    day=freshness.today()
    rows=con.execute('SELECT id,feed,value,state,created FROM knowledge_candidates WHERE circle=? AND state=? ORDER BY created DESC,rowid DESC',(circle,'pending'))
    items=[]
    expired=[]
    for uid,feed,raw,state,created in rows:
        value=json.loads(raw)
        rec=recommendation(value,day)
        if rec.get('expired'):
            expired.append((uid,value))
        else:
            items.append(dict(value,id=uid,feed=feed,state=state,created=created,recommendation=rec))
    for uid,value in expired:
        result=con.execute("UPDATE knowledge_candidates SET state='expired' WHERE circle=? AND id=? AND state='pending'",(circle,uid))
        if result.rowcount:
            audit(con,circle,value,'候选资料已过期')
    history=[dict(q=json.loads(raw)['q'],state=state) for raw,state in con.execute(
        "SELECT value,state FROM knowledge_candidates WHERE circle=? AND state IN ('rejected','expired') ORDER BY rowid DESC LIMIT 20",(circle,))]
    return {'items':items[:100],'pending_count':len(items),'review_history':history}


def approval(body, value):
    rec=recommendation(value)
    if rec.get('expired'):
        raise ValueError('这条资料所列日期已过，请刷新待审核列表')
    if not body.get('auto_validity'):
        return body
    if rec['mode']=='unverified':
        raise ValueError('这条资料的日期还需核实，请用「编辑」填写后通过')
    return {**body,'validity_mode':rec['mode'],'valid_from':rec.get('start',''),'valid_until':rec.get('end','')}
