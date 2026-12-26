
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import filler_pause as fp
import sqlite3
"""Reviewed or automatic scheduling, legal windows, quotas and send reservations."""
import json,os,secrets,time,datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import actor_preferences
import free_model_queue
import activity,tasks,registry,material_store,post_schedule,anonymous_identity,anonymous_rotation,errlog,boost_accounts,model_client
TZ=ZoneInfo('Asia/Shanghai')
_BOOT_AT=int(time.time())
_RECOVERY_LIMIT=3
SUCCESS={'submitted','verified','unknown','submitting'}



class InvalidPostTarget(ValueError):
    pass


def _note(con,circle,uid,text):
    """发不出去时留一条记录。同一条任务同一个说法只记一次，不刷屏。"""
    row=con.execute('SELECT actor,kind,value FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
    if not row:return
    con.execute("UPDATE posting_queue SET value=json_set(value,'$.cancel_reason',?,'$.cancelled_at',?) "
                "WHERE circle=? AND id=? AND state='cancelled' "
                "AND COALESCE(json_extract(value,'$.cancel_reason'),'')=''",
                (text,int(time.time()),circle,uid))
    actor,kind,raw=row
    try:data=json.loads(raw)
    except Exception:data={}
    hit=con.execute("SELECT 1 FROM events WHERE circle=? AND category='posting' AND json_extract(detail,'$.job')=? AND json_extract(detail,'$.action')='发帖未完成' AND json_extract(detail,'$.reason')=? LIMIT 1",(circle,uid,text)).fetchone()
    if hit:return
    detail={'action':'发帖未完成','result':'未发布','content':text,'reason':text,'actor_id':str(actor),'kind':kind,'job':uid,'board':data.get('board_name'),'scheduled_at':data.get('scheduled_at')}
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps(detail,ensure_ascii=False)))

def occupied_slot(con,circle,kind,day,at,exclude=''):
    return con.execute(
        "SELECT id FROM posting_queue WHERE circle=? AND kind=? AND day=? AND id!=? "
        "AND json_extract(value,'$.planned_slot')=? "
        "AND (state IN ('submitting','submitted','verified','unknown') "
        "OR (state='scheduled' AND COALESCE(json_extract(value,'$.displaced'),0)=0) "
        "OR "+post_schedule.QUOTA_DELETED_SQL+") LIMIT 1",
        (circle,kind,day,exclude,at)).fetchone()


def manual_override(data):
    return data.get('force_send') is True and (data.get('manual_schedule_id') is not None or data.get('explicit_actor') is True)


def confirmed_manual_time(data, reason):
    approval=data.get('manual_time_confirmation')
    if not approval or not data.get('manual_schedule_id') or not reason:
        return False
    import hashlib
    return (approval['reason']==reason
            and approval['slot']==data.get('planned_slot')
            and approval['slot']==data.get('scheduled_at')
            and approval['digest']==hashlib.sha256(str(data.get('content') or '').encode()).hexdigest())


