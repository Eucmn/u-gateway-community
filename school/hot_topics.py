import filler_pause as fp
import json,time,secrets,re,urllib.request,urllib.error,datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlsplit
import hashlib,hmac,base64
import humanize
import vision
import vault
import model_client
import source_editor

_SCHEDULE_CONFIRM_SECRET=secrets.token_bytes(32)



def _next_manual_slot(con, circle, kind, now):
    """Strictly isolate target queue by kind ('anonymous' vs 'normal'),
    prioritize current cycle -> next cycle, and reject when both cycles are full."""
    qkind = 'anonymous' if str(kind) == 'anonymous' else 'normal'
    msg_both_full = '当期与下一期排期均已满，请先移除已有排期后再添加'
    import activity, queue_snapshot, manual_schedule, post_schedule
    settings = activity.cfg(con, circle, 'posting')
    # 1) 优先填入「当期」第一个空位
    planned_cur = queue_snapshot.planned_points(con, circle, qkind, settings, now, cycle_offset=0)
    avail_cur = queue_snapshot.available_manual_points(con, circle, qkind, settings, now, points=planned_cur, cycle_offset=0)
    if avail_cur:
        return {'full': False, 'slot_at': int(avail_cur[0]), 'remaining': len(avail_cur), 'kind': qkind, 'cycle': 'current', 'day': post_schedule.window(qkind, now)[2]}
    # 2) 「当期」已满时，顺位填入「下一期」第一个空位
    planned_next = queue_snapshot.planned_points(con, circle, qkind, settings, now, cycle_offset=1)
    avail_next = queue_snapshot.available_manual_points(con, circle, qkind, settings, now, points=planned_next, cycle_offset=1)
    if avail_next:
        return {'full': False, 'slot_at': int(avail_next[0]), 'remaining': len(avail_next), 'kind': qkind, 'cycle': 'next', 'day': post_schedule.next_window(qkind, now)[2]}
    # 3) 判断是否两期均已排满
    _, end_cur, day_cur = post_schedule.window(qkind, now)
    elig_cur = [at for at in planned_cur if now + manual_schedule.LEAD_SECONDS <= at < end_cur]
    full_cur = (not elig_cur) or all(post_schedule.slot_occupant(con, circle, qkind, day_cur, at) for at in elig_cur)
    begin_next, end_next, day_next = post_schedule.next_window(qkind, now)
    elig_next = [at for at in planned_next if max(begin_next, now + manual_schedule.LEAD_SECONDS) <= at < end_next]
    full_next = (not elig_next) or all(post_schedule.slot_occupant(con, circle, qkind, day_next, at) for at in elig_next)
    if (elig_cur or elig_next) and full_cur and full_next:
        return {'full': True, 'slot_at': None, 'remaining': 0, 'kind': qkind, 'cycle': None, 'day': None, 'message': msg_both_full}
    enabled = settings.get('anonymous_enabled' if qkind == 'anonymous' else 'enabled')
    if planned_cur or planned_next or enabled:
        label = '匿名' if qkind == 'anonymous' else '普通'
        message = f'当期与下一期均没有可用的{label}发帖时点' if (planned_cur or planned_next or now >= end_cur) else f'当前还没有可用的{label}排点，请等待排期生成'
        return {'full': False, 'slot_at': None, 'remaining': 0, 'kind': qkind, 'cycle': None, 'day': None, 'message': message}
    return {'full': False, 'slot_at': None, 'remaining': 0, 'kind': qkind, 'cycle': None, 'day': None}

def schedule_confirmation(scope, slot, reason, now):
    payload=json.dumps([scope,slot,reason,now+300],ensure_ascii=False,separators=(',',':')).encode()
    signature=hmac.digest(_SCHEDULE_CONFIRM_SECRET,payload,'sha256')
    return base64.urlsafe_b64encode(signature+payload).decode()


def read_schedule_confirmation(token, scope, now):
    try:
        if not isinstance(token,str) or len(token)>5000:
            raise ValueError()
        signed=base64.b64decode(token,altchars=b'-_',validate=True)
        signature,payload=signed[:32],signed[32:]
        if not hmac.compare_digest(signature,hmac.digest(_SCHEDULE_CONFIRM_SECRET,payload,'sha256')):
            raise ValueError()
        bound,slot,reason,expires=json.loads(payload)
        if bound!=scope or now>=expires or now>=slot:
            raise ValueError()
    except (ValueError,TypeError):
        raise ValueError('内容、排点或确认已失效，请重新选择排期') from None
    return {'slot':slot,'reason':reason}


def anon_send_open(now=None):
    """匿名素材能不能现在手动发。19:00 到次日 07:00 之间可以。"""
    h = (now or datetime.datetime.now()).hour
    return h >= 19 or h < 7

