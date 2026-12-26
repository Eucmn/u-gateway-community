"""Per-school content patrol notifications, public-opinion alerts and reports."""
import ipaddress,json,re,time,urllib.error,urllib.parse,urllib.request
from urllib.parse import urlsplit

SCOPE='notify'
PANEL=__import__('os').environ.get('HUYOU_PUBLIC_ORIGIN','http://127.0.0.1:8765')
PERIODS={'daily':86400,'weekly':7*86400,'monthly':28*86400}
DEFAULT_OPINION_CATEGORIES=['campus','escalate','group','politics','epidemic','conflict','illegal']
QQ_BASE='https://api.bot.qq.com'
_QQ_CACHE={}

DEFAULTS={
 'enabled':False,
 'channels':[],
 'delete_success':False,'delete_fail':False,'review':False,
 'opinion_enabled':False,
 'report_period':'off','report_time':'09:00','report_include_delete':False,
 'last_finding_update':0,'last_report':0,'last_opinion':0,
 'last_test':0,'last_test_ok':False,'last_test_results':[],
}

def _now(now=None):return int(time.time() if now is None else now)

def _bool(value,default=False):
    if isinstance(value,bool):return value
    if value is None:return default
    return str(value).strip().lower() in {'1','true','on','yes','是'}

def _time_text(value):
    value=str(value or '09:00').strip()
    m=re.fullmatch(r'(\d{1,2}):(\d{2})',value)
    if not m or int(m.group(1))>23 or int(m.group(2))>59:raise ValueError('报表时间应为 HH:MM')
    return '%02d:%02d'%(int(m.group(1)),int(m.group(2)))

def _public_url(value,label,http_ok=False):
    value=str(value or '').strip()
    if not value:raise ValueError('%s 地址不能为空'%label)
    u=urlsplit(value)
    if u.scheme not in ({'http','https'} if http_ok else {'https'}) or not u.hostname:
        raise ValueError('%s 必须是%s地址'%(label,'http/https ' if http_ok else 'https '))
    if u.username or u.password:raise ValueError('%s 不能带账号密码'%label)
    host=u.hostname
    try:
        ip=ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError('%s 不能指向内网地址'%label)
    except ValueError as e:
        if '内网' in str(e):raise
    if host in {'localhost'}:raise ValueError('%s 不能指向本机'%label)
    return value

def _channel(value,old=None):
    ch=value if isinstance(value,dict) else {}
    old=old if isinstance(old,dict) else {}
    typ=str(ch.get('type') or '').strip()
    if typ not in {'wecom','dingtalk','qq'}:raise ValueError('通知渠道类型无效')
    out={'type':typ}
    if typ=='wecom':
        url=_public_url(ch.get('url'),'企业微信 Webhook')
        u=urlsplit(url)
        if u.hostname!='qyapi.weixin.qq.com' or '/cgi-bin/webhook/send' not in u.path:
            raise ValueError('企业微信 Webhook 地址不正确')
        out['url']=url
    elif typ=='dingtalk':
        url=_public_url(ch.get('url'),'钉钉 Webhook')
        u=urlsplit(url)
        if u.hostname!='oapi.dingtalk.com' or '/robot/send' not in u.path:
            raise ValueError('钉钉 Webhook 地址不正确')
        out['url']=url
    else:
        appid=str(ch.get('appid') or '').strip()
        secret=str(ch.get('secret') or '').strip()
        if not secret and old.get('type')=='qq' and str(old.get('appid') or '')==appid:
            secret=str(old.get('secret') or '')
        if not appid or not re.fullmatch(r'[A-Za-z0-9_\-]{4,64}',appid):
            raise ValueError('QQ 机器人 AppID 不正确')
        if not secret or len(secret)>200:
            raise ValueError('QQ 机器人 AppSecret 不能为空')
        group=str(ch.get('group') or '').strip()
        if not group or len(group)>64:raise ValueError('QQ 群 OpenID 不能为空')
        out.update(appid=appid,secret=secret,group=group)
    return out

def _channels(value,old):
    raw=value.get('channels')
    if not isinstance(raw,list):
        raw=old.get('channels') if isinstance(old.get('channels'),list) else []
        if not raw:
            # migrate the first version's flat fields
            if old.get('wecom_webhook'):raw.append({'type':'wecom','url':old['wecom_webhook']})
            if old.get('dingtalk_webhook'):raw.append({'type':'dingtalk','url':old['dingtalk_webhook']})
    out=[];seen=set()
    old_by_type={str(x.get('type') or ''):x for x in (old.get('channels') or []) if isinstance(x,dict)}
    for item in raw[:3]:
        ch=_channel(item,old_by_type.get(str(item.get('type') or '')))
        if ch['type'] in seen:raise ValueError('同一种通知渠道只能配置一个')
        seen.add(ch['type']);out.append(ch)
    return out