def schedule(con,circle,uid,now=None,planned_at=None,replace_job=None):
    now=int(now or time.time());row=con.execute('SELECT kind,value,state,actor FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
    if not row or row[2]!='pending_review':raise ValueError('此内容已处理，不重复排期')
    kind,value,_,actor=row;data=json.loads(value)
    if kind!='anonymous':
        _sc_err=actor_preferences.check_state_conflict(con,circle,actor,data.get('content'),kind=kind,now=planned_at or now,exclude_job=uid)
        if _sc_err:raise ValueError(_sc_err)
    # V0.96：敏感素材（尺度较大/瓜等）至少隔 3 天发一条——人工排期也照拦。
    # 这是第二道闸；第一道在素材入库时（强制匿名 + 离线人工审）。
    _src=str(data.get('material_source') or '')
    if _src and not manual_override(data):
        try:
            _sv=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,_src)).fetchone()
            if _sv and json.loads(_sv[0]).get('sensitive'):
                _last=con.execute("SELECT MAX(m.published) FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.published>0 AND json_extract(s.value,'$.sensitive')=1",(circle,)).fetchone()[0] or 0
                if now-_last<material_store.SENSITIVE_DAYS*86400:raise ValueError('敏感素材至少隔 %d 天发一条，这条先不排'%material_store.SENSITIVE_DAYS)
        except ValueError:
            raise
        except Exception:
            pass
    anchor=int(planned_at or data.get('planned_slot') or now)
    exact=bool(data.get('auto_schedule') and (planned_at or data.get('planned_slot')))
    def reject_exact(reason):
        material_store.release(con,circle,uid,reason=reason,force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
        mark_refill(con,circle,uid,data)
        _note(con,circle,uid,reason)
        con.commit()
        return {'state':'blocked','reason':reason}
    begin,end,_=post_schedule.window(kind,max(now,anchor))
    # 人工审核通过的稿子：先回它自己原来的位置，没有就插进今天剩余排期里最大的空档，
    # 都不行才顺延到下一个能发的时间点。这样不会一律堆到末尾。
    at=None
    for candidate in (planned_at,data.get('planned_slot')):
        if candidate and max(begin,now-60)<=int(candidate)<end:at=int(candidate);break
    if exact and at!=anchor:
        return reject_exact('自动发帖原排点不在可发送窗口，素材已退回')
    if exact and occupied_slot(con,circle,kind,post_schedule.window(kind,at)[2],at,uid):
        return reject_exact('同类原排点已有待发或提交记录，素材已退回')
    if at is None:
        left=max(now,begin)
        # 只看今天接下来三小时内的空档。今天还没排东西时，空档不能一路算到收工，
        # 否则一条刚审核的稿子会被排到半夜。
        right=min(end,left+3*3600)
        taken=sorted(int(json.loads(r[0]).get('scheduled_at') or 0) for r in con.execute(
            "SELECT value FROM posting_queue WHERE circle=? AND kind=? AND state='scheduled' AND id!=?",(circle,kind,uid)))
        marks=[left]+[x for x in taken if left<=x<right]+[right]
        best=None;gap=-1
        for i in range(len(marks)-1):
            if marks[i+1]-marks[i]>gap:gap=marks[i+1]-marks[i];best=(marks[i],marks[i+1])
        if best and gap>=300:at=best[0]+gap//2
    if at is None or not begin<=at<end:at,day=post_schedule.next_time(kind,now,0)
    else:day=post_schedule.window(kind,at)[2]
    if data.get('manual_schedule_id') is not None and (not planned_at or at!=planned_at or at<=now):
        raise ValueError('原时点已到，等待下一档')
    if replace_job is not None:
        import manual_schedule
        actor=con.execute('SELECT actor FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()[0]
        if data.get('manual_schedule_id') is None or at!=planned_at or not manual_schedule.replaceable(con,circle,replace_job,actor,kind,at,now):
            raise ValueError('原自动排期已变化，请刷新')
    fixed_slot=at
    # The queue is authoritative. A material row can keep a timestamp after cancellation.
    for _ in range(200):
        occupant=post_schedule.slot_occupant(con,circle,kind,day,at,uid,replace_job or '')
        if occupant is None:break
        if exact:
            return reject_exact('同类时点已有有效排期，素材已退回')
        if data.get('manual_schedule_id') is not None:
            raise ValueError('该时点刚被其他有效排期占用，请重新选择排期')
        occupied_at=con.execute("SELECT json_extract(value,'$.scheduled_at') FROM posting_queue WHERE id=?",
                                (occupant[0],)).fetchone()[0]
        at=max(at,int(occupied_at or at))+90
        begin,end,day=post_schedule.window(kind,at)
        if at<begin:at=begin+90
        elif at>=end:at,day=post_schedule.next_time(kind,at)
    else:
        raise ValueError('当前发布窗口没有可用排期时点')
    if (replace_job is not None or data.get('manual_schedule_id') is not None) and at!=fixed_slot:
        raise ValueError('原自动排期存在时间冲突')
    day=post_schedule.window(kind,at)[2]
    import subject_policy
    _,_time_issue=subject_policy.temporal_job(con,circle,data,at)
    if _time_issue:
        _temporal_remove(con,circle,uid,value,data,_time_issue,now)
        return {'state':'blocked','reason':_time_issue}
    _candidate={**data,'scheduled_at':at}
    _why='' if manual_override(data) else (subject_policy.valid_until_reason(con,circle,data,at)
          or subject_policy.topic_bucket_reason(con,circle,str(data.get('content') or ''),at,exclude_job=uid)
          or subject_policy.publish_reason(con,circle,data,at))
    if confirmed_manual_time(_candidate,_why):
        _why=subject_policy.assess(con,circle,data,now=at)['reason']
    if _why:
        material_store.release(con,circle,uid,reason=_why,force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
        _note(con,circle,uid,_why+'，发布前审核未通过，已取消并换下一条')
        con.commit()
        return {'state':'blocked','reason':_why}
    data.update(scheduled_at=at,reviewed=True)
    # Keep an unambiguous per-day actor sequence when reviewing old pending content.
    actor=con.execute('SELECT actor FROM posting_queue WHERE id=?',(uid,)).fetchone()[0]
    slot=con.execute('SELECT COALESCE(max(slot),-1)+1 FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind=? AND id!=?',(circle,actor,day,kind,uid)).fetchone()[0]
    con.execute("UPDATE posting_queue SET day=?,slot=?,value=?,state='scheduled' WHERE circle=? AND id=?",(day,slot,json.dumps(data,ensure_ascii=False),circle,uid))
    con.execute('UPDATE material_catalog SET scheduled=? WHERE circle=? AND job=?',(at,circle,uid))
    request=data.get('manual_schedule_id')
    if request is not None:
        import manual_schedule
        if not manual_schedule.assign(con,circle,request,uid):
            raise ValueError('这条素材的排期已变更，请刷新')
    if replace_job is not None:
        manual_schedule.displace_auto(con,circle,replace_job)
    return {'state':'scheduled','scheduled_at':at}

def handle(session,con,circle,body,key_path):
    import publisher
    publisher.schema(con);action=body.get('action','list')
    if action in ('list','get'):
        query='SELECT id,task,actor,day,kind,value,state,created FROM posting_queue WHERE circle=?'
        if action=='get':
            rows=con.execute(query+' AND id=?',(circle,str(body.get('id') or ''))).fetchall()
        else:
            offset=body.get('offset',0)
            if type(offset) is not int or offset<0 or offset>1000000:
                raise ValueError('分页位置无效')
            rows=con.execute(query+' ORDER BY created DESC,id DESC LIMIT 201 OFFSET ?',(circle,offset)).fetchall()
        items=[]
        for r in rows[:200]:
            data=json.loads(r[5])
            data.update(id=r[0],task=r[1],actor=r[2],day=r[3],kind=r[4],state=r[6],created=r[7])
            items.append(data)
        if action=='get':
            return {'item':items[0] if items else None}
        return {'items':items,'hasMore':len(rows)>200}
    if not registry.access(os.environ['HUYOU_SCHOOL'])['active']:raise ValueError('后台已停用或到期，请联系超级管理员')
    if action=='generate':return publisher.generate(session,con,circle,str(body.get('task','')),key_path)
    if action=='send_now':
        uid=str(body.get('id') or '');actor=str(body.get('actor') or '')
        row=con.execute('SELECT actor,kind,state FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
        if not row:raise ValueError('草稿不存在')
        if row[2]!='pending_review':raise ValueError('这条草稿已经处理过了')
        if row[1]=='normal' and (actor or str(row[0])) in tasks.muted_actors(con,circle):raise ValueError('这个账号已设为不参与自动发帖，先取消勾选再发')
        selected=actor or str(row[0])
        if fp.PAUSED and (row[1]!='anonymous' or not fp.admin(session,selected)):raise ValueError(fp.MESSAGE)
        actor_preferences.require_fixed_publisher(con,circle,session.uid,selected,row[1])
        con.execute("UPDATE posting_queue SET actor=?,value=json_set(value,'$.explicit_actor',json('true')) WHERE circle=? AND id=?",
                    (selected,circle,uid))
        now=int(time.time())
        schedule(con,circle,uid,now=now,planned_at=now)
        # 立即发送要绕开「还没到点」这道判断
        row=con.execute('SELECT value FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
        if row:
            data=json.loads(row[0]);data['scheduled_at']=now
            con.execute('UPDATE posting_queue SET value=? WHERE circle=? AND id=?',(json.dumps(data,ensure_ascii=False),circle,uid));con.commit()
        res=_publish(session,con,circle,uid,now,manual=True)
        _state=str((res or {}).get('state') or '')
        # 没发出去就把草稿退回「待发布」，并把原因告诉圈主，别让按钮点了没反应。
        if _state in {'paused','outside_window','not_due','actor_quota','anonymous_not_verified','skipped','cancelled','expired','spacing','persona_conflict'}:
            con.execute("UPDATE posting_queue SET state='pending_review' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
            con.commit()
            _msg={'paused':'自动发帖总开关是关着的，先到「自动发帖」页打开再点立即发送',
                  'outside_window':'现在不在发布时段内，到时段再发',
                  'not_due':'还没到排期时间',
                  'spacing':res.get('send_detail') or '同类帖子间隔过短，请稍后再发',
                  'actor_quota':'这个发布账号今天已到单账号上限，换一个账号再发',
                  'anonymous_not_verified':'匿名发帖能力没验证通过，这条发不出去',
                  'skipped':'对应素材状态不对，这条发不出去',
                  'persona_conflict':res.get('send_detail'),
                  'cancelled':'这条被安全检查或账号设置拦下了，已撤销',
                  'expired':'这条排期已过期，重新生成一次再发'}.get(_state,'这条没有发出去：'+_state)
            raise ValueError(_msg)
        return res
    uid=str(body.get('id',''));row=con.execute('SELECT state,value FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
    if not row:raise ValueError('内容不存在')
    if action in {'delete','reject'}:
        if row[0] not in {'pending_review','scheduled','rejected'}:raise ValueError('内容已提交或待核对，不能重复处理')
        con.execute("UPDATE posting_queue SET state='rejected' WHERE circle=? AND id=?",(circle,uid))
        # 拒掉/删掉也要把时点腾出来：标 refill=1，排期时会补新素材，保证条数不缩水。
        # displaced=1 是给 refill_slots 看的：这条已经作废，不算「还占着这个时点」。
        # 少了它，refill_slots 的 NOT EXISTS 会把这条行自己当成占用者，空位永远补不上。
        con.execute("UPDATE posting_queue SET value=json_set("
                    "value,'$.displaced',1,'$.refill',1,'$.planned_slot',"
                    "COALESCE(json_extract(value,'$.planned_slot'),json_extract(value,'$.scheduled_at'))) "
                    "WHERE circle=? AND id=?",(circle,uid))
        material_store.drop_fingerprint(con,uid)
        import content_usage
        # 审核不通过：素材回到素材库，标成不通过，不再被使用。
        # 删除草稿：素材还未发出，直接放回待发布，下次还能用。
        if action=='reject':
            con.execute("UPDATE material_catalog SET state='rejected',reason='审核未通过' WHERE circle=? AND job=?",(circle,uid))
        else:
            con.execute("UPDATE material_catalog SET state='pending',reason='',job=NULL,scheduled=NULL WHERE circle=? AND job=?",(circle,uid))
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'跳过待发布内容','job':uid,'result':'已跳过'},ensure_ascii=False)))
        # 本校改动先落库，再去释放跨校占位（共享库最多等 5 秒）。
        con.commit()
        content_usage.release(uid)
        return {'deleted':True} if action=='delete' else {'saved':True}
    if action!='approve':raise ValueError('操作无效')
    who=con.execute('SELECT actor,kind FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
    if who and who[1]=='normal' and str(who[0]) in tasks.muted_actors(con,circle):raise ValueError('这个账号已设为不参与自动发帖，先取消勾选再发')
    result=schedule(con,circle,uid)
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',int(time.time()),json.dumps({'action':'审核并排期','job':uid,**result},ensure_ascii=False)))
    return result

def trim_anonymous(con,circle,limit,now=None):
    """匿名日上限改小后，把当天多排的匿名草稿撤掉并退素材。"""
    now=int(now or time.time());limit=max(0,int(limit or 0))
    try:day=post_schedule.window('anonymous',now)[2]
    except Exception:day=datetime.datetime.now(TZ).date().isoformat()
    rows=con.execute("SELECT id,value FROM posting_queue WHERE circle=? AND kind='anonymous' AND day=? "
                     "AND state IN ('scheduled','pending_review') "
                     "ORDER BY COALESCE(json_extract(value,'$.scheduled_at'),created),created",(circle,day)).fetchall()
    used=len(post_schedule.cycle_sent(con,circle,'anonymous',now))
    removed=0
    for jid,raw in rows[max(0,limit-used):]:
        material_store.release(con,circle,jid,reason='匿名发帖今日已达到上限',force=True)
        con.execute("UPDATE posting_queue SET state='cancelled',value=json_set(value,'$.cancel_reason',?,'$.cancelled_at',?) WHERE circle=? AND id=?",
                    ('匿名发帖上限下调至 %s，已提交 %s 条'%(limit,used),now,circle,jid))
        _note(con,circle,jid,'匿名发帖今日已达到上限，这条已取消，素材已退回素材库')
        con.commit();removed+=1
    return removed


def filler_quiet_hours(now=None,kind=None):
    if kind=='anonymous':return False
    stamp = datetime.datetime.fromtimestamp(time.time() if now is None else now, TZ)
    return 1 <= stamp.hour < 5


def mark_refill(con,circle,uid,data):
    if data.get('auto_schedule') and data.get('planned_slot'):
        con.execute("UPDATE posting_queue SET value=json_set(value,'$.displaced',1,'$.refill',1) "
                    "WHERE circle=? AND id=? AND state='cancelled'",(circle,uid))


REFILL_LEAD=5*60  # 距发帖点不足 5 分钟就不再补位，空位就空着（圈主 2026-12-01 定）

def refill_slots(con,circle,kind,day,now,end,planned):
    """Reuse recently blocked points without moving the existing time axis.

    2026-12-01 起：只补「距发帖点还有 5 分钟以上」的空位。
    不足 5 分钟时，重新选材+生成+审核已经来不及，硬补只会发出超时或低质内容；
    这类空位不再补，就让它空着。
    """
    cutoff=max(now+REFILL_LEAD,0)
    used={slot['at'] for slot in planned}
    rows=con.execute("""
        SELECT MIN(actor),json_extract(value,'$.planned_slot') AS at
        FROM posting_queue q
        WHERE circle=? AND day=? AND kind=? AND state IN ('cancelled','rejected')
          AND json_extract(value,'$.refill')=1
          AND at>=? AND at<?
          AND NOT EXISTS (
              SELECT 1 FROM posting_queue h WHERE h.circle=q.circle AND h.day=q.day AND h.kind=q.kind
                AND h.state='cancelled' AND json_extract(h.value,'$.hide_vacancy')=1
                AND json_extract(h.value,'$.planned_slot')=json_extract(q.value,'$.planned_slot')
          )
        GROUP BY at ORDER BY at
    """,(circle,day,kind,cutoff,end))
    return [{'actor':actor,'at':at,'refill':True} for actor,at in rows
            if at not in used and not post_schedule.slot_occupant(con,circle,kind,day,at)]


def _persona_wait_or_skip(con,circle,uid,data,raw,now,manual):
    detail='没有可用且人设相容的账号，这条素材未发布'
    if manual:
        con.commit()
        return {'state':'persona_conflict','send_detail':detail}
    data.update(cancel_reason=detail,cancelled_at=now,refill=1)
    changed=con.execute("UPDATE posting_queue SET state='cancelled',value=? WHERE circle=? AND id=? AND state='scheduled' AND value=?",
                        (json.dumps(data,ensure_ascii=False),circle,uid,raw)).rowcount
    if changed:
        material_store.release(con,circle,uid,force=True,hold_until=now+1800,reason=detail)
        _note(con,circle,uid,detail)
    con.commit()
    return {'state':'cancelled','send_detail':detail}


def _should_use_admin_anon(setting, school_id):
    return (setting or {}).get('anonymous_use_admin') is True


def _move_anonymous_actor(con,circle,uid,day,kind,raw,previous,actor):
    # SQLite serializes this UPDATE, including its slot lookup, with other writers.
    return con.execute("""UPDATE posting_queue SET actor=?,slot=(
        SELECT COALESCE(MAX(slot),-1)+1 FROM posting_queue
        WHERE circle=? AND actor=? AND day=? AND kind=?)
        WHERE circle=? AND id=? AND day=? AND kind=? AND state='scheduled' AND value=? AND actor=?""",
        (actor,circle,actor,day,kind,circle,uid,day,kind,raw,previous)).rowcount


def _fallback_anonymous_actor(con,circle,uid,day,raw,actor,admin,users,reason,now):
    if fp.PAUSED:return None
    muted={str(value) for value in tasks.muted_actors(con,circle)}
    candidates=list(dict.fromkeys(str(user['userId']) for user in users
                                  if user.get('userId') and str(user['userId'])!=admin
                                  and str(user['userId']) not in muted))
    if len(candidates)<3:
        return None
    chosen=actor if actor in candidates else candidates[0]
    if chosen!=actor and not _move_anonymous_actor(con,circle,uid,day,'anonymous',raw,actor,chosen):
        return ''
    detail={'action':'管理员匿名回落填充号','reason':reason,'actor_id':chosen,'job':uid}
    con.execute(
        "INSERT INTO events(circle,category,at,detail) SELECT ?, 'posting', ?, ? WHERE NOT EXISTS "
        "(SELECT 1 FROM events WHERE circle=? AND category='posting' AND json_extract(detail,'$.job')=? "
        "AND json_extract(detail,'$.action')='管理员匿名回落填充号')",
        (circle,now,json.dumps(detail,ensure_ascii=False),circle,uid))
    return chosen


def retry_anon_charges(con,circle,now=None):
    """Direct mode has no proxy charges to settle."""
    return None


def _b2_replace_before_send(session,con,circle,uid,task_id,data,reason,now,users,retry):
    import subject_policy
    """Replace a rule-blocked auto anonymous job at the same slot, max 2 retries."""
    if retry>=2:return None
    source=str(data.get('material_source') or '')
    if source:
        try:subject_policy.skip_source(con,circle,source,reason,now)
        except Exception:pass
    con.execute("UPDATE posting_queue SET state='cancelled',value=json_set(value,'$.cancel_reason',?,'$.b2_material_retry',?) "
                "WHERE circle=? AND id=? AND state='scheduled'",
                ('临发前规则拦截，换素材重试：'+reason[:120],retry,circle,uid))
    con.commit()
    import publisher
    planned=int(data.get('planned_at') or data.get('planned_slot') or data.get('scheduled_at') or now)
    # The dispatcher runs at/after the slot; publisher refuses a planned_at in
    # the past. Rebuild one minute ahead so the replacement can still go out
    # tonight instead of waiting for tomorrow.
    planned=max(planned,int(now)+60)
    try:
        result=publisher.generate(session,con,circle,task_id,
            Path(os.environ['HUYOU_WORK'])/'model-key.dpapi',planned_at=planned,
            explicit_actor=str(session.uid),explicit_kind='anonymous',known_users=users)
    except Exception as error:
        errlog.note('临发前换素材失败',str(uid),message=type(error).__name__+':'+str(error)[:160])
        return None
    new_uid=str(result.get('id') or '')
    if result.get('state')!='scheduled' or not new_uid:return None
    con.execute("UPDATE posting_queue SET value=json_set(value,'$.b2_material_retry',?) WHERE circle=? AND id=?",
                (retry+1,circle,new_uid))
    con.commit()
    return new_uid


def _publish(session,con,circle,uid,now=None,manual=False):
    import content_usage
    now=int(now or time.time());row=con.execute("SELECT actor,day,kind,value,state,task FROM posting_queue WHERE circle=? AND id=?",(circle,uid)).fetchone()
    if not row or row[4]!='scheduled':return {'state':'skipped'}
    actor,day,kind,raw,_,task_id=row
    if filler_quiet_hours(now,kind):
        return {'state':'quiet_hours','send_detail':'凌晨 01:00–05:00 暂停填充账号发帖'}
    data=json.loads(raw);setting=activity.cfg(con,circle,'posting');probe=data.get('authorized_probe') is True
    _school_id=os.environ.get('HUYOU_SCHOOL', circle)
    _admin_anon_mode=kind=='anonymous' and _should_use_admin_anon(setting,_school_id)
    if fp.PAUSED and (not _admin_anon_mode or not fp.admin(session,actor) or not setting.get('anonymous_enabled')):
        return {'state':'target_wait','send_detail':fp.MESSAGE}
    import persona_lock
    persona_facts=persona_lock.extract(data.get('content')) if kind!='anonymous' and str(actor)!=str(session.uid) and not probe else {}

    explicit=data.get('explicit_actor') is True
    force=manual_override(data)
    if explicit:
        actor_preferences.require_fixed_publisher(con,circle,session.uid,actor,kind)
    _admin_anon_requested=kind=='anonymous' and bool(setting.get('anonymous_use_admin'))
    _anon_needs_route=kind=='anonymous' and (_admin_anon_requested or str(actor)==str(session.uid))
    if str(actor)==str(session.uid) and not explicit and not _anon_needs_route:
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        material_store.release(con,circle,uid)
        _note(con,circle,uid,'管理员账号不参与自动发帖，这条已撤销，素材已退回素材库')
        con.commit()
        return {'state':'cancelled'}
    # 自动清理已并入「自动切换人设」，删帖不再拦发帖（删不掉的历史帖不能把圈子停摆）。

    source=str(data.get('material_source') or '')
    import club_material
    original_material=club_material.lookup(con,circle,source)
    if not force and (club_material.reason(original_material,circle)
            or club_material.reason(original_material,circle,data.get('content',''))):
        if club_material.cancel(con,circle,uid,raw,data,original_material,now):
            con.commit()
            content_usage.release(uid)
            return {'state':'cancelled','send_detail':club_material.REASON}
        return {'state':'skipped'}
    if source and not manual and data.get('manual_schedule_id') is None:
        original=con.execute("SELECT json_extract(value,'$.source_type') FROM hot_sources WHERE circle=? AND id=?",(circle,source)).fetchone()
        if original and original[0]=='local_original':
            con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
            material_store.release(con,circle,uid)
            mark_refill(con,circle,uid,data)
            detail='创作素材只可手动发布，已退回素材库'
            _note(con,circle,uid,detail)
            con.commit()
            return {'state':'cancelled','send_detail':detail}
    import subject_policy
    original_text = data.get('content')
    _taskd_reason=''
    if not force:
        import content_guard_b2
        _taskd_reason=content_guard_b2.low_quality_reason(original_text)
        if not _taskd_reason and kind=='anonymous':
            _taskd_reason=content_guard_b2.seasonal_guard_reason(original_text,now)
        if not _taskd_reason:
            _taskd_reason=content_guard_b2.history_duplicate_reason(
                con,circle,original_text,exclude_job=uid)
    _,_time_issue=subject_policy.temporal_job(con,circle,data,now)
    if _time_issue and not _taskd_reason:
        _temporal_remove(con,circle,uid,raw,data,_time_issue,now)
        return {'state':'time_blocked','send_detail':_time_issue}
    _valid='' if force or _taskd_reason else subject_policy.valid_until_reason(con,circle,data,now)
    if _valid:
        material_store.release(con,circle,uid,reason=_valid,force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
        mark_refill(con,circle,uid,data)
        _note(con,circle,uid,_valid+'，已取消并换下一条')
        con.commit()
        return {'state':'time_blocked','send_detail':_valid}
    reason='' if force else (subject_policy.dispatch_reason(
            con,circle,{**data,'kind':kind,'exclude_job':uid},now=now)
        or subject_policy.recent_topic_reason(con,circle,str(data.get('content') or ''),now,exclude_job=uid))
    if reason:
        if (kind=='anonymous' and not manual and data.get('auto_schedule')
                and not data.get('manual_schedule_id')
                and int(data.get('b2_material_retry') or 0)<2):
            new_uid=_b2_replace_before_send(session,con,circle,uid,task_id,data,reason,now,[],
                                            int(data.get('b2_material_retry') or 0))
            if new_uid:
                return _publish(session,con,circle,new_uid,now=now)
        source=str(data.get('material_source') or '')
        if source:
            source_row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,source)).fetchone()
            permanent=bool(source_row and material_store.permanent_policy(con,circle,json.loads(source_row[0]))['blocked'])
            subject_policy.skip_source(con,circle,source,reason,now,permanent=permanent)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        mark_refill(con,circle,uid,data)
        _note(con,circle,uid,reason+'，素材已跳过')
        con.commit()
        return {'state':'cancelled'}
    _late='' if force else subject_policy.late_time_reason(data.get('content'),now)
    if _late and not confirmed_manual_time(data,_late):
        material_store.release(con,circle,uid,reason=_late,force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        mark_refill(con,circle,uid,data)
        _note(con,circle,uid,_late+'，已取消并换下一条')
        con.commit()
        return {'state':'time_blocked','send_detail':_late}
    _time='' if force else subject_policy.time_reason(data.get('content'),now)
    if _time and not confirmed_manual_time(data,_time):
        _hold=subject_policy.time_hold_until(data.get('content'),now) or now+1800
        material_store.release(con,circle,uid,hold_until=_hold,reason=_time,force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        mark_refill(con,circle,uid,data)
        _note(con,circle,uid,_time+'，已推迟到允许时段')
        con.commit()
        return {'state':'time_blocked','send_detail':_time}
    # 匿名能力标记：没标过就放行一次当试发，发成功回读确认匿名后自动置 True；
    # 只有明确失败过（7 天内）才拦，避免反复用真名发出去。
    _cap0=activity.cfg(con,circle,'capabilities')
    _anon_blocked=kind=='anonymous' and _cap0.get('anonymous_publish') is False and (now-int(_cap0.get('anonymous_failed_at') or 0))<7*86400
    # 账号被勾了「不参与自动发帖」的一条都不发。勾选时已经撤过队列，这里再拦一道兜底。
    if kind=='normal' and actor in tasks.muted_actors(con,circle):
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
        material_store.release(con,circle,uid)
        _note(con,circle,uid,'这个账号勾了「不参与自动发帖」，这条没发出去，素材已退回素材库')
        con.commit()
        return {'state':'cancelled'}
    # muted_actors 建表是写语句；下面要读账号、分区和跨校共享库，先提交。
    con.commit()
    if not registry.access(os.environ['HUYOU_SCHOOL'])['active']:return {'state':'paused'}
    if kind!='anonymous':
        gender=con.execute('SELECT gender FROM actor_genders WHERE circle=? AND identity=?',(circle,actor)).fetchone() if con.execute("SELECT 1 FROM sqlite_master WHERE name='actor_genders'").fetchone() else None
        if not actor_preferences.compatible(data.get('content'),gender[0] if gender else None):
            con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
            material_store.release(con,circle,uid)
            _note(con,circle,uid,'正文自述与账号性别设定不符，素材已退回')
            con.commit()
            return {'state':'cancelled'}
        _sc_err=actor_preferences.check_state_conflict(con,circle,actor,data.get('content'),kind=kind,now=now,exclude_job=uid)
        if _sc_err:
            con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
            material_store.release(con,circle,uid)
            _note(con,circle,uid,_sc_err)
            con.commit()
            return {'state':'cancelled'}

    # 否则点了没反应也不报错（崇左反馈）。
    if not probe and not manual and not setting.get('anonymous_enabled' if kind=='anonymous' else 'enabled',False):return {'state':'paused'}
    begin,end,current=post_schedule.window(kind,now)
    if not begin<=now<end:return {'state':'outside_window'}
    if int(data.get('scheduled_at',0))>now:return {'state':'not_due'}
    if not manual and data.get('auto_schedule') and int(data.get('planned_slot') or 0)>now:
        return {'state':'not_due'}
    _gap=post_schedule.ANONYMOUS_MIN_GAP if kind=='anonymous' else post_schedule.MIN_GAP
    next_at=post_schedule.last_submission(con,circle,kind)+_gap
    if next_at>now:
        return {'state':'spacing','send_detail':'同类帖子至少间隔 %d 分钟，请稍后再发'%(_gap//60)}
    material=con.execute('SELECT state FROM material_catalog WHERE circle=? AND job=?',(circle,uid)).fetchone()
    # drafted 是从素材库手动加入草稿的素材，同样可以发；只有已发布和已跳过不能发
    if not material or material[0] not in ('pending','drafted'):
        con.execute("UPDATE posting_queue SET state='rejected' WHERE circle=? AND id=?",(circle,uid))
        material_store.drop_fingerprint(con,uid)
        _note(con,circle,uid,'对应的素材已经不在待用状态，这条作废')
        con.commit()
        content_usage.release(uid)
        return {'state':'skipped'}
    # Expired-day jobs are not bunched together on restart or next evening.
    if day!=current:
        con.execute("UPDATE posting_queue SET state='expired' WHERE circle=? AND id=?",(circle,uid))
        material_store.release(con,circle,uid);_note(con,circle,uid,'排期是前一天的，已经过了当天时段，这条作废，素材已退回素材库');con.commit()
        return {'state':'expired'}
    maximum=anonymous_rotation.MAX_PER_NIGHT if kind=='anonymous' else 30
    _default=anonymous_rotation.DEFAULT_PER_NIGHT if kind=='anonymous' else 30
    limit=min(maximum,int(setting.get('anonymous_daily_limit' if kind=='anonymous' else 'normal_daily_limit',_default)))
    used=con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND day=? AND kind=? AND "+post_schedule.QUOTA_SENT_SQL,(circle,current,kind)).fetchone()[0]
    own=con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind=? AND "+post_schedule.QUOTA_SENT_SQL,(circle,actor,current,kind)).fetchone()[0]
    # 匿名每日上限是「全校总数」，不是每个填充号各 3 条。
    # 旧排期超过上限的在这里直接取消并退回素材，不能继续发。
    if kind=='anonymous' and used>=limit:
        material_store.release(con,circle,uid,reason='匿名发帖今日已达到上限',force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=?",(circle,uid))
        _note(con,circle,uid,'匿名发帖今日已达到上限，这条已取消，素材已退回素材库')
        con.commit()
        return {'state':'quota'}
    # 单账号上限关系到平台风控，手动也照拦；学校总量上限只约束自动排期
    # 活跃账户按圈主设的上限放行（默认 10 条），匿名发帖不受影响。
    # 匿名帖全部由管理员代发，没有单账号限制，只受每日上限约束
    _cap=limit if kind=='anonymous' else (boost_accounts.cap(con,circle,actor) or 3)
    if own>=_cap and (explicit or not persona_facts):return {'state':'actor_quota'}
    # 学校总名额按「每个账号最多算 3 条」统计：活跃账户第 4 条起不占名额，
    # 它多发的不能把普通账号的名额挤掉。没勾活跃账户时算出来跟直接 count 一样。
    if kind=='normal' and boost_accounts.quota_used(con,circle,current,kind,states=SUCCESS)>=limit and not manual:return {'state':'quota'}
    if _anon_blocked and not probe:
        _note(con,circle,uid,'匿名发帖能力验证失败过，这条发不出去')
        con.commit()
        return {'state':'anonymous_not_verified'}
    # Check the platform target before spending tokens on a post that cannot be delivered.
    con.commit()
    try:
        users=anonymous_identity.users(session,circle,
            minimum=0 if _anon_needs_route else 3,
            fallback_actor=str(session.uid) if _anon_needs_route else '')
        boards=tasks.boards(session,circle)
    except (OSError,ValueError):
        if manual:
            raise
        return {'state':'target_wait','send_detail':'平台账号或分区查询失败，等待恢复'}
    if str(actor)!=str(session.uid) and actor not in {str(x['userId']) for x in users}:
        raise InvalidPostTarget('发布身份不属于当前圈子')
    if persona_facts and not persona_lock.pick(con,circle,actor,users,data['content'],kind,day,limit,data['board'],
                                                   session.uid,tasks.muted_actors(con,circle),exclude=uid,pinned=explicit or not str(task_id).startswith('default:')):
        return _persona_wait_or_skip(con,circle,uid,data,raw,now,manual)
    board=next((b for b in boards if str(b['boardId'])==str(data['board']) and bool(b.get('anonymous'))==(kind=='anonymous')),None)
    if not board:
        raise InvalidPostTarget('目标分区已变化，未发布')
    import catalog_review
    try:
        con.commit()
        # Recheck hard rules at dispatch. Reuse semantic approval only for the same review context.
        _text=str(data.get('content') or '')
        _now_rev=int(time.time())
        reason='' if force else subject_policy.assess(con,circle,{'content':_text,'source':data.get('material_source'),
            'source_type':data.get('source_type'),'kind':kind,'exclude_job':uid},now=_now_rev)['reason']
        if not force and not reason:
            _ok_at=int(data.get('review_ok_at') or 0)
            _context=data.get('review_ok_context')
            if (_ok_at and 0<=_now_rev-_ok_at<24*3600 and _context
                    and _context==catalog_review.approval_context(con,circle,_text,_now_rev)):
                reason=''
            else:
                with free_model_queue.task():
                    reason=catalog_review.review(con,circle,Path(os.environ['HUYOU_WORK'])/'model-key.dpapi',
                                                 _text,_now_rev,'填充帖',
                                                 stage='正式发布',ref=data.get('material_source') or uid,
                                                 source_type=data.get('source_type'),post_kind=data.get('kind'))
    except model_client.FreeQueueWait as error:
        return {'state':'review_wait','send_detail':str(error),'free_queue':True}
    except model_client.ModelRateLimited:
        detail='规则词表审核等待模型恢复'
        _note(con,circle,uid,detail)
        con.commit()
        return {'state':'review_wait','send_detail':detail,'model_cooldown':True}
    except Exception:
        detail='规则词表语义审核暂不可用，待重试'
        _note(con,circle,uid,detail)
        con.commit()
        return {'state':'review_wait','send_detail':detail}
    if reason and reason.startswith(('时效待核','时效错位')):
        _temporal_remove(con,circle,uid,raw,data,reason,now)
        return {'state':'time_blocked','send_detail':reason}
    if reason:
        if (kind=='anonymous' and not manual and data.get('auto_schedule')
                and not data.get('manual_schedule_id') and int(data.get('b2_material_retry') or 0)<2):
            new_uid=_b2_replace_before_send(session,con,circle,uid,task_id,data,reason,now,users,
                                            int(data.get('b2_material_retry') or 0))
            if new_uid:
                return _publish(session,con,circle,new_uid,now=now)
        source=str(data.get('material_source') or '')
        if source:subject_policy.skip_source(con,circle,source,reason,now)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        mark_refill(con,circle,uid,data)
        _note(con,circle,uid,reason)
        con.commit()
        return {'state':'cancelled','send_detail':reason}
    # 第二道检查的跨校部分：发布前再确认素材和正文的占位还在自己手里。
    # 草稿生成时已经占过；这里兜住手工立即发送、老队列和隔天发布。
    _drow=con.execute('SELECT digest FROM material_catalog WHERE circle=? AND job=?',(circle,uid)).fetchone()
    _digest=str((_drow[0] if _drow else '') or '')
    _claim=content_usage.claim_source(_digest,circle,uid,now,allow_history=data.get('manual_schedule_id') is not None)
    if _claim in {'taken','cooling'} and not force:
        material_store.release(con,circle,uid,hold_until=now+content_usage.WINDOW,
                               reason='同一素材今天已有其他学校在用，暂缓 3 天',force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        _note(con,circle,uid,'同一素材今天已有其他学校在用，这条已撤销，素材已退回素材库')
        con.commit()
        return {'state':'cancelled'}
    if content_usage.claim_text(str(data.get('content') or ''),circle,uid,now,allow_history=data.get('manual_schedule_id') is not None)!='ok' and not force:
        material_store.release(con,circle,uid,hold_until=now+86400,
                               reason='与今天其他学校已发内容太像，暂缓一天',force=True)
        con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
        _note(con,circle,uid,'与今天其他学校已发内容太像，这条已撤销，素材已退回素材库')
        con.commit()
        return {'state':'cancelled'}
    _use_admin_anon=_admin_anon_mode
    if kind=='anonymous':
        cap=activity.cfg(con,circle,'capabilities')
        if _anon_blocked and not probe:
            _note(con,circle,uid,'匿名发帖能力验证失败过，这条发不出去')
            con.commit()
            return {'state':'anonymous_not_verified'}
        if _anon_needs_route:
            admin=str(session.uid)
            failure=''
            if _use_admin_anon and not failure:
                pause=activity.cfg(con,circle,'anon_daily_pause')
                if pause.get('day')==current:
                    failure=str(pause.get('reason') or '管理员匿名昵称刷新失败')
                elif not anonymous_identity.refresh_admin(session,con,circle,now=now):
                    failure='管理员刷新匿名昵称失败，请确认是否已开通官方匿名区白名单'
                    con.execute("INSERT OR REPLACE INTO settings VALUES(?,?,?)",
                                (circle,'anon_daily_pause',json.dumps({'day':current,'reason':failure,'at':now},
                                                                     ensure_ascii=False)))
            elif not _use_admin_anon:
                failure='管理员匿名未启用'
            if failure:
                chosen=_fallback_anonymous_actor(con,circle,uid,day,raw,actor,admin,users,failure,now)
                if chosen is None:
                    if '白名单' in failure or '昵称' in failure:
                        detail=failure+'。可在 19:00 后点击「我已确认，请再次检测」。'
                    else:
                        detail=failure+'，本次未提交。请检查管理员授权、匿名权限和开关。'
                    _note(con,circle,uid,detail)
                    con.commit()
                    return {'state':'anonymous_refresh_failed','send_detail':detail}
                if not chosen:
                    con.rollback()
                    return {'state':'skipped'}
                actor=chosen
                _use_admin_anon=False
            else:
                if actor!=admin and not _move_anonymous_actor(con,circle,uid,day,kind,raw,actor,admin):
                    con.rollback()
                    return {'state':'skipped'}
                actor=admin
    # Reserve once before any external side effect. Never retry unknown submissions.
    reserved_at=int(time.time())
    if persona_facts:
        con.commit()
        con.execute('BEGIN IMMEDIATE')
        current_row=con.execute('SELECT actor,value,state FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
        if not current_row or tuple(current_row)!=(actor,raw,'scheduled'):
            con.rollback()
            return {'state':'skipped'}
        chosen=persona_lock.pick(con,circle,actor,users,data['content'],kind,day,limit,data['board'],
                                 session.uid,tasks.muted_actors(con,circle),exclude=uid,pinned=explicit or not str(task_id).startswith('default:'))
        if not chosen:
            return _persona_wait_or_skip(con,circle,uid,data,raw,now,manual)
        if chosen!=actor:
            actor=chosen
            slot=con.execute('SELECT COALESCE(MAX(slot),-1)+1 FROM posting_queue WHERE circle=? AND actor=? AND day=? AND kind=?',
                             (circle,actor,day,kind)).fetchone()[0]
            con.execute('UPDATE posting_queue SET actor=?,slot=? WHERE circle=? AND id=?',(actor,slot,circle,uid))
    if not post_schedule.reserve_submission(con,circle,kind,uid,raw,reserved_at):
        if persona_facts:con.rollback()
        con.commit()
        return {'state':'spacing','send_detail':'同类帖子间隔过短，请稍后再发'}
    data['submitted_at']=reserved_at
    con.commit()
    feed='';final='unknown';detail=''
    try:
        uploaded=[]
        if data.get('images'):
            if not data.get('images_reviewed'):raise ValueError('图片未经审核')
            import source_images
            uploaded=[source_images.upload_source(session,pic)
                      for pic in data['images']]
        if kind=='anonymous' and _use_admin_anon:
            path='/v7/feeds/dynamic' if uploaded else '/v7/feeds/text'
            params={'circle_id':circle,'board_id':data['board'],'content':data['content'],'user_id':session.uid,'tid':uid,'decoration':'','statement_code':0,'anonymous':'1'}
            if uploaded:params['dynamic_pic']=json.dumps(uploaded)
            data['submitted_at']=int(time.time())
            # Uncertain submissions must not be retried.
            result=session.core(path,params,post=True)
            if not isinstance(result,dict) or not isinstance(result.get('data') or {},dict):
                raise ValueError('管理员匿名发帖回包格式无效，发布结果待核对')
            feed=str((result.get('data') or {}).get('newFeedId') or '')
        else:
            path='/circle/bump/feeds/dynamic/v20' if uploaded else '/circle/bump/feeds/text/v20'
            params={'circle_id':circle,'board_id':data['board'],'content':data['content'],'user_id':session.uid,'tid':uid,'decoration':'','statement_code':0}
            if uploaded:params['dynamic_pic']=json.dumps(uploaded)
            params['bump_user_id']=actor
            if filler_quiet_hours(kind=kind):
                con.execute("UPDATE posting_queue SET state='scheduled' WHERE circle=? AND id=? AND state='submitting'",(circle,uid))
                con.commit()
                return {'state':'quiet_hours','send_detail':'凌晨 01:00–05:00 暂停填充账号发帖'}
            data['submitted_at']=int(time.time())
            result=session.core(path,params,post=True);feed=str((result.get('data') or {}).get('newFeedId') or '')
        if result.get('status')==100000 and feed:
            final='submitted'
            # Readback can lag. An uncertain readback never causes another send.
            read=session.core('/v7/feeds/show',{'feed_id':feed});f=(read.get('data') or {}).get('sourceFeed') or {}
            same=str((f.get('circle') or {}).get('circleId') or f.get('circleId'))==str(circle)
            if same and str(f.get('boardId'))==str(data['board']):
                if kind!='anonymous' or f.get('anonymous') is True:
                    final='verified'
                    if kind=='anonymous':
                        cap=activity.cfg(con,circle,'capabilities');cap['anonymous_publish']=True
                        con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'capabilities',json.dumps(cap)))
                else:
                    final='unknown';detail='匿名状态未确认，不再重发'
                    _c=activity.cfg(con,circle,'capabilities');_c['anonymous_publish']=False;_c['anonymous_failed_at']=now
                    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'capabilities',json.dumps(_c)))
        else:final='rejected';detail=str(result.get('desc') or '平台拒绝提交')[:300]
    except Exception as e:
        detail=type(e).__name__
        errlog.note('发帖结果待确认', detail)
    if final in {'submitted','verified'}:
        data['published_at']=int(time.time())
        if persona_facts:
            persona_lock.learn(con,circle,actor,persona_facts,reserved_at)
    data.update(feed_id=feed,url='https://hy.sns.sohu.com/?feedDetail='+feed if feed else '',result=final,send_detail=detail)
    con.execute('UPDATE posting_queue SET state=?,value=? WHERE circle=? AND id=?',(final,json.dumps(data,ensure_ascii=False),circle,uid))
    if detail:con.execute('UPDATE material_catalog SET reason=? WHERE circle=? AND job=?',(detail,circle,uid))
    manual_action=None
    if data.get('manual_schedule_id') is not None:
        import manual_schedule
        import datetime
        day=datetime.date.fromisoformat(post_schedule.window(kind,now)[2])
        next_day=(day+datetime.timedelta(days=1)).isoformat()
        manual_action=manual_schedule.settle_publisher_result(con,circle,uid,next_day)
    if final in {'submitted','verified'}:
        con.execute("UPDATE material_catalog SET state='published',published=? WHERE circle=? AND job=?",(now,circle,uid))
        # 先落本校结果，再去碰跨校共享库 —— 共享库最多等 5 秒，不能攥着写锁陪它。
        con.commit()
        try:
            content_usage.mark_published(_digest,circle,uid,now,str(data.get('content') or ''))
        except Exception:
            pass
        # 发成功了就登记一条待评论任务；评论模块自己按周期决定什么时候动
        try:
            import comments;comments.enqueue(con,circle,uid)
        except Exception:errlog.note('待评论任务没登记上')
    elif final=='rejected':
        # 平台明确拒收（屏蔽词、权限之类）：这条内容发不出去，素材结案，别再挂着占库存。
        if manual_action not in ('retry_next_cycle','return_material'):
            con.execute("UPDATE material_catalog SET state='rejected',job=NULL,scheduled=NULL WHERE circle=? AND job=? AND state='drafted'",(circle,uid))
        con.commit()
        content_usage.release(uid)
    elif final=='unknown':
        # 结果不明（可能已经发出去了）：退回去会重发，转人工判断，不自动复用。
        # 素材/正文仍按「已用」记 3 天，宁可少发，也不能让别校立刻发同一段。
        con.execute("UPDATE material_catalog SET state='disputed',job=NULL,scheduled=NULL,published=NULL WHERE circle=? AND job=? AND state='drafted'",(circle,uid))
        con.commit()
        try:content_usage.mark_published(_digest,circle,uid,now,str(data.get('content') or ''))
        except Exception:pass

    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',now,json.dumps({'action':'排期发布','job':uid,'actor_id':actor,'kind':kind,'content':data['content'],'board':data.get('board_name',''),'url':data['url'],'result':final,'reason':detail,'source':data.get('material_source'),'images':len(data.get('images') or []),'images_dropped':str(data.get('images_dropped') or '')[:200]},ensure_ascii=False)));con.commit()
    return {'state':final,'feed_id':feed}

ALIVE_INTERVAL=3600
ALIVE_CONFIRM=300
HOLD_DAYS=7   # 被删的素材冻结几天不再排期

def check_alive(session,con,circle,now=None):
    """回读今天发出去的帖子，平台说没了的退回来。

    狐友 /v7/feeds/show：100000 = 还在，301003 = feed not exist。
    第一次读不到只记时间，隔 5 分钟再读一次还是读不到才算删 —— 防止接口抽风误判后重发。
    """
    now=int(now or time.time())
    day=post_schedule.window('normal',now)[2]
    rows=con.execute("SELECT id,actor,kind,value,state FROM posting_queue WHERE circle=? AND state IN ('verified','submitted') AND day=?",(circle,day)).fetchall()
    checked=0;gone=[]
    for uid,actor,kind,raw,state in rows:
        try:data=json.loads(raw)
        except Exception:continue
        feed=str(data.get('feed_id') or '')
        if not feed:continue
        checked+=1
        try:r=session.core('/v7/feeds/show',{'feed_id':feed})
        except Exception:continue
        if r.get('status')==100000:
            if data.get('missing_at'):
                data.pop('missing_at',None)
                raw=json.dumps(data,ensure_ascii=False)
                con.execute('UPDATE posting_queue SET value=? WHERE circle=? AND id=? AND state=?',(raw,circle,uid,state))
                # 下一条还要回读平台；这条记录先落库，别把写锁带过去。
                con.commit()
            if state=='submitted':
                try:
                    import post_reconcile
                    if post_reconcile.enabled(con,circle):
                        post_reconcile.confirm_read(session,con,circle,uid,raw,data,feed,r,now,actor=actor,kind=kind)
                except Exception:
                    errlog.note('回读确认提交帖失败',str(uid))
            continue
        if r.get('status')!=301003:continue
        first=int(data.get('missing_at') or 0)
        if not first:
            data['missing_at']=now
            con.execute('UPDATE posting_queue SET value=? WHERE circle=? AND id=?',(json.dumps(data,ensure_ascii=False),circle,uid))
            con.commit()
            continue
        if now-first<ALIVE_CONFIRM:continue
        # submitted 的缺失只交给补核列待核查；自动删帖/退素材仅保留给已确认 verified 的帖子。
        if state=='verified':
            gone.append((uid,feed,kind))
    for uid,feed,kind in gone:
        # 一条出错不能连累其他条，也不能让整轮检测白跑
        try:
            try:
                hits=con.execute("SELECT COUNT(*) FROM events WHERE circle=? AND json_extract(detail,'$.action')='帖子被删除' AND json_extract(detail,'$.job')=?",(circle,uid)).fetchone()[0]
            except Exception:
                hits=0
            con.execute("UPDATE posting_queue SET state='deleted' WHERE circle=? AND id=?",(circle,uid))
            # 帖子没了，等着给它评论的任务也一起作废，别去评一条不存在的帖
            try:
                import comments;comments.cancel(con,circle,uid,'帖子已经被删了')
            except Exception:errlog.note('待评论任务没作废')
            if hits>=1:
                # 同一条素材被删第二次，多半是内容本身不合适，转人工判断，不再自动发
                con.execute("UPDATE material_catalog SET state='disputed',job=NULL,scheduled=NULL,published=NULL,reason='发出去被删了两次，可能内容不合适，转人工判断' WHERE circle=? AND job=?",(circle,uid))
            else:
                con.execute("UPDATE material_catalog SET state='pending',job=NULL,scheduled=NULL,published=NULL,hold_until=?,reason='帖子被删除，已退回素材库，7 天内不再排期' WHERE circle=? AND job=?",(now+HOLD_DAYS*86400,circle,uid))
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'posting',now,json.dumps({'action':'帖子被删除','job':uid,'feed':feed,'kind':kind,'result':'转待审核' if hits>=1 else '已退回素材库'},ensure_ascii=False)))
        except Exception as e:
            errlog.note('删帖退回失败', '%s %s' % (uid, e))
    con.commit()
    return {'checked':checked,'removed':len(gone)}


ONLINE_PATH=(_data_home() + '/registry/online')

AUTH_FAIL_CODES={40110}  # 狐友：登录失败，请重新登录


def _log_online(school,circle,snapshot):
    """把每次在线状态变化追加记一行，出问题时能还原时间线。

    以前只覆盖写最新状态，掉了线只能看到「现在掉线」，查不出「什么时候掉的、为什么」。
    """
    try:
        import os as _os
        d=_os.path.join(ONLINE_PATH,'history')
        _os.makedirs(d,exist_ok=True)
        p=_os.path.join(d,'%s.jsonl'%school)
        with open(p,'a',encoding='utf-8') as f:
            f.write(json.dumps({'school':school,'circle':str(circle),**snapshot},
                               ensure_ascii=False)+'\n')
    except Exception:
        pass


def check_online(session,circle):
    """管理员账号还能不能用（与填充账号列表接口解耦，严格校验结构与分页）。

    使用平台正式管理圈子列表接口 /circle/manage/joined/list/v20 同时验证：
    1. 管理员会话有效性（status==100000；200003 或 AUTH_FAIL_CODES 明确判登录失效）；
    2. 目标圈子管理权限（必须明确命中 circleId，支持分页；data=None/缺 list/结构异常一律返回 None 无法确认，绝不误放行）。
    """
    target=str(circle or '').strip()
    if not target:
        return None,'缺少目标圈子标识',None
    score=0
    seen_scores=set()
    for _ in range(5):
        if score in seen_scores:
            break
        seen_scores.add(score)
        try:
            r=session.core('/circle/manage/joined/list/v20',{'score':score,'count':100})
        except Exception as e:
            return None,'连不上：'+type(e).__name__,None
        if not isinstance(r,dict):
            return None,'管理圈子响应结构异常',None
        status=r.get('status')
        if status in AUTH_FAIL_CODES or status==200003:
            return False,str(r.get('desc') or '登录已失效')[:80],status
        if status!=100000:
            return None,'检测异常 status=%s'%status,status
        data=r.get('data')
        if not isinstance(data,dict) or not isinstance(data.get('list'),list):
            return None,'管理圈子列表结构异常',status
        rows=data['list']
        if any(str(x.get('circleId'))==target for x in rows if isinstance(x,dict)):
            return True,'',status
        has_more=bool(data.get('hasMore') or data.get('has_more'))
        next_score=data.get('nextScore') if data.get('nextScore') is not None else data.get('score')
        if not has_more or not rows or next_score is None or next_score==score:
            return False,'当前管理员账号无该圈子管理权限',40300
        score=next_score
    return None,'管理圈子分页超出上限，暂无法确认',100000

def upstream_auth_reason(why):
    if any(word in why for word in ('被踢下线','异地登录','其他设备登录')):
        return 'upstream_session_replaced'
    if any(word in why for word in ('过期','expired')):
        return 'upstream_session_expired'
    return 'upstream_auth_rejected'


def historical_online_evidence(school, circle):
    last_probe=first_failure=None
    history=Path(ONLINE_PATH)/'history'/('%s.jsonl'%school)
    try:
        with history.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    event=json.loads(line)
                    at=int(event.get('at') or 0)
                except (ValueError,TypeError,AttributeError):
                    continue
                if not at or str(event.get('circle',''))!=str(circle):
                    continue
                if event.get('online') is True:
                    last_probe=at
                    first_failure=None
                elif event.get('online') is False and first_failure is None:
                    first_failure=at
    except OSError:
        pass
    last_verified=None
    work=os.environ.get('HUYOU_WORK')
    if work and circle:
        try:
            from contextlib import closing
            with closing(sqlite3.connect((Path(work)/'personas.sqlite3').as_uri()+'?mode=ro',uri=True,timeout=.3)) as con:
                last_verified=con.execute(
                    "SELECT MAX(at) FROM events WHERE circle=? AND category='posting' AND json_valid(detail) "
                    "AND json_extract(detail,'$.action')='排期发布' AND json_extract(detail,'$.result')='verified'",
                    (circle,)).fetchone()[0]
        except (sqlite3.Error,ValueError):
            pass
    if last_verified and last_verified>(last_probe or 0):
        return last_verified,'verified_post',first_failure if (first_failure or 0)>last_verified else None
    return last_probe,'historical_probe' if last_probe else '',first_failure


_OFFLINE_NOTICE_CHECK = {}
_OFFLINE_NOTICE_DAYS = 3


def record_offline_ops_event(con,school,kind,now):
    name=con.execute('SELECT name FROM schools WHERE id=?',(school,)).fetchone()
    detail={'action':'长期离线零实发告警','school':school,'name':name[0] if name else school,
            'alert_key':kind,'reason':'管理员会话离线至少三天且近三天无确认发帖，请跟进扫码'}
    con.execute("INSERT INTO events(circle,category,at,detail) VALUES('__platform__','platform',?,?)",
                (now,json.dumps(detail,ensure_ascii=False)))


def notify_offline_idle(school,circle,snapshot):
    now=snapshot['at']
    first=snapshot.get('first_observed_failure_at')
    cutoff=now-_OFFLINE_NOTICE_DAYS*86400
    if snapshot['online'] or not first or first>cutoff or now<_OFFLINE_NOTICE_CHECK.get(school,0):
        return
    _OFFLINE_NOTICE_CHECK[school]=now+3600
    try:
        from contextlib import closing
        import notices
        work=os.environ.get('HUYOU_WORK')
        if not work or not registry.access(school)['active']:
            return
        path=(Path(work)/'personas.sqlite3').as_uri()+'?mode=ro'
        with closing(sqlite3.connect(path,uri=True,timeout=.3)) as local:
            recent=local.execute(
                "SELECT 1 FROM events WHERE circle=? AND at>=? AND category='posting' "
                "AND json_valid(detail) AND json_extract(detail,'$.action')='排期发布' "
                "AND json_extract(detail,'$.result')='verified' LIMIT 1",
                (circle,cutoff)).fetchone()
        if recent:
            return
        kind='offline_idle:'+str(first)
        title='管理员会话失效，请重新扫码'
        with registry.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            if notices.has(con,school,kind,title):
                return
            notices.send(con,school,title,
                         '后台已连续至少三天观察到管理员会话离线，近三天没有确认发帖。请到运行概况重新扫码授权。',
                         kind=kind,sender='system')
            record_offline_ops_event(con,school,kind,now)
        print('[online] 长期离线零实发告警 '+str(school),flush=True)
    except (OSError,sqlite3.Error,ValueError) as error:
        print('[online] 离线告警检查失败：'+type(error).__name__,flush=True)


def write_online(school,ok,now,why='',*,code='',status=None,circle=None):
    try:
        os.makedirs(ONLINE_PATH,exist_ok=True)
        p=Path(ONLINE_PATH)/('%s.json'%school)
        try:
            previous=json.loads(p.read_text(encoding='utf-8'))
        except (FileNotFoundError,ValueError):
            previous={}
        last_ok=previous.get('last_success_at')
        last_ok_source=previous.get('last_success_source','')
        first_failure=previous.get('first_observed_failure_at') if previous.get('online') is False else None
        if ok:
            last_ok,last_ok_source,first_failure=int(now),'probe',None
        elif 'first_observed_failure_at' not in previous and circle:
            saved_success,source,observed=historical_online_evidence(school,circle)
            if saved_success and saved_success>(last_ok or 0):
                last_ok,last_ok_source=saved_success,source
            if previous.get('online') is True and int(previous.get('at') or 0)>(last_ok or 0):
                last_ok,last_ok_source=previous['at'],'previous_online_snapshot'
            first_failure=observed or previous.get('first_failure_at')
        snapshot={'online':bool(ok),'at':int(now),'reason':why,'reason_code':code,'status':status,
                  'last_success_at':last_ok,'last_success_source':last_ok_source,
                  'first_observed_failure_at':None if ok else first_failure or int(now)}
        if ok:
            recovered = int(now) if previous.get('online') is False else previous.get('recovered_at')
            failure = (previous.get('first_observed_failure_at') or previous.get('at')
                       if previous.get('online') is False else previous.get('recovered_from'))
            snapshot.update(recovered_at=recovered,recovered_from=failure)
        snapshot['first_failure_at']=snapshot['first_observed_failure_at']  # 旧读取方兼容
        tmp=p.with_name(p.name+'.'+str(os.getpid())+'.tmp')
        with open(tmp,'w',encoding='utf-8') as f:
            json.dump(snapshot,f,ensure_ascii=False)
        os.chmod(tmp,0o640)
        os.replace(tmp,p)
        if circle and (previous.get('online')!=ok or not ok and previous.get('reason_code')!=code):
            _log_online(school,circle,snapshot)
        if circle:
            notify_offline_idle(school,circle,snapshot)
    except OSError as error:
        print('[online] 状态写入失败：'+type(error).__name__,flush=True)


_ONLINE_LAST=0

_ONLINE_OK=None
_ONLINE_GENERATION=0


def authorized_online(session,school,now=None):
    """Called only after the QR callback verifies the newly bound circle."""
    global _ONLINE_LAST,_ONLINE_OK,_ONLINE_GENERATION
    _ONLINE_GENERATION+=1
    _ONLINE_LAST=int(time.time() if now is None else now)
    _ONLINE_OK=True
    write_online(school,True,_ONLINE_LAST,'')




def _session_uid(path):
    """读会话文件里的狐友账号，用来判断两个圈是不是同一个账号。"""
    try:
        import json as _json
        from pathlib import Path as _Path
        from cryptography.fernet import Fernet
        key = _Path(path).with_name('vault.key')
        data = _json.loads(Fernet(key.read_bytes()).decrypt(_Path(path).read_bytes()))
        uid = str(data.get('uid') or '')
        pp = ''
        for c in data.get('cookies') or []:
            if c.get('name') == 'pchypp':
                pp = str(c.get('value') or '')
        return uid, pp
    except Exception:
        return '', ''


def borrow_session(school, circle):
    """掉线时试着借同狐友账号的在线会话。

    同一个狐友账号在多个圈子各扫过码，只有最后一次那份会话是活的，前面几份都是死的。
    账号本身没坏，把活的那份拿来用就行，圈主不用重新扫码。

    只在「狐友账号(uid)相同」时才借，借完还要真调一次接口确认，
    借不到就返回 False，不影响原来的掉线判断。
    """
    try:
        import json as _json
        import os as _os
        import shutil as _shutil
        import sqlite3 as _sqlite3
        import time as _time
        from pathlib import Path as _Path
        from cryptography.fernet import Fernet

        reg_path = (_data_home() + '/registry/registry.sqlite3')
        root = (_data_home() + '/school/tenants')
        if not _os.path.exists(reg_path):
            return False
        reg = _sqlite3.connect('file:%s?mode=ro' % reg_path, uri=True, timeout=5)
        online_dir = (_data_home() + '/registry/online')
        rows = reg.execute('SELECT id FROM schools WHERE archived=0').fetchall()
        members = {}
        for child, owner in reg.execute('SELECT school,owner_school FROM school_memberships'):
            members.setdefault(str(owner), []).append(str(child))
        reg.close()

        def path_of(sid):
            d = _os.path.join(root, sid)
            if not _os.path.isdir(d):
                d = (_data_home() + '/school')
            return _os.path.join(d, 'huyou-session.dpapi')

        mine = path_of(school)
        if not _os.path.exists(mine):
            return False
        my_uid, my_pp = _session_uid(mine)
        if not my_uid:
            return False

        # 同圈主名下的其他圈子，找在线的、且狐友账号相同的
        owner = school
        for o, kids in members.items():
            if school in kids:
                owner = o
                break
        candidates = [x for x in ([owner] + members.get(owner, [])) if x != school]
        for sid in candidates:
            st = _os.path.join(online_dir, '%s.json' % sid)
            try:
                if not _json.load(open(st, encoding='utf-8')).get('online'):
                    continue
            except Exception:
                continue
            src = path_of(sid)
            if not _os.path.exists(src):
                continue
            uid, pp = _session_uid(src)
            if uid != my_uid or pp != my_pp:
                continue
            key = _Path(mine).with_name('vault.key')
            data = _json.loads(Fernet(_Path(src).with_name('vault.key').read_bytes())
                               .decrypt(_Path(src).read_bytes()))
            _shutil.copy2(mine, mine + '.bak-borrow')
            _Path(mine).write_bytes(Fernet(key.read_bytes()).encrypt(
                _json.dumps(data).encode()))
            print('[online] 借用了 %s 的会话（同狐友账号）' % sid, flush=True)
            return True
    except Exception as e:
        print('[online] 借用会话失败：%s' % str(e)[:60], flush=True)
    return False


def online_probe(session,circle,school,now=None):
    """记一下管理员账号还在不在。

    调用点在 server.py 后台循环的最前面，必须在「没登录就跳过」那行之前 ——
    掉线时后面的活全停了，检测自己不能跟着停，否则永远发现不了掉线。

    session.authorized 为假时不用发请求，直接就是掉线；
    已确认在线后每五分钟核验一次，防的是 cookie 在服务端过期、本地还以为自己登着。
    """
    global _ONLINE_LAST, _ONLINE_OK
    now=int(now or time.time())
    if not getattr(session,'authorized',False):
        if now-_ONLINE_LAST>=60:
            _ONLINE_LAST=now
            code=getattr(session,'restore_reason','') or 'session_not_authorized'
            write_online(school,False,now,'没有登录管理员账号',code=code,circle=circle)
        _ONLINE_OK=False
        return False
    if now-_ONLINE_LAST<(300 if _ONLINE_OK is True else 60):return _ONLINE_OK
    _ONLINE_LAST=now
    generation=_ONLINE_GENERATION
    ok,why,status=check_online(session,circle)
    if generation!=_ONLINE_GENERATION:return _ONLINE_OK
    if ok is None:
        print('[online] 这次没查出来：%s'%why,flush=True)
        return _ONLINE_OK
    if ok is False:
        # 判掉线之前先试着借同狐友账号的在线会话，借到了就不用让圈主重新扫码
        if borrow_session(school,circle):
            ok2,why2,status2=check_online(session,circle)
            if ok2:
                ok,why,status=ok2,why2,status2
    if ok:
        try:
            session.persist_verified_auth()
        except (OSError,ValueError) as error:
            print('[online] 已验证会话持久化失败：'+type(error).__name__,flush=True)
    _ONLINE_OK=ok
    write_online(school,ok,now,why,code='' if ok else upstream_auth_reason(why),
                 status=status,circle=circle)
    if not ok:print('[online] 管理员账号掉线：%s'%why,flush=True)

    return _ONLINE_OK

def _recovery_slot(candidate, end, occupied, gap, checked=None):
    for slot in occupied:
        if candidate <= slot-gap:
            break
        if candidate < slot+gap:
            candidate=slot+gap
            if checked is not None:
                checked.append(candidate)
    return candidate if candidate<end else None


def _recover_due(con,circle,uid,now,reason,delay=60,gate=None):
    # Serialize the slot lookup and reservation across connections. No network calls under this lock.
    con.commit()
    with con:
        con.execute('BEGIN IMMEDIATE')
        _recover_due_locked(con,circle,uid,now,reason,delay,gate or {})


def _recover_due_locked(con,circle,uid,now,reason,delay,gate):
    row=con.execute("SELECT day,kind,value FROM posting_queue WHERE circle=? AND id=? AND state='scheduled'",
                    (circle,uid)).fetchone()
    if not row:
        return
    day,kind,raw=row
    data=json.loads(raw)
    due=int(data['scheduled_at'])
    if due>now:
        return
    first=int(data.get('recovery_since') or due)
    attempts=int(data.get('recovery_attempts') or 0)
    model_wait=gate.get('state')=='review_wait' and model_client.routing_pilot(os.environ.get('HUYOU_SCHOOL',''))
    begin,end,current=post_schedule.window(kind,now)
    gap=post_schedule.ANONYMOUS_MIN_GAP if kind=='anonymous' else post_schedule.MIN_GAP
    last=post_schedule.last_submission(con,circle,kind)
    failure='已超过原发布窗口'
    candidate=None
    checked=[]
    if day==current and begin<=now<end:
        failure='已用完顺延次数'
        if attempts<_RECOVERY_LIMIT or model_wait:
            reserved=[r[0] for r in con.execute(
                """SELECT CAST(json_extract(value,'$.scheduled_at') AS INTEGER)
                   FROM posting_queue WHERE circle=? AND day=? AND kind=? AND state='scheduled'
                   AND id!=? AND json_extract(value,'$.scheduled_at')>? ORDER BY 1""",
                (circle,day,kind,uid,now))]
            earliest=max(now+delay,last+gap,int(data.get('planned_slot') or 0))
            checked.append(earliest)
            candidate=_recovery_slot(earliest,end,reserved,gap,checked)
            failure='当天窗口内没有满足同类间隔的空位'
    trace=list(data.get('recovery_trace') or [])
    trace.append({'at':now,'state':gate.get('state','dispatch_deferred'),
                  'detail':str(gate.get('send_detail') or reason)[:300],
                  'scheduled_at':due,'planned_slot':data.get('planned_slot'),'last_submission':last,
                  'window_start':begin,'window_end':end,'day':day,'window_day':current,
                  'checked_slots':checked,'selected_slot':candidate})
    if candidate is not None:
        import subject_policy
        _valid='' if manual_override(data) else subject_policy.valid_until_reason(con,circle,data,candidate)
        if _valid:
            detail=_valid+'；顺延后的计划时间已越过有效期，已取消并补位'
            if con.execute("UPDATE posting_queue SET state='cancelled' WHERE circle=? AND id=? AND state='scheduled' AND value=?",
                           (circle,uid,raw)).rowcount:
                mark_refill(con,circle,uid,data)
                _note(con,circle,uid,detail)
                con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                            (circle,'posting_recovery',now,json.dumps({'job':uid,'kind':kind,'state':'cancelled',
                             'reason':detail,'recovery_attempts':attempts,'trace':trace},ensure_ascii=False)))
                material_store.release(con,circle,uid)
            return
        data.update(scheduled_at=candidate,recovery_since=first,recovery_attempts=attempts+int(not model_wait),
                    recovery_reason=reason,recovery_trace=trace[-32:])
        con.execute("UPDATE posting_queue SET value=? WHERE circle=? AND id=? AND state='scheduled' AND value=?",
                    (json.dumps(data,ensure_ascii=False),circle,uid,raw))
    elif con.execute("UPDATE posting_queue SET state='expired' WHERE circle=? AND id=? AND state='scheduled' AND value=?",
                     (circle,uid,raw)).rowcount:
        detail=f'{reason}；距首次应发 {max(0,now-first)} 秒；已顺延 {attempts} 次；{failure}，素材已退回'
        _note(con,circle,uid,detail)
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                    (circle,'posting_recovery',now,json.dumps({'job':uid,'kind':kind,'state':'expired',
                     'reason':detail,'recovery_attempts':attempts,'trace':trace},ensure_ascii=False)))
        material_store.release(con,circle,uid)


def _check_empty_queue(con,circle,setting,now):
    """Flag an enabled window with no delivery or remaining work after two hours."""
    school=os.environ['HUYOU_SCHOOL']
    for kind,key in (('normal','enabled'),('anonymous','anonymous_enabled')):
        if not setting.get(key):
            continue
        begin,end,day=post_schedule.window(kind,now)
        if not begin+7200<=now<end:
            continue
        if con.execute("SELECT 1 FROM posting_queue WHERE circle=? AND day=? AND kind=? AND "
                       "(state='scheduled' OR "+post_schedule.QUOTA_SENT_SQL+") LIMIT 1",
                       (circle,day,kind)).fetchone():
            continue
        title=f'{day} {"普通" if kind=="normal" else "匿名"}发帖队列无可发任务'
        import notices
        with registry.connect() as reg:
            if not notices.has(reg,school,'posting_health',title):
                notices.send(reg,school,title,'发布时段已超过两小时，本周期没有提交记录，队列也没有待发稿。请检查账号、模型和排期记录。',
                             kind='posting_health',sender='system')
                print(f'[posting-health] {school} {kind} {day}: no submissions or scheduled jobs',flush=True)


def recover_stale_submissions(con,circle,now=None):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue' AND type='table'").fetchone():
        return 0
    now=int(time.time() if now is None else now)
    reason='提交超时，发布结果待核对，系统不会重发'
    return con.execute(
        "UPDATE posting_queue SET state='unknown',value=json_set(value,'$.send_detail',?,'$.recovered_at',?) "
        "WHERE circle=? AND state='submitting' AND json_valid(value) "
        "AND COALESCE(NULLIF(CAST(json_extract(value,'$.submitted_at') AS INTEGER),0), "
        "MAX(COALESCE(created,0),COALESCE(CAST(json_extract(value,'$.scheduled_at') AS INTEGER),0))) "
        "BETWEEN 1 AND ?", (reason,now,circle,now-901)).rowcount


def _temporal_remove(con,circle,job,raw,d,why,now):
    at=int(d.get('scheduled_at') or 0)
    if d.get('submitted_at') or d.get('feed_id'):return False
    # A rescheduled item releases its effective future point, never an elapsed point.
    refill=bool(d.get('auto_schedule') and at>=now+REFILL_LEAD)
    if refill and d.get('planned_slot')!=at:
        d['season_original_slot']=d.get('planned_slot')
        d['planned_slot']=at
    d.update(cancel_reason=why,cancelled_at=now,displaced=1,refill=int(refill),season_refill=int(refill))
    target='disputed' if why.startswith('时效待核') else 'skipped'
    with con:
        if not con.execute("UPDATE posting_queue SET state='cancelled',value=? WHERE circle=? AND id=? AND state IN ('scheduled','pending_review') AND value=?",(json.dumps(d,ensure_ascii=False),circle,job,raw)).rowcount:return False
        con.execute("UPDATE material_catalog SET state=?,reason=?,job=NULL,scheduled=NULL WHERE circle=? AND job=? AND state IN ('drafted','pending')",(target,why,circle,job))
        if d.get('manual_schedule_id'):
            con.execute("DELETE FROM manual_material_schedule WHERE circle=? AND queue_id=? AND state='assigned'",(circle,job))
        _note(con,circle,job,why)
        material_store.drop_fingerprint(con,job)
    import content_usage
    try:
        if not content_usage.release(job):errlog.note('时效撤稿占位释放待核',job)
    except Exception:errlog.note('时效撤稿释放占位失败',job)
    return True

def _seasonal_check(con,circle,now):
    import subject_policy
    rows=con.execute("SELECT id,kind,value FROM posting_queue WHERE circle=? AND state IN ('scheduled','pending_review')",(circle,)).fetchall()
    for job,kind,raw in rows:
        d=json.loads(raw)
        at=int(d.get('scheduled_at') or d.get('planned_at') or now)
        _,why=subject_policy.temporal_job(con,circle,{**d,'kind':kind},max(now,at))
        if why:_temporal_remove(con,circle,job,raw,d,why,now)

def _seasonal_slots(con,circle,kind,now):
    rows=con.execute("SELECT day,json_extract(value,'$.planned_slot') FROM posting_queue WHERE circle=? AND kind=? AND state='cancelled' AND json_extract(value,'$.season_refill')=1 AND json_extract(value,'$.refill')=1 AND json_extract(value,'$.planned_slot')>=?",(circle,kind,now+REFILL_LEAD))
    attempts=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_draft_attempts'").fetchone()
    return {at for day,at in rows if not (attempts and con.execute("SELECT 1 FROM source_draft_attempts WHERE circle=? AND day=? AND task=? AND (attempts>=2 OR last+120>?)",(circle,day,'auto:'+kind+':'+str(at)+':season',now)).fetchone()) and not post_schedule.slot_occupant(con,circle,kind,day,at)
            and not con.execute("SELECT 1 FROM posting_queue WHERE circle=? AND kind=? AND day=? AND json_extract(value,'$.planned_slot')=? AND json_extract(value,'$.hide_vacancy')=1",(circle,kind,day,at)).fetchone()}

def tick(session,con,circle,key_path,now=None):
    import publisher,manual_schedule,queue_snapshot
    live_clock=now is None
    now=int(now or time.time());publisher.schema(con);material_store.schema(con,circle)
    manual_schedule.schema(con)
    manual_schedule.reconcile(con,circle)
    boost_accounts.retire(con,circle);con.commit()
    # Deliberate cleanup runs even when posting toggles are off, but never for expired access.
    if registry.access(os.environ['HUYOU_SCHOOL'])['active']:
        import auto_identity,trial_guard
        auto_identity.tick(session,con,circle,now,lambda: registry.access(os.environ['HUYOU_SCHOOL'])['active'] and not trial_guard.state(os.environ['HUYOU_SCHOOL']).get('locked'))
        try:
            import post_reconcile
            post_reconcile.tick(session,con,circle,now)
        except Exception:
            errlog.note('发帖补核任务失败')

    # 每小时回读已发帖，被平台删除后保留当天发布额度。
    try:
        row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='alive_check'",(circle,)).fetchone()
        last=int(json.loads(row[0]).get('last',0)) if row else 0
        if now-last>=ALIVE_INTERVAL:
            con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'alive_check',json.dumps({'last':now})))
            con.commit()
            alive=check_alive(session,con,circle,now)
            if alive['removed']:print('[alive] 帖子被删 %d 条，已退回素材库'%alive['removed'],flush=True)
    except Exception as e:
        print('[alive] 回读失败 %s: %s'%(type(e).__name__,str(e)[:200]),flush=True)
    setting=activity.cfg(con,circle,'posting')
    if fp.PAUSED:setting=dict(setting,enabled=False)
    if not registry.access(os.environ['HUYOU_SCHOOL'])['active']:return {'generated':0,'published':0}
    # 每次正常 tick 都维持 current+next 两条时间线，不再只在 daytime 补备分支建立。
    try:
        ensure_dual_cycle_timeline(session,con,circle,setting,now)
        con.commit()
    except Exception:
        pass
    try:
        _check_empty_queue(con,circle,setting,now)
    except Exception:
        errlog.note('检查发帖空队列失败')
    # 开关关闭时，把当天已排队的普通帖直接作废（素材退回）。
    # 否则队列会一直躺着，等开关再打开时按过期的 scheduled_at 一次性补发出去，

    if not setting.get('enabled'):
        _day=post_schedule.window('normal',now)[2]
        _stale=con.execute("SELECT id FROM posting_queue WHERE circle=? AND state='scheduled' "
                           "AND kind='normal' AND day=?",(circle,_day)).fetchall()
        for (_qid,) in _stale:
            if con.execute("UPDATE posting_queue SET state='cancelled',value=json_set(value,'$.cancel_reason',?,'$.cancelled_at',?) "
                           "WHERE circle=? AND id=? AND state='scheduled'",('填充账号暂停' if fp.PAUSED else '圈主关闭普通自动发帖',now,circle,_qid)).rowcount:
                try: material_store.release(con,circle,_qid)
                except Exception: errlog.note('作废队列退回素材失败',str(_qid))
        if _stale: con.commit()

    _seasonal_check(con,circle,now)
    # Dispatch one due item per tick, with a persisted school-wide spacing clock.
    jobs=con.execute("SELECT id,value FROM posting_queue WHERE circle=? AND state='scheduled' ORDER BY json_extract(value,'$.scheduled_at'),created LIMIT 100",(circle,)).fetchall()
    published=0
    for uid,raw in jobs:
        now=int(time.time()) if live_clock else now
        data=json.loads(raw)
        due=int(data.get('scheduled_at') or 0)
        if due>now or int(data.get('next_review_at') or 0)>now:
            continue
        if not data.get('recovery_attempts') and not data.get('next_review_at') and (now-due>900 or _BOOT_AT<=due<=_BOOT_AT+600):
            reason='启动恢复期间到点' if _BOOT_AT<=due<=_BOOT_AT+600 else '已超过原定时点，首次阻塞原因未记录'
            _recover_due(con,circle,uid,now,reason)
            continue
        try:
            result=_publish(session,con,circle,uid,now)
        except InvalidPostTarget as error:
            _recover_due(con,circle,uid,now,str(error),delay=300,gate={'state':'invalid_target'})
            continue
        if result['state'] in SUCCESS:
            published=1
            break
        if result['state'] in {'review_wait','spacing','actor_quota','anonymous_not_verified','outside_window','target_wait'}:
            reasons={'review_wait':'规则审核暂不可用','spacing':'同类发帖间隔未满足',
                     'actor_quota':'发布账号额度已用完','anonymous_not_verified':'匿名发帖能力校验未通过',
                     'outside_window':'已离开发布时段','target_wait':'平台账号或分区查询失败'}
            if result['state']=='review_wait' and model_client.routing_pilot(os.environ.get('HUYOU_SCHOOL','')):
                kind=con.execute('SELECT kind FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()[0]
                _,end,_=post_schedule.window(kind,now)
                retry_at=now+(30 if result.get('free_queue') else 300)
                if retry_at<end:
                    con.execute("UPDATE posting_queue SET value=json_set(value,'$.next_review_at',?,'$.review_wait_reason',?) "
                                "WHERE circle=? AND id=? AND state='scheduled' AND value=?",
                                (retry_at,result.get('send_detail') or reasons['review_wait'],circle,uid,raw))
                    con.commit()
                    continue
            _recover_due(con,circle,uid,now,reasons[result['state']],delay=300 if result['state'] in {'review_wait','target_wait'} else 60,gate=result)
        if result.get('model_cooldown'):
            return {'generated':0,'published':published}
    now=int(time.time()) if live_clock else now
    prepared=prepare_slots(session,con,circle,key_path,now, yield_to_dispatch=True)
    return {'generated':prepared['generated'],'published':published}


def _dispatch_due_soon(con,circle,setting,now):
    # Allow a full preparation attempt to finish before the next scheduled send.
    return con.execute("""
        SELECT 1 FROM posting_queue
        WHERE circle=? AND state='scheduled'
          AND ((kind='normal' AND ?) OR (kind='anonymous' AND ?))
          AND json_extract(value,'$.scheduled_at') BETWEEN ? AND ?
        LIMIT 1
    """,(circle,bool(setting.get('enabled')),bool(setting.get('anonymous_enabled')),
         now-900,now+300)).fetchone() is not None


def auto_prep_window(now):
    local=datetime.datetime.fromtimestamp(now,TZ)
    minutes=local.hour*60+local.minute
    deadline=local.replace(hour=7,minute=45,second=0,microsecond=0)
    return 45<=minutes<465,int(deadline.timestamp())


def catchup_missing_reason(con,circle,setting,now):
    """Detect an enabled current anonymous cycle that still has unfilled future slots."""
    if not setting.get('anonymous_enabled'):
        return ''
    begin,end,day=post_schedule.window('anonymous',now)
    if now>=end:
        return ''
    try:
        limit=int(setting.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT))
    except (TypeError,ValueError):
        limit=anonymous_rotation.DEFAULT_PER_NIGHT
    sent=len(post_schedule.cycle_sent(con,circle,'anonymous',now))
    remaining_capacity=post_schedule.safe_capacity(max(now,begin),end,post_schedule.ANONYMOUS_MIN_GAP,jitter=0.1)
    target=min(max(0,limit-sent),remaining_capacity)
    if target<=0:
        return ''
    future=0
    try:
        rows=con.execute(
            "SELECT state,value FROM posting_queue WHERE circle=? AND kind='anonymous' "
            "AND state IN ('scheduled','pending_review')",(circle,)).fetchall()
    except Exception:
        rows=[]
    for state,raw in rows:
        try:
            data=json.loads(raw)
            at=int(data.get('scheduled_at') or data.get('planned_at') or data.get('planned_slot') or 0)
        except (ValueError,TypeError,AttributeError):
            continue
        if now<=at<end:
            future+=1
    if future>=target:
        return ''
    return '当期缺排即时补备（已排 %d/%d）'%(future,target)