def image_url(value):
    value=str(value or "")
    if value.startswith("http://"):value="https://"+value[7:]
    u=urlsplit(value)
    if u.scheme!="https" or not u.hostname or not u.hostname.endswith(".cdn.sohucs.com") or u.username or u.password or u.port not in (None,443):return ""
    return value

def images(feed):
    result=[]
    for pic in (feed.get("picFeed") or {}).get("pics",[])[:9]:
        original=image_url(pic.get("rp") or pic.get("bp") or pic.get("tp"))
        thumb=image_url(pic.get("tp") or pic.get("bp") or pic.get("rp"))
        if original and thumb:result.append({"url":original,"thumbnail":thumb,"width":pic.get("bw"),"height":pic.get("bh")})
    return result

RULE='hot-topic-v2'

def _decode(raw):
    for enc in ('utf-8','gbk','gb18030'):
        try:return raw.decode(enc)
        except Exception:pass
    return raw.decode('utf-8','ignore')

def _meta(text,*names):
    import html as _html
    for name in names:
        for pat in (r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]*?content=["\'](.*?)["\']',
                    r'<meta[^>]+content=["\'](.*?)["\'][^>]*?(?:property|name)=["\']%s["\']'):
            m=re.search(pat%re.escape(name),text,re.I|re.S)
            if m:return _html.unescape(m.group(1)).strip()
    return ''

URL_PAT=re.compile(r'https?://[^\s<>"\'，。；：！？、（）【】《》]+',re.I)

def pick_url(text):
    """从一段分享文字里把真正的链接揪出来。

    狐友点分享复制出来的是一整段「帖子第一句 | 狐友 https://...」，
    直接当网址解析会失败，所以先剥出 http(s) 开头那一段。
    """
    m=URL_PAT.search(str(text or ''))
    return m.group(0).rstrip('.,;:!?)]}>\'"') if m else ''

def feed_id_of(url):
    """狐友自家帖子链接里带着帖子编号；不是狐友链接就返回空串。"""
    u=urlsplit(url or '')
    host=(u.hostname or '').lower()
    if host!='sohu.com' and not host.endswith('.sohu.com'):return ''
    from urllib.parse import parse_qs
    q=parse_qs(u.query)
    for key in ('feedDetail','feed_id','feedId'):
        v=(q.get(key) or [''])[0]
        if v.isdigit():return v
    return ''