def load(con,circle):
    row=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(circle,SCOPE)).fetchone()
    value=json.loads(row[0]) if row else {}
    out=dict(DEFAULTS)
    if isinstance(value,dict):
        out.update({k:v for k,v in value.items() if k in DEFAULTS})
    if not isinstance(out.get('channels'),list):out['channels']=[]
    if not isinstance(out.get('last_test_results'),list):out['last_test_results']=[]
    return out

def clean(value,old=None):
    value=value if isinstance(value,dict) else {}
    old=old if isinstance(old,dict) else {}
    out=dict(DEFAULTS)
    out.update({k:v for k,v in old.items() if k in DEFAULTS})
    out.update({
      'enabled':_bool(value.get('enabled'),out['enabled']),
      'channels':_channels(value,old),
      'delete_success':_bool(value.get('delete_success'),False),
      'delete_fail':_bool(value.get('delete_fail'),False),
      'review':_bool(value.get('review'),False),
      'opinion_enabled':_bool(value.get('opinion_enabled'),False),
      'report_period':str(value.get('report_period') or 'off').strip(),
      'report_time':_time_text(value.get('report_time')),
      'report_include_delete':_bool(value.get('report_include_delete'),False),
    })
    if out['report_period'] not in {'off','daily','weekly','monthly'}:raise ValueError('报表周期无效')
    if out['enabled'] and not out['channels']:
        raise ValueError('请先配置至少一个通知渠道，再启用通知')
    now=_now()
    if not out['enabled']:
        out['last_finding_update']=int(old.get('last_finding_update') or now)
        out['last_report']=int(old.get('last_report') or now)
    else:
        out['last_finding_update']=int(old.get('last_finding_update') or now) if old.get('enabled') else now
        out['last_report']=int(old.get('last_report') or now) if old.get('report_period') not in (None,'','off') else now
    if out['opinion_enabled'] and not old.get('opinion_enabled'):
        out['last_opinion']=now
    else:
        out['last_opinion']=int(old.get('last_opinion') or now)
    return out

def save(con,circle,value):
    old=load(con,circle)
    value=clean(value,old)
    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,SCOPE,json.dumps(value,ensure_ascii=False)))
    con.commit()
    return value

def public(value):
    out=dict(value or {})
    channels=[]
    for ch in out.get('channels') or []:
        c=dict(ch)
        if c.get('type')=='qq':
            c['secret_saved']=bool(c.get('secret'))
            c['secret']=''
        channels.append(c)
    out['channels']=channels
    return out

def save_credentials(con,circle,appid,secret):
    appid=str(appid or '').strip()
    secret=str(secret or '').strip()
    if not appid or not re.fullmatch(r'[A-Za-z0-9_\-]{4,64}',appid):
        raise ValueError('QQ 机器人 AppID 不正确')
    cfg=load(con,circle)
    old=next((x for x in cfg.get('channels') or [] if x.get('type')=='qq'),{})
    if not secret and str(old.get('appid') or '')==appid:
        secret=str(old.get('secret') or '')
    if not secret or len(secret)>200:
        raise ValueError('QQ 机器人 AppSecret 不能为空')
    tok,err=_qq_token(appid,secret)
    if not tok:
        raise ValueError('机器人连接失败：%s'%err)
    channels=[dict(x) for x in cfg.get('channels') or [] if x.get('type')!='qq']
    channels.append({'type':'qq','appid':appid,'secret':secret,'group':''})
    cfg['channels']=channels
    cfg['enabled']=False
    _save_raw(con,circle,cfg)
    _log(con,circle,'保存 QQ 机器人凭据','成功','')
    return cfg

def bind_group(con,circle,group,enabled=True):
    group=str(group or '').strip()
    if not group or len(group)>128:
        raise ValueError('QQ 群 OpenID 不正确')
    cfg=load(con,circle)
    old=next((x for x in cfg.get('channels') or [] if x.get('type')=='qq'),{})
    appid=str(old.get('appid') or '').strip()
    secret=str(old.get('secret') or '').strip()
    if not appid or not secret:
        raise ValueError('请先保存机器人 AppID 和 AppSecret')
    ch={'type':'qq','appid':appid,'secret':secret,'group':group}
    name=_school(con,circle)
    text='【狐友通知】%s 已绑定成功，通知通道已联通。'%name
    ok,info=_qq(ch,text)
    if not ok:
        raise ValueError('群绑定失败：%s'%info)
    cfg['channels']=[ch]
    cfg['enabled']=bool(enabled)
    cfg['last_test']=_now()
    cfg['last_test_ok']=True
    cfg['last_test_results']=[{'channel':'qq','ok':True,'info':''}]
    _save_raw(con,circle,cfg)
    _log(con,circle,'绑定 QQ 群','成功','')
    return cfg