def claim_catchup_prep(con,circle,day,now,cooldown=600,max_attempts=6):
    """Claim one catch-up attempt per cooldown window so ticks never hammer the model."""
    con.execute('CREATE TABLE IF NOT EXISTS catchup_prep_runs(circle TEXT,day TEXT,at INTEGER,'
                'attempts INTEGER,reason TEXT,PRIMARY KEY(circle,day))')
    con.commit()
    with con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute('SELECT at,attempts FROM catchup_prep_runs WHERE circle=? AND day=?',
                        (circle,day)).fetchone()
        if not row:
            con.execute('INSERT INTO catchup_prep_runs VALUES(?,?,?,?,?)',
                        (circle,day,now,1,'当期缺排即时补备'))
            return True
        last,attempts=int(row[0] or 0),int(row[1] or 0)
        if now-last<cooldown or attempts>=max_attempts:
            return False
        con.execute('UPDATE catchup_prep_runs SET at=?,attempts=?,reason=? WHERE circle=? AND day=?',
                    (now,attempts+1,'当期缺排即时补备',circle,day))
        return True


def prep_attempted(con,circle,day):
    for table in ('daytime_prep_runs','catchup_prep_runs'):
        try:
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() \
                    and con.execute("SELECT 1 FROM %s WHERE circle=? AND day=?"%table,(circle,day)).fetchone():
                return True
        except Exception:
            pass
    return False


