"""School-scoped retention of acknowledged filler posts. No profile changes."""
import datetime,json,threading,time
from zoneinfo import ZoneInfo
import activity,post_schedule,anonymous_identity
TZ=ZoneInfo('Asia/Shanghai')
LOCK=threading.Lock()
DELETE='/circle/bump/feed/delete/v20'
SHOW='/v7/feeds/show'
SCOPE='post_retention'
MAX_ATTEMPTS=6

def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS post_cleanup(
      circle TEXT,feed TEXT,job TEXT,actor TEXT,kind TEXT,published INTEGER,due INTEGER,
      state TEXT,attempts INTEGER DEFAULT 0,next_attempt INTEGER DEFAULT 0,
      error TEXT DEFAULT '',updated INTEGER,PRIMARY KEY(circle,feed))""")

def config(con,circle):
    value=activity.cfg(con,circle,SCOPE)
    days=value.get('days',2)
    if isinstance(days,bool) or not isinstance(days,int) or not 0<=days<=3:return {'enabled':False,'days':2}
    return dict(value,enabled=value.get('enabled') is True,days=days)

def due_at(kind,published,days):
    _,end,_=post_schedule.window(kind,published)
    return int((datetime.datetime.fromtimestamp(end,TZ)+datetime.timedelta(days=days)).timestamp())

def protected_anonymous_feeds(con,circle,admin):
    if not admin or not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='posting_queue'").fetchone():
        return set()
    feeds=set()
    for (raw,) in con.execute("SELECT value FROM posting_queue WHERE circle=? AND actor=? AND kind='anonymous'",
                              (circle,str(admin))):
        try:
            feed=str(json.loads(raw).get('feed_id') or '')
        except (ValueError,TypeError,AttributeError):
            continue
        if feed.isdigit():
            feeds.add(feed)
    return feeds


def discover(con,circle,admin,now):
    cfg=config(con,circle)
    if not cfg.get('enabled'):return
    schema(con);activity.cfg(con,circle,'posting')
    tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    admin_feeds=protected_anonymous_feeds(con,circle,admin)
    protection='管理员发布的匿名帖，自动保护'
    con.execute("UPDATE post_cleanup SET state='protected',error=?,next_attempt=0,updated=? "
                "WHERE circle=? AND actor=? AND kind='anonymous' AND state NOT IN ('deleted','protected')",
                (protection,now,circle,str(admin)))
    con.executemany("UPDATE post_cleanup SET state='protected',error=?,next_attempt=0,updated=? "
                    "WHERE circle=? AND feed=? AND state NOT IN ('deleted','protected')",
                    ((protection,now,circle,feed) for feed in admin_feeds))
    if 'posting_queue' not in tables:return
    times={}
    if 'events' in tables:
        for stamp,raw in con.execute("SELECT at,detail FROM events WHERE circle=? AND category='posting' AND json_valid(detail)",(circle,)):
            d=json.loads(raw)
            if not isinstance(d,dict):continue
            if d.get('action')=='排期发布' and d.get('result') in ('submitted','verified') and d.get('job'):
                k=str(d['job']);times[k]=min(times.get(k,int(stamp)),int(stamp))
    if 'material_catalog' in tables:
        for job,stamp in con.execute("SELECT job,published FROM material_catalog WHERE circle=? AND published>0",(circle,)):
            if job:times.setdefault(str(job),int(stamp))
    protected=set()
    if 'long_term_personas' in tables:
        protected={str(r[0]) for r in con.execute("SELECT identity FROM long_term_personas WHERE circle=?",(circle,))}
    for job,actor,kind,raw in con.execute("SELECT id,actor,kind,value FROM posting_queue WHERE circle=? AND state IN ('submitted','verified')",(circle,)):
        if not actor or str(actor)==str(admin):continue
        if str(actor) in protected:continue
        d=json.loads(raw);feed=str(d.get('feed_id') or '')
        stamp=int(d.get('published_at') or times.get(str(job)) or 0)
        if not feed.isdigit() or feed in admin_feeds or not stamp or kind not in ('normal','anonymous'):continue
        due=due_at(kind,stamp,int(cfg.get('days',2)))
        con.execute("INSERT OR IGNORE INTO post_cleanup(circle,feed,job,actor,kind,published,due,state,updated) VALUES(?,?,?,?,?,?,?,'queued',?)",
                    (circle,feed,job,str(actor),kind,stamp,due,now))
        con.execute("UPDATE post_cleanup SET due=? WHERE circle=? AND feed=? AND state NOT IN ('deleted','protected','failed')",(due,circle,feed))

def blocked(con,circle,admin,kind,now):
    if not config(con,circle).get('enabled'):return False
    discover(con,circle,admin,now)
    return bool(con.execute("SELECT 1 FROM post_cleanup WHERE circle=? AND kind=? AND due<=? AND state NOT IN ('deleted','protected','failed') LIMIT 1",(circle,kind,now)).fetchone())

def detail(session,feed):
    r=session.core(SHOW,{'feed_id':str(feed)})
    if r.get('status')==301003:return {'_missing':True}
    if r.get('status')!=100000:raise ValueError('无法确认帖子状态（平台状态 %s）'%r.get('status'))
    f=(r.get('data') or {}).get('sourceFeed') or {}
    if not f:raise ValueError('平台未返回可核验的帖子')
    return f

def gone(feed):
    return str(feed.get('content') or '').strip()=='该动态已删除'

def log(con,circle,row,state,reason,now):
    con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)",(circle,'posting',now,json.dumps(
        {'action':'自动清理帖子','job':row[1],'feed_id':row[0],'actor_id':row[2],'kind':row[3],
         'result':{'deleted':'已删除','retry':'待重试','protected':'已保护','failed':'已放弃'}.get(state,'待重试'),
         'reason':reason,'url':'https://hy.sns.sohu.com/?feedDetail='+row[0]},ensure_ascii=False)))

def completed(con,circle,row,now,reason='平台回读确认已删除'):
    feed,job,actor,kind,*_=row
    for uid,raw in con.execute("SELECT id,value FROM posting_queue WHERE circle=? AND id=?",(circle,job)).fetchall():
        d=json.loads(raw);d.update(deleted_at=now,deleted_by='retention')
        con.execute("UPDATE posting_queue SET state='deleted',value=? WHERE circle=? AND id=?",(json.dumps(d,ensure_ascii=False),circle,uid))
    tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'comment_jobs' in tables:
        con.execute("UPDATE comment_jobs SET state='cancelled',detail='原帖已自动清理' WHERE circle=? AND feed_id=? AND state IN ('pending','waiting','scheduled','retry')",(circle,feed))
    if 'comment_review' in tables:
        con.execute("UPDATE comment_review SET state='rejected',decided=? WHERE circle=? AND feed_id=? AND state='pending'",(now,circle,feed))
    con.execute("UPDATE post_cleanup SET state='deleted',error='',updated=? WHERE circle=? AND feed=?",(now,circle,feed))
    log(con,circle,row,'deleted',reason,now)
    # Keep source published: deliberate cleanup must never recycle material or republish it.

def _settle_gone(con,circle,feed,job,reason,now):
    """平台回读已不存在：本地队列/素材一起结案，别留着 verified 被反复扫。"""
    row=con.execute('SELECT value FROM posting_queue WHERE circle=? AND id=?',(circle,job)).fetchone()
    if row:
        try:d=json.loads(row[0])
        except Exception:d={}
        d.update(deleted_at=now,deleted_by='patrol',delete_reason=str(reason)[:200])
        con.execute("UPDATE posting_queue SET state='deleted',value=? WHERE circle=? AND id=?",
                    (json.dumps(d,ensure_ascii=False),circle,job))
    tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'comment_jobs' in tables:
        con.execute("UPDATE comment_jobs SET state='cancelled',detail='原帖已被内容巡查删除' WHERE circle=? AND feed_id=? AND state IN ('pending','waiting','scheduled','retry')",(circle,feed))
    if 'comment_review' in tables:
        con.execute("UPDATE comment_review SET state='rejected',decided=? WHERE circle=? AND feed_id=? AND state='pending'",(now,circle,feed))
    mrow=con.execute('SELECT source,digest FROM material_catalog WHERE circle=? AND job=?',(circle,job)).fetchone()
    con.execute("UPDATE material_catalog SET state='deleted',job=NULL,scheduled=NULL,reason=? WHERE circle=? AND job=?",
                ('内容巡查删除：平台回读帖子已不存在',circle,job))
    if mrow:
        try:
            import material_store
            material_store.block(con,circle,mrow[0],mrow[1] or '')
        except Exception:
            pass
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'content_patrol',now,json.dumps(
        {'action':'自动删除帖子','job':job,'feed_id':feed,'result':'平台已不存在，已核对',
         'reason':str(reason)[:300],'url':'https://hy.sns.sohu.com/?feedDetail='+feed},ensure_ascii=False)))
    con.commit()


def remove_for_patrol(session,con,circle,feed,job,actor,kind,reason,now=None):
    """内容巡查确认违规后立即删帖。

    跟定时清理共用同一套归属/身份校验，但这里是删「内容有问题」的帖子：
    删成功后素材不再回库，并永久挡住同一来源/同一内容，防止再被抓回来。
    """
    now=int(time.time() if now is None else now)
    feed=str(feed or '');job=str(job or '');actor=str(actor or '')
    if (kind=='anonymous' and actor==str(session.uid)) or feed in protected_anonymous_feeds(con,circle,session.uid):
        return {'state':'protected','reason':'管理员发布的匿名帖，自动保护'}
    before=detail(session,feed)
    if before.get('_missing'):
        _settle_gone(con,circle,feed,job,reason,now)
        return {'state':'missing'}
    if gone(before):
        _settle_gone(con,circle,feed,job,reason,now)
        return {'state':'deleted'}
    owner=str((before.get('circle') or {}).get('circleId') or before.get('circleId') or '')
    if owner and owner!=str(circle):raise ValueError('帖子圈子归属不符，未删除')
    try:
        users={str(u.get('userId')) for u in anonymous_identity.users(session,circle)}
    except Exception as error:
        raise ValueError('无法读取本圈填充账号，未删除') from error
    if not actor or actor==str(session.uid) or actor not in users:
        raise ValueError('身份不在本圈填充账号中，未删除')
    if kind=='normal' and str(before.get('userId') or '')!=actor:
        raise ValueError('帖子作者与发布记录不符，未删除')
    if not owner:
        proof=con.execute("SELECT actor,kind,value FROM posting_queue WHERE circle=? AND id=? AND state IN ('submitted','verified','unknown')",(circle,job)).fetchone()
        if not proof or str(proof[0])!=actor or proof[1]!=kind or str(json.loads(proof[2]).get('feed_id') or '')!=feed:
            raise ValueError('缺少本圈发布凭据，未删除')
    result=session.core(DELETE,{'circle_id':circle,'feed_id':feed},post=True)
    after=detail(session,feed)
    # 301003（feed not exist）同样是已删除，不能只认「该动态已删除」文案。
    if not (gone(after) or after.get('_missing')):raise ValueError('删除未确认（平台状态 %s）'%result.get('status'))
    row=con.execute('SELECT value FROM posting_queue WHERE circle=? AND id=?',(circle,job)).fetchone()
    if row:
        try:d=json.loads(row[0])
        except Exception:d={}
        d.update(deleted_at=now,deleted_by='patrol',delete_reason=str(reason)[:200])
        con.execute("UPDATE posting_queue SET state='deleted',value=? WHERE circle=? AND id=?",(json.dumps(d,ensure_ascii=False),circle,job))
    tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'comment_jobs' in tables:
        con.execute("UPDATE comment_jobs SET state='cancelled',detail='原帖已被内容巡查删除' WHERE circle=? AND feed_id=? AND state IN ('pending','waiting','scheduled','retry')",(circle,feed))
    if 'comment_review' in tables:
        con.execute("UPDATE comment_review SET state='rejected',decided=? WHERE circle=? AND feed_id=? AND state='pending'",(now,circle,feed))
    # 违规内容不能再回素材库；来源和内容指纹一起拉黑，防止下次采集又进来。
    mrow=con.execute('SELECT source,digest FROM material_catalog WHERE circle=? AND job=?',(circle,job)).fetchone()
    con.execute("UPDATE material_catalog SET state='deleted',job=NULL,scheduled=NULL,reason=? WHERE circle=? AND job=?",
                ('内容巡查删除：'+str(reason)[:200],circle,job))
    if mrow:
        try:
            import material_store
            material_store.block(con,circle,mrow[0],mrow[1] or '')
        except Exception:
            pass
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'content_patrol',now,json.dumps(
        {'action':'自动删除帖子','job':job,'feed_id':feed,'actor_id':actor,'kind':kind,'result':'已删除',
         'reason':str(reason)[:300],'url':'https://hy.sns.sohu.com/?feedDetail='+feed},ensure_ascii=False)))
    return {'state':'deleted'}


def tick(session,con,circle,now=None):
    now=int(time.time() if now is None else now)
    if not config(con,circle).get('enabled'):return {'deleted':0}
    if not LOCK.acquire(blocking=False):return {'busy':True}
    try:
        discover(con,circle,session.uid,now);con.commit()
        rows=con.execute("SELECT feed,job,actor,kind,attempts FROM post_cleanup WHERE circle=? AND due<=? AND next_attempt<=? AND state NOT IN ('deleted','protected','failed') ORDER BY due,feed LIMIT 5",(circle,now,now)).fetchall()
        if not rows:return {'deleted':0}
        try:
            users={str(u.get('userId')) for u in anonymous_identity.users(session,circle)}
        except Exception:
            message='无法读取本圈填充账号，未删除，将自动重试'
            for row in rows:
                # 同一类缺陷：这条路径以前也不给 attempts 加一，读不到账号时会永远 120 秒重试一次。
                tries=int(row[4])+1
                if tries>=MAX_ATTEMPTS:
                    con.execute("UPDATE post_cleanup SET state='failed',attempts=?,error=?,next_attempt=0,updated=? WHERE circle=? AND feed=?",(tries,message,now,circle,row[0]))
                    log(con,circle,row,'failed',message,now)
                else:
                    delay=min(3600,120*(2**min(tries,4)))
                    con.execute("UPDATE post_cleanup SET state='retry',attempts=?,next_attempt=?,error=?,updated=? WHERE circle=? AND feed=?",(tries,now+delay,message,now,circle,row[0]))
            con.commit()
            return {'deleted':0,'error':message}
        count=0;started=time.monotonic()
        for row in rows:
            if time.monotonic()-started>25:break
            feed,job,actor,kind,attempts=row
            # Recheck switch on each item. Defaults remain disabled for every school.
            if not config(con,circle).get('enabled'):break
            if actor==str(session.uid) or actor not in users:
                con.execute("UPDATE post_cleanup SET state='protected',error='身份不在本圈填充账号中，未删除',updated=? WHERE circle=? AND feed=?",(now,circle,feed))
                log(con,circle,row,'protected','身份不在本圈填充账号中，未删除',now);con.commit();continue
            try:
                before=detail(session,feed)
                if before.get('_missing'):
                    old=con.execute('SELECT error FROM post_cleanup WHERE circle=? AND feed=?',(circle,feed)).fetchone()
                    if old and old[0]=='帖子不存在，等待复核':
                        completed(con,circle,row,now,'平台连续回读确认帖子不存在');con.commit();count+=1
                    else:
                        con.execute("UPDATE post_cleanup SET state='retry',next_attempt=?,error='帖子不存在，等待复核',updated=? WHERE circle=? AND feed=?",(now+300,now,circle,feed));con.commit()
                    continue
                if not gone(before):
                    owner=str((before.get('circle') or {}).get('circleId') or before.get('circleId') or '')
                    if owner and owner!=str(circle):raise ValueError('帖子圈子归属不符，未删除')
                    if not owner:
                        proof=con.execute("SELECT actor,kind,value FROM posting_queue WHERE circle=? AND id=? AND state IN ('submitted','verified')",(circle,job)).fetchone()
                        if not proof or str(proof[0])!=str(actor) or proof[1]!=kind or str(json.loads(proof[2]).get('feed_id') or '')!=str(feed):
                            raise ValueError('缺少本圈发布凭据，未删除')
                    if kind=='normal' and str(before.get('userId') or '')!=actor:raise ValueError('帖子作者与发布记录不符，未删除')
                    con.execute("UPDATE post_cleanup SET state='processing',attempts=attempts+1,updated=? WHERE circle=? AND feed=?",(now,circle,feed));con.commit()
                    result=session.core(DELETE,{'circle_id':circle,'feed_id':feed},post=True)
                    # Always read back, including timeouts/failed acknowledgements on later attempts.
                    after=detail(session,feed)
                    if not gone(after):raise ValueError('删除未确认（平台状态 %s）'%result.get('status'))
                completed(con,circle,row,now);con.commit();count+=1
            except Exception as error:
                message=str(error)[:240] if isinstance(error,ValueError) else type(error).__name__

                # 退避恒为 120 秒、也没有终止条件 —— 主校 4 条帖子被重试了 1302 次。
                # 现在失败也计数：120s → 240 → 480 → 960 → 1920，满 6 次标 failed 停手并留痕。
                tries=int(attempts)+1
                if tries>=MAX_ATTEMPTS:
                    con.execute("UPDATE post_cleanup SET state='failed',attempts=?,error=?,next_attempt=0,updated=? WHERE circle=? AND feed=?",(tries,message,now,circle,feed))
                    log(con,circle,row,'failed',message,now);con.commit()
                else:
                    delay=min(3600,120*(2**min(tries,4)))
                    con.execute("UPDATE post_cleanup SET state='retry',attempts=?,next_attempt=?,error=?,updated=? WHERE circle=? AND feed=?",(tries,now+delay,message,now,circle,feed))
                    log(con,circle,row,'retry',message,now);con.commit()
        return {'deleted':count}
    finally:LOCK.release()

def handle(con,circle,body):
    schema(con);action=body.get('action','list')
    if action=='save':
        raise ValueError('定时自动删帖功能已下线，无法保存或开启')
    if action!='list':raise ValueError('操作无效')
    cfg=config(con,circle)
    rows=[dict(zip(['feed','actor','kind','published','due','state','error','updated'],r)) for r in con.execute("SELECT feed,actor,kind,published,due,state,error,updated FROM post_cleanup WHERE circle=? ORDER BY updated DESC LIMIT 30",(circle,))]
    return {'enabled':False,'days':int(cfg.get('days',2)),'frozen':True,'items':rows}