def _save_raw(con,circle,value):
    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,SCOPE,json.dumps(value,ensure_ascii=False)))
    con.commit()

def _school(con,circle):
    try:
        import material_store
        name=material_store.school_name(con,circle)
    except Exception:
        name=''
    return name or ('学校 %s'%circle)

def _post_json(url,payload,headers=None,timeout=8):
    body=json.dumps(payload,ensure_ascii=False).encode('utf-8')
    h={'Content-Type':'application/json'};h.update(headers or {})
    req=urllib.request.Request(url,data=body,headers=h,method='POST')
    try:
        with urllib.request.urlopen(req,timeout=timeout) as r:
            return True,r.read().decode('utf-8','replace')[:300]
    except urllib.error.HTTPError as e:
        return False,'HTTP %s %s'%(e.code,e.read().decode('utf-8','replace')[:120])
    except Exception as e:
        return False,'%s: %s'%(type(e).__name__,str(e)[:120])

def _wecom(url,text):
    ok,info=_post_json(url,{'msgtype':'text','text':{'content':text[:4000]}})
    if not ok:return False,info
    try:
        d=json.loads(info)
        if d.get('errcode') not in (0,None):return False,'企业微信返回 %s'%d.get('errcode')
    except Exception:pass
    return True,''

def _dingtalk(url,text):
    ok,info=_post_json(url,{'msgtype':'text','text':{'content':text[:4000]}})
    if not ok:return False,info
    try:
        d=json.loads(info)
        if d.get('errcode') not in (0,None):return False,'钉钉返回 %s'%d.get('errcode')
    except Exception:pass
    return True,''

def _qq_token(appid,secret):
    appid=str(appid or '').strip();secret=str(secret or '').strip()
    if not appid or not secret:return '', 'QQ 机器人 AppID/Secret 没填'
    hit=_QQ_CACHE.get(appid)
    if hit and hit[1]-120>time.time():return hit[0],''
    ok,info=_post_json(QQ_BASE+'/app/getAppAccessToken',{'appId':appid,'clientSecret':secret})
    if not ok:return '',info
    try:d=json.loads(info)
    except Exception:return '','QQ 返回格式异常'
    tok=str(d.get('access_token') or '')
    if not tok:return '',('QQ 取 token 失败：%s'%str(d)[:160])
    _QQ_CACHE[appid]=(tok,time.time()+float(d.get('expires_in') or 7200))
    return tok,''

def qq_bot_name(appid, secret):
    """用机器人令牌读自己的用户名，失败返回空串。"""
    tok, err = _qq_token(appid, secret)
    if not tok:
        return '', err
    try:
        req = urllib.request.Request(QQ_BASE + '/users/@me',
                                     headers={'Authorization': 'QQBot ' + tok}, method='GET')
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        return str(d.get('username') or d.get('nick') or d.get('name') or ''), ''
    except Exception as exc:
        return '', str(exc)[:120]

def _qq_group_post(path,body,token):
    req=urllib.request.Request(QQ_BASE+path,data=json.dumps(body,ensure_ascii=False).encode('utf-8'),
                               headers={'Content-Type':'application/json','Authorization':'QQBot '+token},method='POST')
    try:
        with urllib.request.urlopen(req,timeout=12) as r:
            raw=r.read().decode('utf-8','replace')
            try:d=json.loads(raw)
            except Exception:d={'raw':raw[:200]}
            return r.status,d
    except urllib.error.HTTPError as e:
        raw=e.read().decode('utf-8','replace')
        try:d=json.loads(raw)
        except Exception:d={'raw':raw[:200]}
        return e.code,d
    except Exception as e:
        return 0,{'error':'%s: %s'%(type(e).__name__,str(e)[:120])}