def dual_cycle_window(now):
    """The 01:00-05:00 low-token window where both upcoming cycles are generated."""
    local=datetime.datetime.fromtimestamp(int(now),TZ)
    minutes=local.hour*60+local.minute
    return 60<=minutes<300


def prepare_following_anonymous_cycle(session,con,circle,key_path,now,setting):
    """Generate the cycle after next_window (offset=1) during the off-peak window.

    The existing prepare loop fills next_window (today's night). This adds the
    following night so the schedule always has two fully written cycles ready,
    while the daytime catch-up path still fills only the current one.
    """
    import publisher,queue_snapshot
    if not setting.get('anonymous_enabled'):
        return 0
    begin,end,_=post_schedule.next_window('anonymous',now)
    nbegin,nend,nday=post_schedule.next_window('anonymous',begin+60)
    if nbegin<=now:
        return 0
    _admin=bool(_should_use_admin_anon(setting,os.environ.get('HUYOU_SCHOOL',circle)))
    if fp.PAUSED and not _admin:
        return 0
    try:
        users=anonymous_identity.users(session,circle,minimum=0 if _admin else 3,
                                       fallback_actor=str(session.uid) if _admin else '')
    except Exception:
        return 0
    if not users and _admin:
        users=[{'userId':str(session.uid),'userName':'管理员账号'}]
    if not users:
        return 0
    try:
        limit=int(setting.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT))
    except (TypeError,ValueError):
        limit=anonymous_rotation.DEFAULT_PER_NIGHT
    plan=post_schedule.anonymous_plan(con,circle,users,limit,nbegin,full_window=True)
    queue_snapshot.remember_plan(con,circle,'anonymous',nday,setting,plan.get('full_slots') or [])
    con.commit()
    tasks_for={}
    for task in ([] if fp.PAUSED else tasks.effective_normal(session,con,circle,users,'anonymous')):
        tasks_for.setdefault(str(task['actor']),task)
    if _admin and not tasks_for:
        tasks_for[str(session.uid)]={'id':'default:anonymous:'+str(session.uid),
                                     'actor':str(session.uid),'default':True}
    used=con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND day=? AND kind='anonymous' AND "
                     +post_schedule.QUOTA_RESERVED_SQL,(circle,nday)).fetchone()[0]
    target_total=min(limit,len(plan.get('full_slots') or []))
    if used>=target_total:
        return 0
    con.execute('CREATE TABLE IF NOT EXISTS source_draft_attempts(circle TEXT,task TEXT,day TEXT,last INTEGER,'
                'attempts INTEGER,result TEXT,PRIMARY KEY(circle,task,day))')
    generated=0
    deadline=auto_prep_window(now)[1]
    for slot in plan.get('full_slots') or []:
        at=int(slot['at'])
        if at>=nend or used>=target_total:
            break
        if occupied_slot(con,circle,'anonymous',nday,at):
            continue
        task=tasks_for.get(str(slot['actor']))
        if not task and _admin and str(slot['actor'])==str(session.uid):
            task={'id':'default:anonymous:'+str(session.uid),'actor':str(session.uid),'default':True}
        if not task:
            continue
        attempt_id='auto:anonymous:%d:cycle2'%at
        claim=con.execute('''INSERT INTO source_draft_attempts(circle,task,day,last,attempts,result)
            VALUES(?,?,?,?,1,'preparing')
            ON CONFLICT(circle,task,day) DO UPDATE SET
                last=excluded.last, attempts=source_draft_attempts.attempts+1, result='preparing'
            WHERE source_draft_attempts.attempts<3
              AND excluded.last-source_draft_attempts.last>=900''',
            (circle,attempt_id,nday,now))
        con.commit()
        if claim.rowcount!=1:
            continue
        state='跳过'
        try:
            _kwargs={'known_users':users}
            if _admin:
                _kwargs.update(explicit_actor=str(session.uid),explicit_kind='anonymous')
            with model_client.request_deadline(deadline),free_model_queue.task(),model_client.draft_checkpoint(key_path,attempt_id):
                result=publisher.generate(session,con,circle,task['id'],key_path,planned_at=at,**_kwargs)
            state=str((result or {}).get('reason') or (result or {}).get('state') or '跳过')
            if (result or {}).get('state') in ('scheduled','pending_review'):
                generated+=1
                used+=1
                state='scheduled'
        except model_client.ModelRateLimited as error:
            state=('等待低谷备稿' if isinstance(error,model_client.ModelWindowClosed)
                   else '免费模型排队' if isinstance(error,model_client.FreeQueueWait) else '模型限流等待')
            if isinstance(error,model_client.ModelUnavailable) or str(error)=='免费文字模型暂不可用':
                note_prep_model_failure(con,circle,now)
            con.execute('UPDATE source_draft_attempts SET result=? WHERE circle=? AND task=? AND day=?',
                        (state,circle,attempt_id,nday))
            con.commit()
            break
        except Exception as error:
            state=('%s：%s'%(type(error).__name__,str(error)[:160])).strip()
        con.execute('UPDATE source_draft_attempts SET result=? WHERE circle=? AND task=? AND day=?',
                    (state[:120],circle,attempt_id,nday))
        con.commit()
        if not generated and state.startswith('可用素材已经用完'):
            break
    if generated:
        con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,'posting',?,?)",
                    (circle,now,json.dumps({'action':'低谷双周期补备','day':nday,
                                           'generated':generated,'cycle':'offset1'},ensure_ascii=False)))
        con.commit()
    return generated


