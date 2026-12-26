"""Delete a published filler post using its circle-scoped posting record."""
import json
import time
import post_retention

PROTECTED_REASON = '管理员发布的匿名帖，自动保护'
QUEUE_BATCH = 200


def _queue_map(con,circle,jobs):
    found={}
    jobs=[job for job in jobs if job]
    for start in range(0,len(jobs),QUEUE_BATCH):
        chunk=jobs[start:start+QUEUE_BATCH]
        marks=','.join('?' for _ in chunk)
        rows=con.execute("SELECT id,actor,kind,state,value FROM posting_queue "
                         "WHERE circle=? AND id IN (%s)"%marks,
                         (circle,*chunk)).fetchall()
        for row in rows:
            found[str(row[0])]=row
    return found


def queue_for_record(con,circle,record):
    row=con.execute("SELECT detail FROM events WHERE circle=? AND id=? AND category='posting'",
                    (circle,record)).fetchone()
    if not row:
        return None
    try:
        detail=json.loads(row[0])
    except (ValueError,TypeError):
        return None
    job=str(detail.get('job') or '')
    if not job:
        return None
    return con.execute("SELECT id,actor,kind,state,value FROM posting_queue WHERE circle=? AND id=?",
                       (circle,job)).fetchone()


def delete(session,con,circle,record):
    row=queue_for_record(con,circle,record)
    if not row:
        raise ValueError('删除失败：缺少本圈发布记录')
    job,actor,kind,state,raw=row
    data=json.loads(raw)
    feed=str(data.get('feed_id') or '')
    if not feed or state not in ('submitted','verified','unknown','deleted'):
        raise ValueError('删除失败：这条记录没有可删除的已发帖子')
    if state=='deleted':
        return {'state':'deleted'}
    try:
        result=post_retention.remove_for_patrol(session,con,circle,feed,job,actor,kind,'圈主在发帖记录手动删除')
    except Exception as exc:
        con.rollback()
        reason=str(exc) if isinstance(exc,ValueError) else '平台暂时无法确认删除，请稍后重试'
        raise ValueError('删除失败：'+reason) from exc
    status=str((result or {}).get('state') or '')
    if status=='protected':
        return {'state':'protected','reason':str((result or {}).get('reason') or PROTECTED_REASON)}
    if status not in ('deleted','missing'):
        con.rollback()
        raise ValueError('删除失败：平台结果不明，请刷新后核对')
    if status=='deleted':
        con.commit()
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle,'posting',int(time.time()),json.dumps({
                    'action':'手动删除帖子','result':'已删除','job':job,'feed_id':feed,
                    'actor_id':actor,'kind':kind,'content':data.get('content',''),
                    'reason':'圈主从发帖记录删除，保留当天发布额度'},ensure_ascii=False)))
    con.commit()
    return {'state':'deleted'}


def records(con,circle,rows,admin=''):
    result=[]
    admin=str(admin or '')
    protected=post_retention.protected_anonymous_feeds(con,circle,admin) if admin else set()
    parsed=[]
    jobs=[]
    for ident,at,raw in rows:
        try:
            data=json.loads(raw)
        except (ValueError,TypeError):
            parsed.append((ident,at,raw,None,''))
            continue
        job=str(data.get('job') or '') if isinstance(data,dict) else ''
        parsed.append((ident,at,raw,data,job))
        if job:
            jobs.append(job)
    queues=_queue_map(con,circle,jobs)
    for ident,at,raw,data,job in parsed:
        if data is None:
            result.append({'id':ident,'at':at,'detail':raw})
            continue
        try:
            queue=queues.get(job) if job else None
            if queue:
                _,actor,kind,state,value=queue
                post=json.loads(value)
                feed=str(post.get('feed_id') or '')
                if feed and state in ('submitted','verified','unknown','deleted'):
                    if state=='deleted':
                        data['deletable']=False
                        data['user_deleted']=True
                        data.pop('protected',None)
                        data.pop('protected_reason',None)
                    elif kind=='anonymous' and (str(actor)==admin or feed in protected):
                        data['deletable']=False
                        data['protected']=True
                        data['protected_reason']=PROTECTED_REASON
                        data.pop('user_deleted',None)
                    else:
                        data['deletable']=True
                        data.pop('user_deleted',None)
                        data.pop('protected',None)
                        data.pop('protected_reason',None)
            raw=json.dumps(data,ensure_ascii=False)
        except (ValueError,TypeError):
            pass
        result.append({'id':ident,'at':at,'detail':raw})
    return result

def deleted_points(con,circle):
    result={'normal_deleted_at':[],'anonymous_deleted_at':[]}
    for kind,raw in con.execute("SELECT kind,value FROM posting_queue WHERE circle=? AND state='deleted'",(circle,)):
        data=json.loads(raw)
        if data.get('feed_id') and kind in ('normal','anonymous'):
            at=int(data.get('published_at') or data.get('scheduled_at') or 0)
            if at:
                result[kind+'_deleted_at'].append(at)
    return result