def _qq_delivery(ch,text,*,markdown=False):
    group=str(ch.get('group') or '').strip()
    if not group:return 'failed','QQ 群 OpenID 没填'
    appid=str(ch.get('appid') or '').strip();secret=str(ch.get('secret') or '').strip()
    tok,err=_qq_token(appid,secret)
    if not tok:return 'failed',err
    path='/v2/groups/%s/messages'%urllib.parse.quote(group,safe='')
    body={'content':text[:4000],'msg_type':0,'msg_seq':int(time.time()*1000)%1000000}
    if markdown:
        body.update(msg_type=2, markdown={'content':text})
        del body['content']
    st,d=_qq_group_post(path,body,tok)
    if st==401:
        _QQ_CACHE.pop(appid,None);tok,err=_qq_token(appid,secret)
        if tok:st,d=_qq_group_post(path,body,tok)
    if st in (200,201) and (d.get('id') or d.get('msg_id')):return 'sent',''
    msg='QQ 机器人返回 %s %s'%(st,str(d)[:180])
    if st in (0,408) or st>=500:return 'uncertain',msg
    return 'failed',msg

def _qq(ch,text,*,markdown=False):
    state,info=_qq_delivery(ch,text,markdown=markdown)
    return state=='sent',info

def send(con,circle,text,force=False):
    cfg=load(con,circle)
    if not force and not cfg.get('enabled'):return {'ok':False,'skipped':'通知未启用','results':[]}
    results=[]
    for ch in cfg.get('channels') or []:
        if ch.get('type')=='wecom':ok,info=_wecom(ch.get('url'),text);name='wecom'
        elif ch.get('type')=='dingtalk':ok,info=_dingtalk(ch.get('url'),text);name='dingtalk'
        elif ch.get('type')=='qq':ok,info=_qq(ch,text);name='qq'
        else:continue
        results.append({'channel':name,'ok':ok,'info':info})
    if not results:return {'ok':False,'error':'还没有配置通知渠道','results':[]}
    return {'ok':any(x['ok'] for x in results),'results':results}

def send_opinion(con,circle,text):
    cfg=load(con,circle)
    if not cfg.get('enabled') or not cfg.get('opinion_enabled'):
        return {'ok':False,'skipped':'舆情监测未启用','results':[]}
    return send(con,circle,text)

def test(con,circle):
    name=_school(con,circle)
    text='【通知测试】%s\n如果你看到这条消息，说明狐友通知渠道已接通。\n后台：%s'%(name,PANEL)
    result=send(con,circle,text,force=True)
    cfg=load(con,circle)
    cfg['last_test']=_now()
    cfg['last_test_ok']=bool(result.get('ok'))
    cfg['last_test_results']=[{
        'channel':str(x.get('channel') or ''),
        'ok':bool(x.get('ok')),
        'info':str(x.get('info') or '')[:180],
    } for x in (result.get('results') or [])]
    _save_raw(con,circle,cfg)
    _log(con,circle,'发送通知测试',('成功' if result.get('ok') else '失败'),
         {'error':result.get('error') or '', 'results':cfg['last_test_results']})
    return result

def recent(con,circle,limit=8):
    out=[]
    try:
        rows=con.execute("SELECT at,category,detail FROM events WHERE circle=? AND category IN ('notify','opinion') ORDER BY id DESC LIMIT ?",
                         (circle,max(1,min(int(limit or 8),20)))).fetchall()
    except Exception:
        return out
    for at,category,raw in rows:
        try:
            data=json.loads(raw)
            if not isinstance(data,dict):data={}
        except Exception:
            data={}
        action=str(data.get('action') or ('舆情提醒' if category=='opinion' else '通知'))
        result=str(data.get('result') or '')
        detail=str(data.get('detail') or '')
        out.append({'at':int(at or 0),'category':str(category or ''),'action':action,
                    'result':result,'detail':detail[:180]})
    return out

def _log(con,circle,action,result,detail=''):
    try:
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                    (circle,'notify',_now(),json.dumps({'action':action,'result':result,'detail':str(detail)[:400]},ensure_ascii=False)))
        con.commit()
    except Exception:pass

def _feed(con,circle,scope,ref):
    try:
        if scope=='post':
            row=con.execute('SELECT value FROM posting_queue WHERE circle=? AND id=?',(circle,str(ref))).fetchone()
            if row:
                d=json.loads(row[0]);return str(d.get('feed_id') or ''),str(d.get('url') or '')
        elif scope=='comment':
            row=con.execute('SELECT feed_id FROM comment_sent WHERE circle=? AND comment_id=?',(circle,str(ref))).fetchone()
            if row:return str(row[0] or ''),''
    except Exception:pass
    return '',''

def _kind(row):
    state=str(row.get('state') or '');action=str(row.get('action') or '')
    if state=='deleted' and '删除' in action:return 'delete_success'
    if state=='error' or action in {'未删除'}:return 'delete_fail'
    if state=='review' or action in {'待下次核实'}:return 'review'
    return ''