def missed_prep_while_offline(school,circle,midnight,now):
    window_end=midnight+465*60
    if now<window_end:
        return False
    try:
        snapshot=json.loads((Path(ONLINE_PATH)/(school+'.json')).read_text(encoding='utf-8'))
        if snapshot.get('online') is not True:
            return False
        recovered=snapshot.get('recovered_at')
        failure=snapshot.get('recovered_from')
        if not recovered:
            # Legacy QR callbacks saved online status without recording a transition.
            _,_,failure=historical_online_evidence(school,circle)
            recovered=snapshot.get('last_success_at')
            if not failure or failure<midnight-86400:
                return False
        return bool(failure and recovered and failure<window_end<=recovered<=now)
    except (OSError,ValueError,TypeError,AttributeError):
        return False


def daytime_prep_candidate(con, circle, school, setting, now, day, midnight):
    'Return the point-in-time evidence for a permitted out-of-window batch.'
    from contextlib import closing
    if not (setting.get('enabled') or setting.get('anonymous_enabled')):
        return ''
    if (fp.PAUSED and setting.get('admin_transition_day')==day
        and con.execute("SELECT 1 FROM sqlite_master WHERE name='daytime_prep_runs'").fetchone()
        and _transition_retry(con,circle,day,now) and registry.access(school).get('active')):
        return '管理员匿名切换续备'
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='posting_queue'").fetchone() and con.execute(
            "SELECT 1 FROM posting_queue WHERE circle=? AND (day=? OR created>=?) LIMIT 1",
            (circle,day,midnight)).fetchone():
        return ''
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='daytime_prep_runs'").fetchone() and con.execute(
            "SELECT 1 FROM daytime_prep_runs WHERE circle=? AND day=?",(circle,day)).fetchone():
        return ''
    entitlement=registry.access(school)
    if not entitlement.get('active'):
        return ''
    if fp.PAUSED and setting.get('admin_transition_day')==day:return '管理员匿名切换'
    with registry.connect() as reg:
        trial=reg.execute("SELECT at FROM trial_apps WHERE school=? AND promoted_at IS NULL",(school,)).fetchone() if reg.execute("SELECT 1 FROM sqlite_master WHERE name='trial_apps'").fetchone() else None
        if not trial:
            trial=reg.execute(
                "SELECT s.created FROM schools s JOIN service_access a ON a.circle=s.id "
                "WHERE s.id=? AND s.note='手机号自助注册' AND a.opened=s.created "
                "AND a.expires=s.created+259200", (school,)).fetchone()
    meta=activity._posting_meta(con,circle)
    opened=int(meta.get('first_opened') or min(meta.get('opened',{}).values(),default=0))
    if trial and trial[0]<=opened<=now<trial[0]+3*86400 and opened>=midnight and not auto_prep_window(opened)[0]:
        return '首次开启体验发帖'
    if missed_prep_while_offline(school,circle,midnight,now):
        return '离线恢复后补备'
    _renew_at = 0
    with registry.connect() as reg:
        if reg.execute("SELECT 1 FROM sqlite_master WHERE name='subscription_orders'").fetchone():
            for _circles_raw, _paid_at in reg.execute(
                "SELECT circles, paid_at FROM subscription_orders WHERE state='paid' AND paid_at>=?",
                (midnight,)).fetchall():
                try:
                    _clist = json.loads(_circles_raw or '[]')
                except Exception:
                    _clist = []
                if school in _clist:
                    _renew_at = max(_renew_at, int(_paid_at or 0))
        if reg.execute("SELECT 1 FROM sqlite_master WHERE name='billing_payments'").fetchone():
            _bp = reg.execute(
                "SELECT MAX(created) FROM billing_payments WHERE created>=? AND account=?",
                (midnight, school)).fetchone()
            _renew_at = max(_renew_at, int((_bp[0] if _bp else 0) or 0))
    if _renew_at >= midnight and not auto_prep_window(_renew_at)[0]:
        return '续期恢复自动发帖'
    failure=0
    table=con.execute("SELECT 1 FROM sqlite_master WHERE name='source_draft_attempts'").fetchone()
    if table:
        failure=con.execute(
            "SELECT MAX(last) FROM source_draft_attempts WHERE circle=? AND day=? AND task LIKE 'auto:%' "
            "AND (result LIKE '%额度已耗尽%' OR result LIKE '%额度已用完%' OR result LIKE '%余额不足%' OR result LIKE '%模型不可用%' OR result LIKE '%模型暂不可用%' OR result LIKE '%模型密钥%')",
            (circle,day)).fetchone()[0] or 0
    marker=con.execute("SELECT value FROM settings WHERE circle=? AND scope='auto_prep_model_failure'",(circle,)).fetchone()
    if marker:
        failed=int(json.loads(marker[0]).get('at') or 0)
        if failed>=midnight:failure=max(failure,failed)
    if not failure:return ''
    saved=con.execute("SELECT MAX(at) FROM events WHERE circle=? AND category='configuration' "
                      "AND detail LIKE '保存配置：model｜%' AND at>?",(circle,failure)).fetchone()[0]
    self_restored=bool(saved and not auto_prep_window(saved)[0])
    return '自配模型恢复' if self_restored else ''