def link_content(value,session=None):
    """把粘进来的链接，或者一整段分享文字，抓成一段可用的素材文字。"""
    text=str(value or '').strip()
    if not text:raise ValueError('请粘贴帖子链接')
    if '小程序://' in text:
        raise ValueError('小程序链接读不出内容，请把帖子文字复制到下面的框里')
    url=pick_url(text)
    if not url:raise ValueError('没找到链接，请把帖子的文字复制到下面的框里')
    fid=feed_id_of(url)
    if fid:
        # 狐友的网页是纯前端渲染的，爬网页只能拿到「校园生活从狐友开始」这种标题。
        # 要正文只能走接口。
        if session is None:raise ValueError('读取狐友帖子需要先登录管理员账号')
        try:r=session.core('/v7/feeds/show',{'feed_id':fid})
        except Exception:raise ValueError('打不开这条帖子，请把文字复制下来贴到下面的框里')
        feed=((r.get('data') or {}).get('sourceFeed') or {})
        content=re.sub(r'\s+',' ',str(feed.get('content') or '')).strip()
        if not content:raise ValueError('这条帖子读不出文字，请把文字复制下来贴到下面的框里')
        pics=images(feed)
        return {'content':content[:3000],'title':content[:60],'image':pics[0]['url'] if pics else '','images':[{'url':p['url'],'thumbnail':p['thumbnail'],'width':p['width'],'height':p['height']} for p in pics[:9]],'url':url}
    u=urlsplit(url)
    if u.scheme not in ('http','https') or not u.hostname:
        raise ValueError('请粘贴帖子链接')
    req=urllib.request.Request(str(url).strip(),headers={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36','Accept-Language':'zh-CN,zh;q=0.9'})
    try:raw=urllib.request.urlopen(req,timeout=12).read()
    except Exception:raise ValueError('打不开这个链接，可能需要登录，或者网络不通')
    text=_decode(raw)
    if not text:raise ValueError('链接内容读不出来')
    content=_meta(text,'og:description','description','twitter:description')
    title=_meta(text,'og:title','twitter:title')
    if not title:
        m=re.search(r'<title[^>]*>(.*?)</title>',text,re.I|re.S)
        if m:title=re.sub(r'\s+',' ',m.group(1)).strip()
    if not content:
        m=re.search(r'<p[^>]*>(.*?)</p>',text,re.I|re.S)
        if m:content=re.sub(r'<[^>]+>','',m.group(1)).strip()
    content=re.sub(r'\s+',' ',content or '').strip()
    if not content and title:content=title
    if not content or len(content)<4:raise ValueError('这个链接里没有可用的文字，请把文字复制下来贴到下面的框里')
    pic=_meta(text,'og:image','twitter:image')
    return {'content':content[:3000],'title':title[:200],'image':image_url(pic) if pic else '','images':[],'url':str(url).strip()}

def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS image_reviews(id TEXT PRIMARY KEY,circle TEXT,source TEXT,value TEXT,created INTEGER)')
    con.execute('CREATE TABLE IF NOT EXISTS hot_sources(circle TEXT,id TEXT,value TEXT,PRIMARY KEY(circle,id))')
    con.execute('CREATE TABLE IF NOT EXISTS hot_drafts(id TEXT PRIMARY KEY,circle TEXT,source TEXT,actor TEXT,value TEXT,created INTEGER)')
def handle(session,con,circle,body,key_path,connect=None,*,library_read_only=False):
    action=body.get('action','list')
    if not library_read_only or action!='list':schema(con)
    if fp.PAUSED:
        if action=='draft':raise ValueError(fp.MESSAGE)
        if action in ('schedule_check','schedule_add','send'):
            row=con.execute('SELECT kind FROM material_catalog WHERE circle=? AND id=?',(circle,str(body.get('id') or ''))).fetchone()
            if row and row[0]!='anonymous':raise ValueError(fp.MESSAGE)
            if action=='send' and not fp.admin(session,body.get('actor')):raise ValueError(fp.MESSAGE)
    if action=='record_delete':
        import posting_record_delete
        result=posting_record_delete.delete(session,con,circle,int(body.get('id') or 0))
        if not isinstance(result,dict) or result.get('state') not in ('deleted','protected'):
            raise ValueError('删除未确认，请刷新后核对')
        return result
    if action=='refresh':
        # 采集要 3~4 分钟，超过 nginx 的 180 秒上限。点了先返回，前端轮询 refresh_status。
        import material_importer
        return material_importer.start(session,con,circle,key_path,connect=connect)
    if action=='refresh_status':
        import material_importer
        return material_importer.status(circle)
    # V0.96：离线审稿素材包（塔菲从外部来源拉取+人工审过，放在 import/ 目录）
    if action=='package-list':
        import material_package
        items=material_package.packages()
        for it in items:
            st=material_package.status(con,it['name'])
            # total 以文件里实际条数为准：没导过的包在库里没有行，status 会给 0，
            # 之前这里直接 update 把真实条数盖成了 0，圈主看到「0 条」以为没内容。
            st.pop('total',None)
            it.update({k:v for k,v in st.items() if k!='name'})
        return {'items':items}
    if action=='package-import':
        import material_package
        return material_package.start(connect,circle,key_path,str(body.get('name') or ''))
    if action=='package-status':
        import material_package
        return material_package.status(con,str(body.get('name') or ''))
    if action in ('school_rule_adapt','school_rule_test'):
        import school_content_rules
        return school_content_rules.preview(con,circle,key_path,body)
    if action in ('school_rule_list','school_rule_add','school_rule_delete'):
        import school_content_rules
        return school_content_rules.handle(con,circle,body)
    if action=='schedule_comment_preview':
        import scheduled_comments
        con.commit()
        # 非 pending 素材（已排期/已发/已跳过/已归档）查不了关联评论，
        # 以前直接抛错，前端统一显示「读取失败」，看不出真正原因。
        try:
            items=scheduled_comments.preview(session,con,circle,str(body.get('id') or ''),int(time.time()))
            return {'items':items,'limit':scheduled_comments.account_limit(session,con,circle)}
        except ValueError as error:
            return {'items':[],'limit':scheduled_comments.account_limit(session,con,circle),'note':str(error)}
    if action in ('schedule_list','schedule_check','schedule_add','schedule_cancel','schedule_move','schedule_swap','schedule_cancel_job','schedule_remove','schedule_remove_job'):
        import manual_schedule,post_schedule,material_store
        manual_schedule.schema(con)
        if action in ('schedule_remove_job','schedule_cancel_job'):
            uid=str(body.get('id') or '')
            now=int(time.time())
            with con:
                if not con.in_transaction:con.execute('BEGIN IMMEDIATE')
                row=con.execute("SELECT value,state,day,kind FROM posting_queue WHERE circle=? AND id=?",
                                (circle,uid)).fetchone()
                if not row or row[1]!='scheduled':raise ValueError('这条排期已变化，请刷新排期表')
                data=json.loads(row[0])
                manual=bool(data.get('manual_schedule_id'))
                if action=='schedule_cancel_job' and not manual:
                    raise ValueError('只能撤出手动排期')
                source=str(data.get('material_source') or '')
                if manual:
                    manual_schedule.cancel_scheduled(con,circle,uid,now)
                    con.execute("UPDATE posting_queue SET value=json_set(value,'$.cancel_reason',?,'$.cancelled_at',?,"
                                "'$.removed_by_user',1) WHERE circle=? AND id=?",
                                ('管理员移除手动排期，素材已永久移出自动排期',now,circle,uid))
                    con.execute("UPDATE posting_queue SET value=json_remove(value,'$.hide_vacancy') "
                                "WHERE circle=? AND day=? AND kind=? AND state='cancelled' "
                                "AND json_extract(value,'$.hide_vacancy')=1 AND json_extract(value,'$.planned_slot')=?",
                                (circle,row[2],row[3],data.get('planned_slot') or data.get('scheduled_at')))
                    outcome='已退回素材库'
                else:
                    con.execute("UPDATE posting_queue SET state='cancelled',value=json_set(value,"
                                "'$.displaced',1,'$.refill',0,'$.hide_vacancy',1,'$.removed_by_user',1,"
                                "'$.cancel_reason',?,'$.cancelled_at',?,'$.planned_slot',"
                                "COALESCE(json_extract(value,'$.planned_slot'),json_extract(value,'$.scheduled_at'))) "
                                "WHERE circle=? AND id=? AND state='scheduled'",
                                ('管理员移除自动排期',now,circle,uid))
                    outcome='已移除'
                if source:
                    con.execute("UPDATE material_catalog SET state='removed',job=NULL,scheduled=NULL,reason=? "
                                "WHERE circle=? AND source=? AND state NOT IN ('published','deleted')",
                                ('圈主手动移出排期，永久不再自动选用',circle,source))
                material_store.drop_fingerprint(con,uid)
                con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?, 'posting', ?, ?)",
                            (circle,now,json.dumps({'action':'移除排期','job':uid,'material':source,
                                                   'kind':'manual' if manual else 'auto','result':outcome,
                                                   'removed_by_user':True},
                                                  ensure_ascii=False)))
            import content_usage
            try:content_usage.release(uid)
            except Exception:pass
            return {'state':'removed','restored':manual}
        if action in ('schedule_remove','schedule_cancel'):
            rowid=str(body.get('id') or '')
            now=int(time.time())
            with con:
                if not con.in_transaction:con.execute('BEGIN IMMEDIATE')
                removed=con.execute("DELETE FROM manual_material_schedule WHERE circle=? AND id=? "
                                    "AND state='waiting' RETURNING material",(circle,rowid)).fetchone()
                if not removed:raise ValueError('这条候补排期已变化，请刷新排期表')
                material_id=str(removed[0])
                source_row=con.execute('SELECT source FROM material_catalog WHERE circle=? AND id=?',
                                       (circle,material_id)).fetchone()
                source=str(source_row[0] if source_row else '')
                con.execute("UPDATE material_catalog SET state='removed',job=NULL,scheduled=NULL,reason=? "
                            "WHERE circle=? AND id=? AND state NOT IN ('published','deleted')",
                            ('圈主手动移出排期，永久不再自动选用',circle,material_id))
                con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,'posting',?,?)",
                            (circle,now,json.dumps({'action':'移除手动候补','material':removed[0],
                                                   'source':source,'removed_by_user':True,
                                                   'result':'已移除并永久屏蔽'},ensure_ascii=False)))
            return {'state':'removed','restored':True}
        if action=='schedule_swap':
            with con:
                manual_schedule.swap_scheduled(con,circle,str(body.get('id') or ''),str(body.get('with') or ''),int(time.time()))
            return {'state':'moved'}
        if action=='schedule_list':
            rows=con.execute("""
                SELECT r.id,r.material,r.kind,r.state,r.earliest_cycle,r.attempts,r.queue_id,
                       json_extract(h.value,'$.content')
                FROM manual_material_schedule r
                LEFT JOIN material_catalog m ON m.circle=r.circle AND m.id=r.material
                LEFT JOIN hot_sources h ON h.circle=m.circle AND h.id=m.source
                WHERE r.circle=?
                ORDER BY r.attempts DESC,COALESCE(r.position,r.id),r.id
            """,(circle,))
            fields=('id','material','kind','state','earliest_cycle','attempts','queue_id','content')
            items=[dict(zip(fields,row)) for row in rows]
            import queue_snapshot
            return {'items':items,'queues':queue_snapshot.snapshot(con,circle)}
        with con:
            if action=='schedule_move':
                manual_schedule.move_before(con,circle,int(body.get('id') or 0),int(body.get('before') or 0))
                return {'state':'moved'}
            if action=='schedule_check':
                # 人工排期前的「合不合适」判断：不调模型，全用已有标签和规则。
                # 真正违法违规的采集时已剔除，这里只判三类：不合时宜、不符本圈、质量太低。
                ident=str(body.get('id') or '')
                row=con.execute(
                    "SELECT c.kind,c.state,c.reason,s.value FROM material_catalog c "
                    "LEFT JOIN hot_sources s ON s.circle=c.circle AND s.id=c.source "
                    "WHERE c.circle=? AND c.id=?",(circle,ident)).fetchone()
                if not row:raise ValueError('素材不存在')
                _kind,_state,_reason,_raw=row
                try:
                    _value=json.loads(_raw) if _raw else {}
                except Exception:
                    _value={}
                _warn=[]
                _labels={'morning':'早上','forenoon':'上午','noon':'中午','afternoon':'下午',
                         'evening':'傍晚','late':'深夜','any':'通用'}
                _slot=_next_manual_slot(con,circle,_kind,int(time.time()))
                if _slot.get('message'):
                    return {'error':_slot['message'],'blocked':True,'full':_slot['full'],
                            'warnings':[{'code':'full' if _slot['full'] else 'no_slot','text':_slot['message']}]}
                try:
                    import publisher
                    _target_at=_slot.get('slot_at') or int(time.time())
                    _cur=publisher.time_bucket(int(_target_at))
                    _bt=str(_value.get('best_time') or 'any')
                    if _bt!='any' and _bt!=_cur:
                        _warn.append({'code':'time','text':'这条是「%s」的内容，现在排会落在「%s」发出去，可能不合时宜'
                                      %(_labels.get(_bt,_bt),_labels.get(_cur,_cur))})
                except Exception:
                    pass
                try:
                    import subject_policy
                    _d=subject_policy.assess(con,circle,_value)
                    if _d.get('blocked'):
                        _warn.append({'code':'circle','text':str(_d.get('reason') or '素材不符合本圈内容规则')[:240]})
                except Exception:
                    pass
                if _value.get('usable') is False:
                    _warn.append({'code':'quality','text':'这条采集时被判为不可用：'+str(_value.get('why') or '')[:60]})
                return {'warnings':_warn}
            if action=='schedule_add':
                ident=str(body.get('id') or '')
                row=con.execute("SELECT m.kind,m.digest,s.value,m.source FROM material_catalog m JOIN hot_sources s ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.id=?",(circle,ident)).fetchone()
                if not row:raise ValueError('素材不存在')
                kind=row[0]
                import scheduled_comments,content_usage
                now=int(time.time())
                # 手动加入前先补齐 current+next，否则 _next_manual_slot 看不到下一期时间线。
                import activity,publication_queue
                try:
                    setting=activity.cfg(con,circle,'posting')
                    publication_queue.ensure_dual_cycle_timeline(session,con,circle,setting,now)
                    con.commit()
                except Exception:
                    pass
                _slot=_next_manual_slot(con,circle,kind,now)
                if _slot.get('message'):
                    return {'error':_slot['message']}
                target_cycle=_slot.get('cycle') or 'current'
                target_day=_slot.get('day')
                if not target_day:
                    target_day=(post_schedule.next_window(kind,now)[2]
                                if target_cycle=='next' else post_schedule.window(kind,now)[2])
                force=body.get('force') is True
                blocked=material_store.schedule_source_reason(con,circle,row[3],kind,now,force=force)
                if blocked:
                    hard=material_store.schedule_source_reason(con,circle,row[3],kind,now,force=True)
                    return {'error':blocked if force or hard else 'FORCE_CONFIRM:'+blocked}
                con.commit()
                try:
                    recent=content_usage.unavailable([row[1]],circle,now,history_only=True)
                    unavailable=set() if force else content_usage.unavailable([row[1]],circle,now,allow_history=True)
                except Exception:
                    unavailable=set()
                    recent=set()
                if row[1] in unavailable:
                    return {'error':'FORCE_CONFIRM:这条素材已被其他排期占用，请换一条'}
                selected=scheduled_comments.selection(session,con,circle,ident,body.get('comments',[]),now)
                scope=[str(circle),str(session.uid),ident,kind,hashlib.sha256(row[2].encode()).hexdigest(),
                       json.dumps(selected,ensure_ascii=False,sort_keys=True)]
                token=body.get('confirmation')
                confirmation=read_schedule_confirmation(token,scope,now) if token else None
                if not manual_schedule.enqueue(con,circle,ident,kind,target_day,selected,requested_at=now,force=force):
                    raise ValueError(material_store.schedule_source_reason(con,circle,row[3],kind,now,force=True)
                                     or '已有这条素材的排期请求，请在排期表查看')
                request_id=con.execute(
                    'SELECT id FROM manual_material_schedule WHERE circle=? AND material=?',(circle,ident)
                ).fetchone()[0]
                con.commit()
                import publication_queue
                try:
                    result=publication_queue.prepare_slots(session,con,circle,key_path,int(time.time()),kind,request_id,
                        manual_confirmation=confirmation,manual_cycle=target_cycle,manual_slot=_slot.get('slot_at'))
                except Exception as exc:
                    con.rollback()
                    result={'state':'waiting','reason':str(exc) if isinstance(exc,ValueError) else '排期准备暂未完成，请稍后再试'}
                if result.get('state')!='scheduled':
                    removed=con.execute("DELETE FROM manual_material_schedule WHERE circle=? AND id=? AND state='waiting'",(circle,request_id))
                    if removed.rowcount:
                        if result.get('state')=='confirmation_required':
                            return {**result,'confirmation':schedule_confirmation(scope,result['slot'],result['reason'],now)}
                        return {'error':result.get('reason') or '当前没有符合发布窗口、提前量和额度的发帖时点'}
                if result.get('state')=='scheduled':
                    detail={'action':'素材加入排期','material':int(ident),'request':request_id,'force_confirmed':force,'result':'已排期'}
                    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                                (circle,'posting',now,json.dumps(detail,ensure_ascii=False)))
                if row[1] in recent:result['warning']='这条素材近三天已被其他圈子用过'
                return result
            removed=con.execute("""
                DELETE FROM manual_material_schedule
                WHERE circle=? AND id=? AND state='waiting'
            """,(circle,str(body.get('id') or '')))
            if removed.rowcount!=1:raise ValueError('这条排期已进入发布流程，请刷新')
            return {'state':'cancelled'}
    if action=='draft':
        import material_store,publisher,activity
        ident=str(body.get('id') or '')
        row=con.execute("SELECT source,kind,state,job FROM material_catalog WHERE circle=? AND id=?",(circle,ident)).fetchone()
        if not row:raise ValueError('素材不存在')
        source_id,kind,state,job=row
        if state!='pending' or job:raise ValueError('这条素材已经用过了')
        # 建表/整理可能在连接上留下写事务，先提交再调平台。
        con.commit()
        users=session.core('/circle/bump/user/list/v20',{'circle_id':circle,'query_type':2})
        if users.get('status')!=100000:raise ValueError('账号授权失效')
        listing=users['data']['list']
        plan=activity.plan(con,circle,listing)
        slots=plan.get('anonymous_slots' if kind=='anonymous' else 'slots') or []
        actors=list(dict.fromkeys(str(s['actor']) for s in slots)) or [str(x['userId']) for x in listing]
        if not actors:raise ValueError('没有可用的发帖账号')
        actor=secrets.choice(actors)
        result=publisher.generate(session,con,circle,'default:%s:%s'%(kind,actor),key_path,source_id=str(source_id),hold=True)
        return {'state':'drafted','id':result.get('id')}
    if action=='save_material_percentages':
        import material_priority
        return {'percentages':material_priority.save_percentages(con,circle,body.get('percentages'))}
    if action=='save_material_priority':
        import material_priority
        return {'priority':material_priority.save_order(con,circle,body.get('priority'))}
    if action=='list':
        import material_store,material_priority
        day=body.get('day') or None
        category=body.get('category')
        if category in ('normal','anonymous'):
            body=dict(body);body['kind']=category;category=None
        if category is not None and category not in (*material_priority.DEFAULT_ORDER, 'channel'):
            raise ValueError('素材来源无效')
        offset=body.get('offset')
        if 'offset' in body and (type(offset) is not int or offset<0 or offset>1000000):
            raise ValueError('分页位置无效')
        paged=offset is not None
        rows=material_store.items(con,circle,day,category,topic=body.get('topic') or None,
                                  limit=101 if paged else 500,offset=offset or 0,
                                  kind=body.get('kind') or None,maintain=not library_read_only)
        count=con.execute("SELECT count(*) FROM material_catalog m JOIN hot_sources s "
                          "ON s.circle=m.circle AND s.id=m.source WHERE m.circle=? AND m.state='disputed'",
                          (circle,)).fetchone()[0]
        return {'items':rows[:100] if paged else rows,'priority':material_priority.get_order(con,circle),'percentages':material_priority.get_percentages(con,circle),'totals':material_store.counts_today(con,circle),'pending':material_store.pending_counts(con,circle,maintain=not library_read_only),'reviews':{},'drafts':[],'review_count':count,'hasMore':paged and len(rows)>100}
    if action=='manual':
        import material_store,material_importer
        from urllib.parse import urlsplit
        content=str(body.get('content') or '').strip();url=pick_url(body.get('url') or '')
        if not content or len(content)>6000:raise ValueError('请输入1至6000字素材')
        if url and (urlsplit(url).scheme not in {'http','https'} or not urlsplit(url).hostname):raise ValueError('来源链接无效')
        import subject_policy
        for _reason in (subject_policy.calendar_reason(content),subject_policy.ritual_reason(content),subject_policy.solicit_reason(content),subject_policy.freshman_reason(content),subject_policy.program_reason(content),subject_policy.referral_reason(content),subject_policy.public_opinion_reason(content)):
            if _reason:raise ValueError(_reason)
        material_store.schema(con,circle)
        # 建表是写语句，先提交再调分类模型。
        con.commit()
        ident='manual-'+secrets.token_hex(12)
        picked=[]
        for pic in (body.get('images') or [])[:9]:
            if not isinstance(pic,dict):continue
            link=image_url(pic.get('url'))
            thumb=image_url(pic.get('thumbnail')) or link
            try:w=int(pic.get('width'));h=int(pic.get('height'))
            except Exception:continue
            # 宽高是上传图片必须的，拿不到就不收，免得发帖时才失败
            if not link or w<=0 or h<=0:continue
            picked.append({'url':link,'thumbnail':thumb,'width':w,'height':h})
        value={'id':ident,'content':content,'url':url,'source_type':'manual','images':picked,'source_anonymous':None,'collected':int(time.time())}
        value=material_importer.classify(con,circle,key_path,[value])[0]
        # 手动添加是管理员自己的决定，不因为自动筛查判了不可用就丢掉
        value['usable']=True
        # 层次不符是自动筛查的结论，人既然手动加了，理由就别再挂着了
        if value.get('why')=='level':value['why']='ok';value['classification_reason']='管理员手动添加'
        # 保存到哪一列由人定，不让模型改
        pick=str(body.get('kind') or '')
        if pick in ('normal','anonymous'):
            value['suggested_kind']=pick;value['preferred_kind']=pick
        result=material_store.add(con,circle,ident,value)
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',int(time.time()),json.dumps({'action':'手动添加素材','source':ident,'result':result},ensure_ascii=False)))
        return {'result':result}
    if action=='skip':
        import material_store
        return material_store.skip(con,circle,int(body.get('id',0)))
    if action=='history':
        import material_store
        if 'offset' not in body:
            return {'items':material_store.history(con,circle,day=body.get('day') or None)}
        offset=body['offset']
        if type(offset) is not int or offset<0 or offset>1000000:
            raise ValueError('分页位置无效')
        rows=material_store.history(con,circle,limit=101,day=body.get('day') or None,offset=offset)
        return {'items':rows[:100],'hasMore':len(rows)>100}
    if action=='edit':
        import material_store
        return material_store.edit(con,circle,int(body.get('id',0)),str(body.get('content') or ''))
    if action=='restore':
        import material_store
        return material_store.restore(con,circle,int(body.get('id',0)))
    if action=='review_list':
        import material_store
        if 'offset' not in body:
            return {'items':material_store.pending_review(con,circle)}
        offset=body['offset']
        category=body.get('category')
        if type(offset) is not int or offset<0 or offset>1000000 or category not in (None,'regular','history','original','channel'):
            raise ValueError('审核分页或来源无效')
        rows=material_store.pending_review(con,circle,category=category,limit=101,offset=offset)
        return {'items':rows[:100],'hasMore':len(rows)>100}
    if action=='review_pass':
        import material_store
        return material_store.approve(con,circle,int(body.get('id',0)),str(body.get('kind') or ''),human=True)
    if action=='review_drop':
        import material_store
        return material_store.discard(con,circle,int(body.get('id',0)))
    if action=='resolve':
        return link_content(body.get('url') or '',session)
    if action=='move':
        import material_store
        return material_store.move(con,circle,int(body.get('id',0)),str(body.get('kind') or ''))
    if action=='unskip':
        import material_store
        return material_store.unskip(con,circle,int(body.get('id',0)))
    if action=='send':
        # 素材库里直接发：生成帖子后立即投出去，不过草稿。
        # 占一个任务名额，和自动排期用同一套上限。
        import material_store,publisher,publication_queue,post_schedule
        ident=str(body.get('id') or '');actor=str(body.get('actor') or '')
        row=con.execute("SELECT source,kind,state,job FROM material_catalog WHERE circle=? AND id=?",(circle,ident)).fetchone()
        if not row:raise ValueError('素材不存在')
        source_id,kind,state,job=row
        if state!='pending' or job:raise ValueError('这条素材已经用过了')
        if not actor:raise ValueError('请先选择发帖账号')
        _gap=post_schedule.ANONYMOUS_MIN_GAP if kind=='anonymous' else post_schedule.MIN_GAP
        if post_schedule.last_submission(con,circle,kind)+_gap>int(time.time()):
            raise ValueError('同类帖子至少间隔 %d 分钟，请稍后再发'%(_gap//60))
        import actor_preferences
        actor_preferences.require_fixed_publisher(con,circle,session.uid,actor,kind)
        force=body.get('force') is True
        blocked=material_store.schedule_source_reason(con,circle,source_id,kind,int(time.time()),force=force)
        if blocked:
            hard=material_store.schedule_source_reason(con,circle,source_id,kind,int(time.time()),force=True)
            raise ValueError(blocked if hard or force else 'FORCE_CONFIRM:'+blocked)
        if not force:
            warnings=handle(session,con,circle,{'action':'schedule_check','id':ident},key_path)['warnings']
            if warnings:
                raise ValueError('FORCE_CONFIRM:'+'；'.join(item['text'] for item in warnings))
            _digest=con.execute('SELECT digest FROM material_catalog WHERE circle=? AND id=?',(circle,ident)).fetchone()
            _digest=str((_digest[0] if _digest else '') or '')
            if _digest:
                import content_usage
                try:_blocked=_digest in content_usage.unavailable([_digest],circle)
                except Exception:_blocked=False
                if _blocked:
                    _when=0
                    try:_when=int(content_usage.others_used([_digest],circle).get(_digest) or 0)
                    except Exception:_when=0
                    _tip=('这条素材今天已被其他学校占用' if not _when
                          else '这条素材其他学校近 3 天已经发过（最近一次 %s）'%datetime.datetime.fromtimestamp(_when).strftime('%m-%d %H:%M'))
                    raise ValueError('FORCE_CONFIRM:'+_tip+'。仍要发送会和别校内容重复。')
        if kind=='anonymous' and not anon_send_open():
            raise ValueError('匿名素材只在 19:00 到次日 07:00 之间发送')
        result=publisher.generate(session,con,circle,'default:%s:%s'%(kind,actor),key_path,source_id=str(source_id),hold=True,force=force,explicit_actor=actor,explicit_kind=kind)
        if result.get('skipped'):raise ValueError(result.get('reason') or '这条素材未能生成帖子')
        uid=result.get('id')
        if not uid:raise ValueError('这条素材未能生成帖子')
        now=int(time.time())
        publication_queue.schedule(con,circle,uid,now=now,planned_at=now)
        queue=con.execute('SELECT value FROM posting_queue WHERE circle=? AND id=?',(circle,uid)).fetchone()
        if queue:
            data=json.loads(queue[0]);data['scheduled_at']=now
            con.execute('UPDATE posting_queue SET value=? WHERE circle=? AND id=?',(json.dumps(data,ensure_ascii=False),circle,uid));con.commit()
        outcome=publication_queue._publish(session,con,circle,uid,now,manual=True)
        if outcome.get('state') in ('spacing','persona_conflict'):
            con.execute("UPDATE posting_queue SET state='pending_review' WHERE circle=? AND id=? AND state='scheduled'",(circle,uid))
            con.commit()
            raise ValueError(outcome['send_detail'])
        return {**outcome,'id':uid,'kind':kind,'actor':actor}
    if action=='classify':
        import material_store,material_importer
        material_store.schema(con,circle)
        # 建表是写语句，先提交再调分类模型。
        con.commit()
        row=con.execute('SELECT s.id,s.value FROM hot_sources s JOIN material_catalog m ON m.circle=s.circle AND m.source=s.id WHERE s.circle=? AND m.id=?',(circle,int(body.get('id',0)))).fetchone()
        if not row:raise ValueError('素材不存在')
        value=material_importer.classify(con,circle,key_path,[dict(id=row[0],**json.loads(row[1]))])[0]
        con.execute('UPDATE hot_sources SET value=? WHERE circle=? AND id=?',(json.dumps(value,ensure_ascii=False),circle,row[0]))
        con.execute('UPDATE material_catalog SET kind=?,reason=? WHERE circle=? AND id=? AND job IS NULL',(value['suggested_kind'],value['classification_reason'],circle,int(body['id'])))
        return {'saved':True}
    if action!='inspect':raise ValueError('素材由发帖任务自动采用，无需逐条改编')
    row=con.execute('SELECT value FROM hot_sources WHERE circle=? AND id=?',(circle,str(body.get('source','')))).fetchone()
    if not row:raise ValueError('请先选择当前社区选题库中的原帖')
    source=json.loads(row[0])
    # 前面的建表/清理先落库，再去看图（模型请求要 90 秒）。
    con.commit()
    if action=='inspect':return vision.inspect(con,circle,str(body['source']),source,Path(key_path).with_name('vision-key.dpapi'))
