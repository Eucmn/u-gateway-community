"""Account-local identity facts inferred deterministically from posts."""
import json
import re

import actor_preferences
import persona_consistency as consistency

FIELDS=('grade','gender','relationship')
GRADE=r'大[一二三四]|研究生'
PATTERNS={
 'grade':((re.compile(r'(?:^|[，,。！!、\s])(?P<v>'+GRADE+r')(?:了|狗|新生\b|的我)|(?:我(?:现在|目前|今年|才|已经)?(?:是|读|在读)?|本人(?:是|目前|现在)?)(?P<w>'+GRADE+r')'),None),),
 'gender':(
  (re.compile(r'(?<!隔壁)(?:我们|我的|我在|我是|本人是)?(?:女生宿舍|女寝)|(?:我|本人)(?:是|身为)(?:个)?女(?:生|孩子)|(?:我|本人).{0,4}(?:生理期|来例假)|^(?:生理期|找男朋友)(?![的])'),'female'),
  (re.compile(r'(?<!隔壁)(?:我们|我的|我在|我是|本人是)?(?:男生宿舍|男寝)|(?:我|本人)(?:是|身为)(?:个)?男(?:生|孩子)|^找女朋友(?![的])'),'male'),
  (re.compile(r'(?:我|本人)(?:想|要|想要|好想)(?:找|交)个?男朋友'),'female'),
  (re.compile(r'(?:我|本人)(?:想|要|想要|好想)(?:找|交)个?女朋友'),'male'),
 ),
 'relationship':(
  (re.compile(r'(?:我|本人)(?:一直|目前|现在|还是)?(?:是)?单身|(?:我|本人)(?:还|一直)?没有[男女]朋友'),'single'),
  (re.compile(r'我(?:自己)?的?[男女]朋友|我(?:已经|现在|目前)?有[男女]朋友'),'partnered'),
 ),
}
NARRATIVE=actor_preferences.NARRATIVE
QUERY=actor_preferences.QUERY
POST_STAMP="COALESCE(json_extract(value,'$.published_at'),json_extract(value,'$.submitted_at'),created)"
def extract(text):
    return consistency.extract_anchors(text)


def schema(con):
    consistency.schema(con)


def table(con,name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())

def reset(con,circle,actor,at):
    return consistency.reset_anchors(con,circle,actor,at)


def learn(con,circle,actor,facts,at):
    return consistency.save_anchors(con,circle,actor,facts,at)


def anchors(con,circle,actor):
    return consistency.load_anchors(con,circle,actor)


def conflicts(facts,known):
    hit=consistency.field_conflict(facts,known)
    return {hit[0]:(hit[1],hit[2])} if hit else {}


def compatible(con,circle,actor,facts,exclude=''):
    known,cutoff=anchors(con,circle,actor)
    if conflicts(facts,known):return False
    # Reservations are guards, not learned facts. A timeout cannot authorize a contradictory retry.
    if facts:
        for raw,state in con.execute(f"""SELECT value,state FROM posting_queue
            WHERE circle=? AND actor=? AND kind='normal' AND id!=? AND state IN ('submitting','unknown')
            AND COALESCE(json_extract(value,'$.submitted_at'),created)>=?""",(circle,str(actor),exclude,cutoff)):
            if state=='submitting' or conflicts(facts,extract(json.loads(raw).get('content'))):
                return False
    return True

def choose_actor(con,circle,actors,facts,eligible,exclude=''):
    return next((actor for actor in actors if eligible(actor) and compatible(con,circle,actor,facts,exclude)),None)

def pick(con,circle,actor,users,text,kind,day,limit,board,admin,muted,
         *,exclude='',reserved=False,pinned=False):
    import actor_preferences
    import boost_accounts
    import post_schedule
    if kind=='anonymous':
        return actor
    facts=extract(text)
    if actor==str(admin):
        return actor if pinned else None
    if not facts:
        return actor
    ids={str(user['userId']) for user in users}
    # A different account may not inherit a protected board assignment.
    row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='move'",(circle,)).fetchone()
    protected=(json.loads(row[0]).get('boards',{}).get(str(board),{}).get('protected') if row else False)
    choices=[actor] if pinned or protected else [actor,*sorted(ids-{actor,str(admin)})]
    genders={}
    if table(con,'actor_genders'):
        genders=dict(con.execute('SELECT identity,gender FROM actor_genders WHERE circle=?',(circle,)))
    quota_sql=post_schedule.QUOTA_RESERVED_SQL if reserved else post_schedule.QUOTA_SENT_SQL
    def eligible(uid):
        if uid not in ids or (kind=='normal' and uid in muted):
            return False
        if not actor_preferences.compatible(text,genders.get(uid)):
            return False
        # 换号后同样必须通过四态互斥，不能把冲突状态带到另一个账号。
        if actor_preferences.check_state_conflict(con,circle,uid,text,kind=kind,exclude_job=exclude):
            return False
        cap=limit if kind=='anonymous' else (boost_accounts.cap(con,circle,uid) or 3)
        count=con.execute(f"SELECT count(*) FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind=? AND id!=? AND ({quota_sql})",(circle,uid,day,kind,exclude)).fetchone()[0]
        return count<cap
    return choose_actor(con,circle,choices,facts,eligible,exclude)