def _transition_retry(con,circle,day,now):
    # 仅切换当日限流退出的圈；按原空位和额度补备，不重置发帖记录。
    row=con.execute("SELECT at FROM daytime_prep_runs WHERE circle=? AND day=? AND reason='管理员匿名切换'",(circle,day)).fetchone()
    if not row or now-row[0]<300:return False
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='source_draft_attempts'").fetchone():return False
    last=con.execute("SELECT max(last) FROM source_draft_attempts WHERE circle=? AND day=? AND task LIKE 'auto:anonymous:%' AND result IN ('免费模型排队','模型限流等待')",(circle,day)).fetchone()[0]
    if last is None or last<row[0] or now-last<300:return False
    return con.execute("SELECT count(*) FROM events WHERE circle=? AND at>=? AND category='posting' AND detail LIKE '%管理员匿名切换续备%'",(circle,now-86400)).fetchone()[0]<20


def claim_daytime_prep(con,circle,day,midnight,now,reason):
    con.execute("CREATE TABLE IF NOT EXISTS daytime_prep_runs(circle TEXT,day TEXT,at INTEGER,reason TEXT,"
                "PRIMARY KEY(circle,day))")
    con.commit()
    with con:
        con.execute('BEGIN IMMEDIATE')
        if reason=='管理员匿名切换续备':
            if not _transition_retry(con,circle,day,now):return False
            return bool(con.execute("UPDATE daytime_prep_runs SET at=? WHERE circle=? AND day=? AND reason='管理员匿名切换'",(now,circle,day)).rowcount)
        return bool(con.execute(
            "INSERT OR IGNORE INTO daytime_prep_runs SELECT ?,?,?,? WHERE NOT EXISTS "
            "(SELECT 1 FROM posting_queue WHERE circle=? AND (day=? OR created>=?))",
            (circle,day,now,reason,circle,day,midnight)).rowcount)


