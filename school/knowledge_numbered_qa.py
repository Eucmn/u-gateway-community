"""Preserve explicitly authored question/answer pairs as review candidates."""
import hashlib
import json
import re
import secrets
import time

import collector

PAIR = re.compile(
    r'^[ \t]*Q[ \t]*(\d{1,3})[ \t]*[.．、:：][ \t]*([^\n]{1,500})\n[ \t]*A[ \t]*\1[ \t]*[.．、:：][ \t]*(.+?)(?=^[ \t]*Q[ \t]*\d+[ \t]*[.．、:：]|\Z)',
    re.M | re.S | re.I,
)


def enqueue(con, circle, uid, text, url):
    collector.schema(con)
    count = 0
    for match in list(PAIR.finditer(text))[:50]:
        question, answer = (part.strip() for part in match.groups()[1:])
        if not question or not answer or '\n' in question or len(question)>500 or len(answer)>4000:
            continue
        existing = con.execute(
            "SELECT 1 FROM knowledge_candidates WHERE circle=? AND feed GLOB ? AND json_extract(value,'$.q')=?",
            (circle,uid+'-*',question),
        ).fetchone()
        if existing:
            continue
        feed = uid+'-explicit-'+hashlib.sha256(question.encode()).hexdigest()[:16]
        value = {'q':question,'a':answer,'source':url,'snapshot':{'content':match[0].strip()},
                 'reason':'原文明确列出的问答，需核对时效与适用范围','confidence':1,'valid_until':''}
        cursor=con.execute('INSERT OR IGNORE INTO knowledge_candidates VALUES (?,?,?,?,?,?)',
                           (secrets.token_hex(12),circle,feed,json.dumps(value,ensure_ascii=False),'pending',int(time.time())))
        count+=cursor.rowcount
    return count