def scan_findings(con,circle,now=None):
    now=_now(now);cfg=load(con,circle)
    if not cfg.get('enabled'):return {'sent':0}
    last=int(cfg.get('last_finding_update') or 0)
    if not last:
        cfg['last_finding_update']=now;_save_raw(con,circle,cfg);return {'sent':0}
    keys=('scope','ref','content','rule','reason','action','state','updated')
    rows=con.execute("SELECT scope,ref,content,rule,reason,action,state,updated FROM patrol_findings WHERE circle=? AND updated>? AND scope IN ('post','comment') ORDER BY updated LIMIT 40",(circle,last)).fetchall()
    if not rows:return {'sent':0}
    items=[]
    for raw in rows:
        row=dict(zip(keys,raw));kind=_kind(row)
        if kind and cfg.get(kind):items.append((kind,row))
    max_updated=max(int(raw[7] or 0) for raw in rows)
    if not items:
        cfg['last_finding_update']=max_updated;_save_raw(con,circle,cfg);return {'sent':0}
    name=_school(con,circle);groups={}
    for kind,row in items[:12]:
        feed,url=_feed(con,circle,row.get('scope'),row.get('ref'))
        link=url or ('https://hy.sns.sohu.com/?feedDetail='+feed if feed else PANEL)
        body=' '.join(str(row.get('content') or '').split())
        groups.setdefault(kind,[]).append('• %s\n  原因：%s\n  链接：%s'%(body[:160] or '（无正文）',str(row.get('reason') or row.get('rule') or '—')[:160],link))
    labels={'delete_success':'删帖成功','delete_fail':'删帖失败/需处理','review':'需人工复核'}
    sent=0
    for kind,lines in groups.items():
        text='【内容巡查·%s】%s\n%s\n\n请登录后台检查并调整规则：%s'%(labels[kind],name,'\n\n'.join(lines),PANEL)
        result=send(con,circle,text);sent+=1 if result.get('ok') else 0
        _log(con,circle,'发送巡查通知',('成功' if result.get('ok') else '失败'),result)
    cfg['last_finding_update']=max_updated;_save_raw(con,circle,cfg)
    return {'sent':sent}

def _period_start(now,period):
    lt=time.localtime(now)
    if period=='daily':return int(time.mktime((lt.tm_year,lt.tm_mon,lt.tm_mday,0,0,0,0,0,-1)))
    if period=='weekly':
        base=int(time.mktime((lt.tm_year,lt.tm_mon,lt.tm_mday,0,0,0,0,0,-1)))
        return base-(lt.tm_wday%7)*86400
    return int(time.mktime((lt.tm_year,lt.tm_mon,1,0,0,0,0,0,-1)))

def report_tick(con,circle,now=None):
    now=_now(now);cfg=load(con,circle);period=str(cfg.get('report_period') or 'off')
    if not cfg.get('enabled') or period=='off':return {'sent':False}
    hh,mm=[int(x) for x in str(cfg.get('report_time') or '09:00').split(':')]
    lt=time.localtime(now)
    if lt.tm_hour*60+lt.tm_min<hh*60+mm:return {'sent':False}
    last=int(cfg.get('last_report') or 0)
    if now-last<PERIODS[period]:return {'sent':False}
    start=max(last,_period_start(now,period) or last)
    rows=con.execute("SELECT scope,action,state FROM patrol_findings WHERE circle=? AND updated>? AND scope IN ('post','comment')",(circle,start)).fetchall()
    dp=dc=failed=review=0
    for scope,action,state in rows:
        action=str(action or '');state=str(state or '')
        if state=='deleted' and '删除' in action:
            if scope=='post':dp+=1
            else:dc+=1
        elif state=='error' or action=='未删除':failed+=1
        elif state=='review':review+=1
    name=_school(con,circle);label={'daily':'日报','weekly':'周报','monthly':'月报'}[period]
    lines=['【内容巡查%s】%s'%(label,name),'发现条目：%d'%len(rows)]
    if cfg.get('report_include_delete'):
        lines.append('删帖成功：%d（帖子 %d / 评论 %d）'%(dp+dc,dp,dc))
        lines.append('删帖失败/需处理：%d'%failed)
    lines.append('待人工复核：%d'%review)
    lines.append('后台：%s'%PANEL)
    result=send(con,circle,'\n'.join(lines))
    cfg['last_report']=now;_save_raw(con,circle,cfg)
    _log(con,circle,'发送巡查报表',('成功' if result.get('ok') else '失败'),result)
    return {'sent':bool(result.get('ok')),'result':result}