def note_prep_model_failure(con,circle,now):
    con.execute("INSERT INTO settings(circle,scope,value) VALUES(?,'auto_prep_model_failure',?) "
                "ON CONFLICT(circle,scope) DO UPDATE SET value=excluded.value",
                (circle,json.dumps({'at':now})))
    con.commit()


def ensure_dual_cycle_plans(con, circle, users, setting, now,*,allow_hint=True):
    """Ensure both current cycle and next cycle timelines are materialized independently."""
    import queue_snapshot
    if not users:
        return {}
    out = {}
    muted = tasks.muted_actors(con, circle)
    normal_users = [u for u in users if str(u.get('userId')) not in muted]
    for kind in ('normal', 'anonymous'):
        if fp.PAUSED and kind=='normal':continue
        enabled = setting.get('anonymous_enabled' if kind == 'anonymous' else 'enabled', False)
        if not enabled:
            continue
        out[kind] = {}
        for offset in (0, 1):
            if offset == 0:
                begin, end, day = post_schedule.window(kind, now)
                anchor = max(now, begin) if kind == 'anonymous' else now
                full_win = (kind == 'anonymous')
            else:
                begin, end, day = post_schedule.next_window(kind, now)
                anchor = begin + 60
                full_win = True
            if kind == 'anonymous':
                limit = min(anonymous_rotation.MAX_PER_NIGHT, int(setting.get('anonymous_daily_limit', anonymous_rotation.MAX_PER_NIGHT) or 0))
                plan = post_schedule.anonymous_plan(con, circle, users, limit, anchor, full_window=full_win if allow_hint else None)
                full = plan.get('full_slots') or plan.get('slots') or []
            else:
                plan = activity.plan(con, circle, normal_users, anchor)
                full = (plan.get('generation_slots') or []) + (plan.get('boost_slots') or []) + (plan.get('missed') or [])
            if full:
                queue_snapshot.remember_plan(con, circle, kind, day, setting, full)
            out[kind][offset] = {'day': day, 'count': len(full)}
    return out


def ensure_dual_cycle_timeline(session, con, circle, setting, now):
    """Fetch the school users and refresh current+next timelines; best-effort only."""
    admin_prov = _should_use_admin_anon(setting, os.environ.get('HUYOU_SCHOOL', circle))
    try:
        users = anonymous_identity.users(session, circle,
            minimum=0 if admin_prov else 3,
            fallback_actor=str(session.uid) if admin_prov else '')
    except Exception:
        return {}
    try:
        return ensure_dual_cycle_plans(con, circle, users, setting, now)
    except Exception:
        return {}


def prepare_slots(session,con,circle,key_path,now,manual_kind=None,request_id=None,*,recovery_attempts=0,yield_to_dispatch=False,manual_confirmation=None,manual_cycle=None,manual_slot=None):
    """Prepare existing plan slots without running the dispatcher."""
    import publisher,manual_schedule,queue_snapshot
    generated=0
    reason='今天没有符合发布窗口、提前量和额度的可用时点'
    setting=activity.cfg(con,circle,'posting')
    if fp.PAUSED:
        setting=dict(setting,enabled=False)
        if manual_kind=='normal' or not setting.get('anonymous_enabled') or not _should_use_admin_anon(setting,os.environ.get('HUYOU_SCHOOL',circle)):
            return {'generated':0,'state':'waiting','reason':fp.MESSAGE}
    if yield_to_dispatch and _dispatch_due_soon(con,circle,setting,int(time.time())):
        return {'generated':0,'state':'waiting','reason':'优先发送临近时点的已排帖子'}
    if not manual_kind and activity.posting_waiting_for_cutoff(con,circle,now):
        return {'generated':0,'state':'waiting','reason':'等待 01:00 新周期配置生效'}
    # 临近 01:00 有待生效配置时，上方仍等待新周期，避免用旧额度备稿。
    # 圈主明确提交的手动素材保留即时处理。
    _offpeak,prep_deadline=auto_prep_window(now)
    local=datetime.datetime.fromtimestamp(now,TZ)
    midnight=int(local.replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    calendar_day=local.date().isoformat()
    daytime=''
    if not _offpeak and not manual_kind and _ONLINE_OK is True and session.authorized:
        daytime=daytime_prep_candidate(con,circle,os.environ['HUYOU_SCHOOL'],setting,now,calendar_day,midnight)
        catchup=catchup_missing_reason(con,circle,setting,now)
        if catchup and (not daytime or prep_attempted(con,circle,calendar_day)):
            daytime='当期缺排即时补备'
    auto_prepare=_offpeak or bool(daytime)
    if daytime:
        publisher.schema(con)
        if not model_client.key_ready(key_path,activity.cfg(con,circle,'model')):
            return {'generated':0,'state':'waiting','reason':'发帖模型尚未配置'}
        if daytime=='当期缺排即时补备':
            if not claim_catchup_prep(con,circle,calendar_day,now):
                return {'generated':0,'state':'waiting','reason':'当期缺排补备冷却中'}
        elif not claim_daytime_prep(con,circle,calendar_day,midnight,now,daytime):
            return {'generated':0,'state':'waiting','reason':'本日补备已触发或已有稿件'}
        if daytime=='当期缺排即时补备':
            prep_deadline=post_schedule.window('anonymous',now)[1]
        else:
            prep_deadline=midnight+(45*60 if local.hour==0 and local.minute<45 else 86400)
        if not fp.PAUSED and daytime=='首次开启体验发帖' and 'normal_daily_limit' not in setting:
            con.execute("UPDATE settings SET value=json_set(value,'$.normal_daily_limit',20) "
                        "WHERE circle=? AND scope='posting' AND json_type(value,'$.normal_daily_limit') IS NULL",(circle,))
            con.commit()
            setting=activity.cfg(con,circle,'posting')
        _admin_anon_day=bool(_should_use_admin_anon(setting,os.environ.get('HUYOU_SCHOOL',circle)))
        try:
            daytime_users=anonymous_identity.users(session,circle,
                minimum=0 if _admin_anon_day else 3,
                fallback_actor=str(session.uid) if _admin_anon_day else '')
        except Exception:
            return {'generated':0,'state':'waiting','reason':'读取发帖账号失败'}
        daytime_plans={}
        for kind in ('normal','anonymous'):
            if not setting.get('anonymous_enabled' if kind=='anonymous' else 'enabled',False):
                continue
            if kind=='anonymous':
                anchor=max(now,post_schedule.window('anonymous',now)[0])
                users=daytime_users
                if not users and _admin_anon_day:
                    users=[{'userId':str(session.uid),'userName':'管理员账号'}]
                plan=post_schedule.anonymous_plan(con,circle,users,setting.get('anonymous_daily_limit',anonymous_rotation.MAX_PER_NIGHT),anchor,full_window=False)
                full=plan['full_slots']
            else:
                begin,_,cycle=post_schedule.window(kind,now)
                anchor=now if cycle==calendar_day else begin+86400
                muted=tasks.muted_actors(con,circle)
                users=[u for u in daytime_users if str(u.get('userId')) not in muted]
                if len(users)<3:
                    continue
                plan=activity.plan(con,circle,users,anchor,default_limit=20 if daytime=='首次开启体验发帖' else None)
                full=plan['generation_slots']+plan.get('boost_slots',[])+plan.get('missed',[])
            _,end,cycle=post_schedule.window(kind,anchor)
            if cycle==calendar_day:
                queue_snapshot.remember_plan(con,circle,kind,cycle,setting,full)
                candidates=plan['slots'] if kind=='anonymous' else plan['generation_slots']+plan.get('boost_slots',[])
                if any(now<slot['at']<end for slot in candidates):
                    daytime_plans[kind]=(anchor,users,plan)
        con.commit()
        try:
            ensure_dual_cycle_plans(con,circle,daytime_users,setting,now,allow_hint=not manual_kind)
            con.commit()
        except Exception:
            pass
        if not daytime_plans:
            return {'generated':0,'state':'waiting','reason':'本日没有剩余可用排点'}
        if daytime=='自配模型恢复':
            cfg=activity.cfg(con,circle,'model')
            try:
                key=model_client._school_key(cfg,circle,key_path)
                if not key:return {'generated':0,'state':'waiting','reason':'自配模型未生效'}
                with model_client.request_deadline(prep_deadline):
                    model_client.probe(cfg,key['key'],timeout=10)
            except (ValueError,OSError,model_client.InvalidToken):
                return {'generated':0,'state':'waiting','reason':'自配模型未通过有效性验证'}
        con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,'posting',?,?)",
                    (circle,now,json.dumps({'action':'窗口外自动补备','reason':daytime,'day':calendar_day},ensure_ascii=False)))
        con.commit()
    _quota_total=int(setting.get('normal_daily_limit') or 20)+int(setting.get('anonymous_daily_limit') or 8)
    _max_try=recovery_attempts or (60 if manual_kind else max(30,int(_quota_total*1.8)) if auto_prepare else 5)
    if manual_kind and not setting.get('anonymous_enabled' if manual_kind=='anonymous' else 'enabled',False):
        return {'state':'waiting','reason':'此类发帖开关未开启'}
    # 密钥按服务商分开存：DeepSeek 用 model-key.dpapi，其它是 model-key-<服务商>.dpapi。
    # 只判断 model-key.dpapi 会让智谱 / OpenAI / 中转站整条自动发帖静默停掉，必须按服务商解析。
    forced_request=bool(manual_kind and request_id is not None and con.execute(
        "SELECT 1 FROM manual_material_schedule WHERE circle=? AND id=? AND force_confirmed=1",
        (circle,request_id)).fetchone())
    if not forced_request and not model_client.key_ready(key_path,activity.cfg(con,circle,'model')):
        if _offpeak and not manual_kind and (setting.get('enabled') or setting.get('anonymous_enabled')):
            note_prep_model_failure(con,circle,now)
        return {'generated':0,'state':'waiting','reason':'发帖模型尚未配置'}
    cycle_users=[]
    for kind in ([manual_kind] if manual_kind else ['normal','anonymous']):
        if not setting.get('anonymous_enabled' if kind=='anonymous' else 'enabled',False):continue
        _admin_anon_mode=bool(kind=='anonymous' and _should_use_admin_anon(setting,os.environ.get('HUYOU_SCHOOL',circle)))
        _opened=activity.posting_opened(con,circle,kind,now) if not manual_kind else 0
        # 谷时预生成当晚的匿名帖：匿名窗口是 19:00–次日 06:00，
        # 00:30 时「当前窗口」还是昨晚那一轮的尾巴，今晚那一批要等 19:00 窗口打开才生成，
        # 结果全落在 DeepSeek 峰时。谷时就把今晚那一轮一起准备出来，费用直接五折。
        if daytime and kind not in daytime_plans:continue
        _plan_now=daytime_plans[kind][0] if daytime else now
        if manual_kind and manual_cycle == 'next':
            _next_begin,_next_end,_next_day=post_schedule.next_window(kind,now)
            _plan_now=int(manual_slot) if manual_slot else _next_begin+60
        elif manual_kind and manual_slot:
            _plan_now=int(manual_slot)
        if kind=='anonymous' and _offpeak and not manual_kind:
            _ab,_ae,_=post_schedule.window('anonymous',now)
            _plan_now=_ab if now<_ab else post_schedule.next_window('anonymous',now)[0]
        if kind=='normal' and _offpeak and not manual_kind:
            begin,end,_day=post_schedule.window(kind,_plan_now)
            if end<=now:
                _plan_now=begin+86400
        waiting=not daytime and bool(manual_schedule.ready_sources(con,circle,kind,post_schedule.window(kind,_plan_now)[2],1))
        season_slots=set() if manual_kind or daytime or waiting else _seasonal_slots(con,circle,kind,now)
        if season_slots and not auto_prepare:
            _plan_now=min(season_slots)
        if not (auto_prepare or manual_kind or waiting or season_slots):
            continue
        # 匿名帖和普通帖一样由填充号发。管理员自己发，平台按请求 IP 记属地（服务器在上海）。
        try:
            if daytime:
                users=daytime_plans[kind][1]
            else:
                users=anonymous_identity.users(session,circle,
                    minimum=0 if _admin_anon_mode else 3,
                    fallback_actor=str(session.uid) if _admin_anon_mode else '')
        except Exception as _e:
            if manual_kind:return {'state':'waiting','reason':'读取发帖账号失败，请检查登录状态'}


            try:
                _dup=con.execute("SELECT 1 FROM events WHERE circle=? AND category='posting' AND json_extract(detail,'$.action')='排期失败' AND at>? LIMIT 1",(circle,int(time.time())-3600)).fetchone()
                if not _dup:
                    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                        (circle,'posting',int(time.time()),json.dumps({'action':'排期失败','result':'停摆','kind':kind,'reason':'取填充账号失败：%s'%_e},ensure_ascii=False)))
                    con.commit()
            except Exception:
                pass
            continue
        # 勾了「不参与自动发帖」的账号先剔出去，再排期 —— 名额分给剩下的账号，不是空占着
        known_users=users
        if users and (not cycle_users or kind=='normal'):
            cycle_users=list(users)
        _skip=tasks.muted_actors(con,circle) if kind=='normal' else set()
        if _skip:users=[u for u in users if str(u.get('userId')) not in _skip]
        if daytime:
            plan=daytime_plans[kind][2]
        else:
            plan=post_schedule.anonymous_plan(con,circle,users,setting.get('anonymous_daily_limit',anonymous_rotation.MAX_PER_NIGHT),_plan_now,full_window=bool(_opened)) if kind=='anonymous' else activity.plan(con,circle,users,_plan_now,reuse_released=manual_kind=='normal')
        begin,end,day=post_schedule.window(kind,_plan_now)
        if now>=end:continue
        tasks_for={}
        for task in ([] if fp.PAUSED else tasks.effective_normal(session,con,circle,users,kind)):tasks_for.setdefault(task['actor'],task)
        # tasks.effective_normal 会按历史规则剔除管理员；0 个填充号时管理员就是匿名帖唯一身份。
        if kind=='anonymous' and _admin_anon_mode and not tasks_for:
            tasks_for[str(session.uid)]={'id':'default:anonymous:'+str(session.uid),
                                         'actor':str(session.uid),'default':True}
        # Prepare ahead, but never move the actual send time before the selected slot.
        # 活跃账户多出来的那些点也要一起排，不然它超出 3 条的那几条永远没机会生成
        # 手动排期要落在「空着的时点」上，不是「还没生成过的时点」。
        # 当天时点全部生成过之后 generation_slots 是空的，手动加入就会报
        # 「今天没有符合提前量和额度的可用时点」——其实排期表里还有空位。
        if manual_kind:
            main_slots=plan['slots']
        else:
            main_slots=plan['generation_slots'] if kind=='normal' else plan['slots']
        _all=list(main_slots)+list(plan.get('boost_slots') or [])
        _all.sort(key=lambda x:x['at'])
        queue_snapshot.remember_plan(con,circle,kind,day,setting,_all)
        # 一次把当天剩余时点全部准备好，队列不再只备一条。
        # 内容仍按各自 planned_at 审（时间规则用计划时刻），到点直接发，不再现场生成。
        horizon=end
        slots=[x for x in _all if now-60<=x['at']<=(end if waiting else horizon)]
        if daytime:
            slots=[x for x in slots if x['at']>now]
        slots=sorted(refill_slots(con,circle,kind,day,now,horizon,slots)+slots,key=lambda x:x['at']) if waiting else refill_slots(con,circle,kind,day,now,horizon,slots)+slots
        con.commit()
        # 匿名额度满了就别再逐个时点试：以前每个时点都会调一次生成、被额度挡回来，
        # 一天能白跑一千多次（不花钱但白查库、白记日志）。
        _anon_max=0;_anon_used=0
        if kind=='anonymous':
            _anon_max=int(setting.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT))
            _anon_used=con.execute("SELECT count(*) FROM posting_queue WHERE circle=? AND day=? AND kind='anonymous' AND "+post_schedule.QUOTA_RESERVED_SQL,(circle,day)).fetchone()[0]
            if _anon_used>=_anon_max:
                continue  # 匿名额度已满，本轮不再逐时点尝试
        # 手动排期优先用空位：先把还没被占的计划时点挑出来，
        # 有空的就别去顶替已经排好的帖子（圈主要求：新增排期不许挤掉原有的）。
        _free_manual=set()
        manual_offset=1 if (manual_kind and manual_cycle=='next') else 0
        if manual_kind and tasks_for:
            open_points=queue_snapshot.available_manual_points(con,circle,kind,setting,now,cycle_offset=manual_offset)
            by_time={slot['at']:slot for slot in slots}
            existing_counts=dict(con.execute("SELECT actor,count(*) FROM posting_queue WHERE circle=? AND day=? "
                                             "AND kind=? AND "+post_schedule.QUOTA_RESERVED_SQL+" GROUP BY actor",
                                             (circle,day,kind)))
            if kind=='normal':
                eligible=[actor for actor in tasks_for if existing_counts.get(actor,0)<3]
            else:
                eligible=list(tasks_for)
            if open_points and eligible:
                spare=min(eligible,key=lambda actor:existing_counts.get(actor,0))
                for at in open_points:
                    slot=by_time.get(at)
                    if not slot or slot['actor'] not in eligible:
                        by_time[at]={'at':at,'actor':spare}
                slots=sorted(by_time.values(),key=lambda slot:slot['at'])
            _free_manual=set(open_points)
        if manual_kind or waiting:
            try:
                _occ={r[0] for r in con.execute(
                    "SELECT json_extract(value,'$.planned_slot') FROM posting_queue "
                    "WHERE circle=? AND day=? AND kind=? "
                    "AND COALESCE(json_extract(value,'$.displaced'),0)=0 "
                    "AND state IN ('scheduled','submitted','verified')",
                    (circle,day,kind))}
                _free_manual.update(queue_snapshot.available_manual_points(
                    con,circle,kind,setting,now,[x['at'] for x in slots],cycle_offset=manual_offset))
                _lim=int(setting.get('anonymous_daily_limit',anonymous_rotation.DEFAULT_PER_NIGHT) if kind=='anonymous' else setting.get('normal_daily_limit',30))
                if not _free_manual and len(_occ)<_lim and tasks_for and now+360<end-600:
                    _left=max(now+360,begin);_right=end-600
                    _taken=sorted(x for x in _occ if _left<=x<=_right)
                    _extra_at=None
                    if _taken and _taken[-1]+1800<=_right:
                        _extra_at=min(_right,_taken[-1]+2400)
                    else:
                        _marks=[_left]+_taken+[_right]
                        _best=max(range(len(_marks)-1),key=lambda i:_marks[i+1]-_marks[i])
                        if _marks[_best+1]-_marks[_best]>=300:
                            _extra_at=_marks[_best]+(_marks[_best+1]-_marks[_best])//2
                    if _extra_at and _extra_at>now+300 and _extra_at<=end-600:
                        _extra_actor=next(iter(tasks_for.keys()))
                        slots.append({'at':_extra_at,'actor':_extra_actor})
                        slots.sort(key=lambda x:x['at'])
                        _free_manual.add(_extra_at)
            except Exception:
                _free_manual=set()
        if kind=='anonymous':
            _kind_max=max(0,_anon_max-_anon_used)
        else:
            _kind_max=_max_try
        _tried=0
        for slot in slots:
            if manual_confirmation and slot['at']!=manual_confirmation['slot']:continue
            if manual_kind and _free_manual and slot['at'] not in _free_manual:continue
            if kind=='anonymous' and _anon_used>=_anon_max:break
            if _tried>=_kind_max:break
            if kind=='anonymous' and not manual_kind and slot['at']>=end:continue
            if _opened and slot['at']<_opened:continue
            if daytime and (day!=calendar_day or slot['at']<=time.time()):continue
            task=tasks_for.get(slot['actor'])
            if not task and kind=='anonymous' and _admin_anon_mode and str(slot['actor'])==str(session.uid):
                task={'id':'default:anonymous:'+str(session.uid),'actor':str(session.uid),'default':True}
            if not task:continue
            _admin_explicit=bool(kind=='anonymous' and _admin_anon_mode and str(slot['actor'])==str(session.uid))
            existing=occupied_slot(con,circle,kind,day,slot['at'])
            nearby=post_schedule.slot_occupant(con,circle,kind,day,slot['at'],replace=existing[0] if existing else '')
            if nearby:continue
            requests=[]
            if waiting and slot['at']>int(time.time()):
                candidates=manual_schedule.ready_sources(con,circle,kind,day,100,slot_at=slot['at'],include_force=True,request_id=request_id)
                try:
                    import content_usage
                    unavailable=content_usage.unavailable([x[3] for x in candidates],circle,now,allow_history=True)
                except Exception:
                    unavailable=set()
                requests=[x for x in candidates if x[4] or x[3] not in unavailable][:1]
            seasonal=slot['at'] in season_slots and slot['at']>=time.time()+REFILL_LEAD
            auto_candidate=seasonal or (not manual_kind and auto_prepare and time.time()<prep_deadline)
            if (not auto_candidate or slot['at']>horizon) and not requests:continue
            replace_job=existing[0] if existing else None
            if (manual_kind or waiting) and replace_job and _free_manual:continue
            if replace_job and (not requests or not manual_schedule.replaceable(
                con,circle,replace_job,slot['actor'],kind,slot['at'],now
            )):continue
            if yield_to_dispatch and _dispatch_due_soon(con,circle,setting,int(time.time())):
                return {'generated':generated,'state':'waiting','reason':'优先发送临近时点的已排帖子'}
            # Limit failures and model spend, including empty-pool cases.
            con.execute('CREATE TABLE IF NOT EXISTS source_draft_attempts(circle TEXT,task TEXT,day TEXT,last INTEGER,attempts INTEGER,result TEXT,PRIMARY KEY(circle,task,day))')
            attempt_id=(task['id'] if requests else 'auto:'+kind)+':'+str(slot['at'])
            if seasonal:attempt_id+=':season'
            elif slot.get('refill'):attempt_id+=':refill'
            if requests:attempt_id+=':manual:'+str(requests[0][0])
            # Claim the attempt before calling any model so concurrent worker ticks cannot both run it.
            slot_attempt_limit=_kind_max if requests else min(3 if _offpeak else 2,_kind_max)
            claim=con.execute('''INSERT INTO source_draft_attempts(circle,task,day,last,attempts,result)
                VALUES(?,?,?,?,1,'preparing')
                ON CONFLICT(circle,task,day) DO UPDATE SET
                    last=excluded.last, attempts=source_draft_attempts.attempts+1, result='preparing'
                WHERE source_draft_attempts.attempts<%d AND
                    excluded.last-source_draft_attempts.last >=
                    CASE source_draft_attempts.result
                        WHEN '候补审核拦截' THEN 45 WHEN 'preparing' THEN 900
                        WHEN '可用素材已经用完，请先补充素材' THEN 300
                        WHEN '暂无符合账号性别设定的可用素材' THEN 300
                        WHEN '免费模型排队' THEN 30 WHEN '模型限流等待' THEN 120 ELSE 120 END''' % slot_attempt_limit,
                (circle,attempt_id,day,now))
            con.commit()
            if claim.rowcount!=1:continue
            _ok_gen=0
            try:
                if requests:
                    request,source,_,_,force_confirmed=requests[0]
                    try:
                        result=publisher.generate(session,con,circle,task['id'],key_path,planned_at=slot['at'],source_id=source,manual_request=request,replace_job=replace_job,known_users=known_users,force=bool(force_confirmed),confirmed_time_reason=(manual_confirmation or {}).get('reason',''),explicit_actor=str(session.uid) if _admin_explicit else None,explicit_kind='anonymous' if _admin_explicit else None)
                    except publisher.ManualTimeWarning as exc:
                        if not manual_kind:
                            raise
                        con.execute("DELETE FROM source_draft_attempts WHERE circle=? AND task=? AND day=? AND last=? AND result='preparing'",
                                    (circle,attempt_id,day,now))
                        con.commit()
                        return {'state':'confirmation_required','reason':str(exc),'slot':exc.slot}
                    except model_client.ModelRateLimited:
                        raise
                    except ValueError as exc:
                        result={'state':'manual_waiting','reason':str(exc)}
                else:
                    result=None
                if result is not None and result.get('state')!='scheduled':
                    reason=result.get('reason') or reason
                manual_failure=reason if requests and (result or {}).get('state')!='scheduled' else None
                if auto_candidate and slot['at']<=horizon and not replace_job and (result is None or result.get('state')!='scheduled'):
                    _gen_kwargs=({'explicit_actor':str(session.uid),'explicit_kind':'anonymous',
                                  'known_users':known_users} if _admin_explicit else {})
                    with model_client.request_deadline(min(slot['at']-60,now+150) if seasonal else prep_deadline),free_model_queue.task(),model_client.draft_checkpoint(key_path,attempt_id):
                        result=publisher.generate(session,con,circle,task['id'],key_path,planned_at=slot['at'],**_gen_kwargs)
                state=manual_failure or (result or {}).get('reason') or (result or {}).get('state','跳过')
                _ok_gen=int((result or {}).get('state') in {'pending_review','scheduled'})
                generated+=_ok_gen
                if kind=='anonymous' and _ok_gen:
                    _anon_used+=1
            except model_client.ModelRateLimited as error:
                if _offpeak and not manual_kind and (isinstance(error,model_client.ModelUnavailable)
                    or str(error)=='免费文字模型暂不可用'):
                    note_prep_model_failure(con,circle,now)
                delay_reason=('等待次日低谷备稿' if isinstance(error,model_client.ModelWindowClosed)
                              else '免费模型排队' if isinstance(error,model_client.FreeQueueWait) else '模型限流等待')
                con.execute('''UPDATE source_draft_attempts
                    SET attempts=max(0,attempts-1),result=?
                    WHERE circle=? AND task=? AND day=? AND last=? AND result='preparing' ''',
                    (delay_reason,circle,attempt_id,day,now))
                con.commit()
                return {'generated':generated,'state':'waiting','reason':str(error)}
            except publisher.CandidateBlocked:state='候补审核拦截'
            except Exception as e:

                # 把真实原因吞掉了 —— 圈主看不出是数据库锁、权限还是代码 bug，
                # 我们也只能靠猜。现在把异常类型和原话带出来。
                if isinstance(e,ValueError):
                    state=str(e)[:300]
                else:
                    state=('%s：%s' % (type(e).__name__,str(e)[:200])).strip()
            if seasonal and _ok_gen:
                con.execute("UPDATE posting_queue SET value=json_set(value,'$.season_refill',0,'$.refill',0) WHERE circle=? AND kind=? AND day=? AND state='cancelled' AND json_extract(value,'$.season_refill')=1 AND json_extract(value,'$.planned_slot')=?",(circle,kind,day,slot['at']))
            if not seasonal and state in ('可用素材已经用完，请先补充素材','暂无符合账号性别设定的可用素材'):
                con.execute('''UPDATE source_draft_attempts
                    SET attempts=max(0,attempts-1),result=?
                    WHERE circle=? AND task=? AND day=? AND last=? AND result='preparing' ''',
                    (state,circle,attempt_id,day,now))
                con.commit()
                if not manual_kind and state=='可用素材已经用完，请先补充素材':
                    break
            else:
                con.execute('UPDATE source_draft_attempts SET result=? WHERE circle=? AND task=? AND day=?',(state,circle,attempt_id,day));con.commit()
                _tried+=1
            if manual_kind:
                assigned=con.execute(
                    "SELECT json_extract(q.value,'$.scheduled_at') FROM manual_material_schedule r "
                    "JOIN posting_queue q ON q.circle=r.circle AND q.id=r.queue_id AND q.state='scheduled' "
                    "WHERE r.circle=? AND r.id=? AND r.state='assigned'",(circle,request_id)).fetchone()
                if assigned:return {'state':'scheduled','scheduled_at':assigned[0]}
                if state not in ('scheduled','跳过'):reason=state
                # Avoid repeated synchronous model work on a rejected candidate.
                if state!='scheduled':break
            if _tried>=_kind_max:break
    if _offpeak and not manual_kind and dual_cycle_window(now) and setting.get('anonymous_enabled'):
        try:
            generated+=prepare_following_anonymous_cycle(session,con,circle,key_path,now,setting)
        except Exception as error:
            errlog.note('低谷双周期补备失败',circle,message=type(error).__name__+':'+str(error)[:160])
    if cycle_users:
        try:
            ensure_dual_cycle_plans(con,circle,cycle_users,setting,now,allow_hint=not manual_kind)
            con.commit()
        except Exception:
            pass
    if manual_kind:
        # 手动排期失败时留一条诊断：到底是没时点、没账号、还是没任务。
        try:
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                        (circle, 'posting', int(time.time()),
                         json.dumps({'action': '手动排期诊断',
                                     'slots': len(slots) if 'slots' in dir() else -1,
                                     'waiting': bool(waiting) if 'waiting' in dir() else None,
                                     'users': len(users) if 'users' in dir() else -1,
                                     'tasks': len(tasks_for) if 'tasks_for' in dir() else -1,
                                     'free': len(_free_manual) if '_free_manual' in dir() else -1,
                                     'request': request_id,
                                     'reason': reason}, ensure_ascii=False)))
            con.commit()
        except Exception:
            pass
    return {'generated':generated,'state':'waiting','reason':reason}
