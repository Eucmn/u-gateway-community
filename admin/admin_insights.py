"""Read-only account-oriented platform summaries. No customer writes."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json,os,sqlite3,time
import billing
import lifecycle
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
TZ=ZoneInfo('Asia/Shanghai')
ROOT=Path((_data_home() + '/school'))
STATS=Path((_data_home() + '/stats'))
MAIN = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')

def _rows(con,sql,args=()):
    return [dict(zip([d[0] for d in cur.description],r)) for cur in [con.execute(sql,args)] for r in cur.fetchall()]

def school_rows(con,now):
    schools=_rows(con,'SELECT id,name,note,suspended,archived,created FROM schools')
    periods={r['circle']:r for r in _rows(con,'SELECT circle,opened,starts,expires FROM service_access')}
    cards={r['school']:r for r in _rows(con,'SELECT school,used FROM school_cards')}
    trials={}
    for r in _rows(con,'SELECT id,school,promoted_at FROM trial_apps ORDER BY id'):trials[r['school']]=r
    bindings={r['school']:r for r in _rows(con,'SELECT school,circle,legacy FROM tenants')}
    _bill=billing.map_schools(con)
    for s in schools:
        p=periods.get(s['id'],{});card=cards.get(s['id'],{});b=bindings.get(s['id'],{})
        starts=int(p.get('opened') or p.get('starts') or 0);end=int(p.get('expires') or 0)
        pending=not card.get('used')
        if pending:
            life={'state':'pending','label':'待开通','auto':False,'login':False,'write':False,'credit':0,'credit_enabled':False,'self_model':False,'trial':False,'stop_days':0}
        else:
            life=lifecycle.state(con,s['id'],now,persist=True)
        if life.get('state')=='pending':
            state='pending'
        elif life.get('state')=='suspended':
            state='suspended'
        elif life.get('state') in ('trial','paid','expired_credit'):
            state='active'
        elif life.get('state') in ('stopped','locked'):
            state='expired'
        else:
            state='unconfigured' if not end else 'expired'
        s['state']=state
        _b=_bill.get(s['id'],{})
        paid=bool(_b.get('paid'))
        if (not pending) and (paid or life.get('state') == 'expired_credit'):
            _detail=lifecycle.details(con,s['id'])
            life.update(credit=_detail['credit'],credit_enabled=_detail['credit_enabled'],self_model=_detail['self_model'])
        s.update(expires=end,starts=starts,circle=str(b.get('circle') or ''),legacy=bool(b.get('legacy')),
                 trial=bool(s['id'] in trials and not trials[s['id']]['promoted_at']) or bool(life.get('trial')),
                 billing_paid=paid,paid=paid and state=='active',plan=_b.get('plan',''),
                 experience=bool(s['id'] in trials and not trials[s['id']]['promoted_at'] and not paid),
                 lifecycle=life,lifecycle_state=life.get('state') or '',lifecycle_label=life.get('label') or '',
                 credit_balance=int(life.get('credit') or 0),credit_enabled=bool(life.get('credit_enabled')),
                 self_model=bool(life.get('self_model')),stop_days=int(life.get('stop_days') or 0))
    return schools

def users(con,now=None):
    now=int(now or time.time());schools=school_rows(con,now);by_id={s['id']:s for s in schools}
    links=dict(con.execute('SELECT school,owner_school FROM school_memberships'))
    accounts=_rows(con,'SELECT school,username,last_login FROM school_accounts ORDER BY created DESC, username ASC, school ASC')
    account_names={a['school']:a['username'] for a in accounts}
    trial_contacts=dict(con.execute('SELECT school,wechat FROM trial_apps ORDER BY id'))
    items=[]
    for a in accounts:
        sid=a['school'];owned=[s for s in schools if s['id']==sid or links.get(s['id'])==sid]
        live=[s for s in owned if not s['archived']]
        active=sum(s['state']=='active' for s in live)
        state='archived' if not live else 'active' if active==len(live) else 'mixed' if active else 'suspended' if all(s['state']=='suspended' for s in live) else 'expired' if all(s['state']=='expired' for s in live) else 'pending' if all(s['state']=='pending' for s in live) else 'mixed'
        contacts=sorted({contact for s in owned
                         if (contact := ((trial_contacts.get(s['id']) or '').strip() or s['note'].strip()))})
        expires=[s['expires'] for s in live if s['expires'] and s['state']!='pending']
        items.append({'id':sid,'username':a['username'],'contacts':contacts,'schools':[{'id':s['id'],'name':s['name'],'state':s['state'],'expires':s['expires'],'created':int(s.get('created') or 0),'trial':s['trial'],'paid':s.get('paid',False),'plan':s.get('plan',''),'experience':s.get('experience',False)} for s in owned],'school_count':len(live),'archived_count':len(owned)-len(live),'state':state,'active_count':active,'expires':min(expires) if expires else 0,'last_login':int(a['last_login'] or 0),'linked_account':account_names.get(links.get(sid),''),'same_contacts':[],'paid_count':sum(1 for s in live if s.get('paid')),'plans':sorted({s.get('plan','') for s in live if s.get('paid') and s.get('plan')}),'experience_count':sum(1 for s in live if s.get('experience'))})
    contacts={}
    for a in items:
        for contact in a['contacts']:contacts.setdefault(contact,[]).append(a['username'])
    for a in items:
        a['same_contacts']=sorted({u for c in a['contacts'] for u in contacts[c] if u!=a['username']})
    return {'items':items,'count':len(items),'duplicate_contacts':sum(len(v)>1 for v in contacts.values()),'checked':now}

def _school_metrics(s,midnight,now):
    result={'id':s['id'],'posts':0,'normal':0,'anonymous':0,'comments':0,'materials':0,'posting_off':False,'model_missing':False,'read_error':False}
    if not s['circle']:return result
    path=ROOT/'personas.sqlite3' if s['legacy'] else ROOT/'tenants'/s['id']/'personas.sqlite3'
    src=path
    snap=STATS/(str(s['id'])+'.sqlite3')
    if snap.exists():path=snap
    try:
        if not path.exists():result['read_error']=True;return result
        c=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=15)
        try:
            tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'settings' in tables:
                settings={}
                for scope,value in c.execute('SELECT scope,value FROM settings WHERE circle=?',(s['circle'],)):
                    try:settings[scope]=json.loads(value)
                    except (ValueError,TypeError):settings[scope]={}
                result['posting_off']='posting' in settings and not settings['posting'].get('enabled')
                model=settings.get('model',{});prov=str(model.get('provider') or 'deepseek').lower()
                file=src.parent/('model-key.dpapi' if prov=='deepseek' else 'model-key-'+prov+'.dpapi')
                try:result['model_missing']=not file.exists()
                except OSError:result['model_missing']=False
            else:result['model_missing']=True
            if 'events' in tables:
                records=[]
                for at,detail in c.execute("SELECT at,detail FROM events WHERE circle=? AND category='posting' AND json_valid(detail)",(s['circle'],)):
                    try:d=json.loads(detail)
                    except ValueError:continue
                    if d.get('result') not in ('submitted','verified') or d.get('action')!='排期发布':continue
                    if not d.get('feed_id') and not d.get('job'):continue
                    records.append((int(at),d))
                feed_for_job={str(d['job']):str(d['feed_id']) for _,d in records if d.get('job') and d.get('feed_id')}
                sent={}
                for at,d in records:
                    key=str(d.get('feed_id') or feed_for_job.get(str(d.get('job'))) or 'job:'+str(d.get('job')))
                    if key not in sent or at<sent[key][0]:sent[key]=(at,d.get('kind','normal'))
                for at,kind in sent.values():
                    if midnight<=at<=now:
                        result['posts']+=1
                        result['anonymous' if kind=='anonymous' else 'normal']+=1
            comments=set()
            if 'comment_sent' in tables:
                for feed,cid in c.execute("SELECT feed_id,comment_id FROM comment_sent WHERE circle=? AND state='verified' AND created>=? AND created<=? AND comment_id<>''",(s['circle'],midnight,now)):comments.add((str(feed),str(cid)))
            if 'qa_jobs' in tables:
                for feed,cid in c.execute("SELECT feed,comment_id FROM qa_jobs WHERE circle=? AND state='sent' AND sent_at>=? AND sent_at<=? AND comment_id<>''",(s['circle'],midnight,now)):comments.add((str(feed),str(cid)))
            result['comments']=len(comments)
            if 'material_catalog' in tables:
                result['materials']=c.execute('SELECT count(DISTINCT source) FROM material_catalog WHERE circle=? AND created>=? AND created<=?',(s['circle'],midnight,now)).fetchone()[0]
        finally:c.close()
    except (sqlite3.Error,OSError,ValueError):
        result['read_error']=True
    return result

def overview(con,now=None):
    now=int(now or time.time());midnight=int(datetime.fromtimestamp(now,TZ).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    schools=[s for s in school_rows(con,now) if not s['archived']]
    u=users(con,now)
    with ThreadPoolExecutor(max_workers=3) as pool:metrics=list(pool.map(lambda s:_school_metrics(s,midnight,now),schools))
    try:assigned={r[0] for r in con.execute('SELECT DISTINCT a.school FROM model_assignments a JOIN platform_models m ON m.id=a.model_id WHERE a.uses_text=1')}
    except sqlite3.Error:assigned=set()
    for m in metrics:
        if m['id'] in assigned:m['model_missing']=False
    life_counts={}
    for s in schools:
        key=s.get('lifecycle_state') or 'unknown'
        life_counts[key]=life_counts.get(key,0)+1
    accounts={r[0]:str(r[1] or '') for r in con.execute('SELECT school,username FROM school_accounts')}
    reminders=[]
    for s in schools:
        if s.get('archived') or s.get('suspended'):continue
        if not s.get('billing_paid'):continue
        if s.get('self_model'):continue
        if int(s.get('credit_balance') or 0)>0:continue
        reminders.append({'id':s['id'],'name':s['name'],'account':accounts.get(s['id'],''),
                          'note':s.get('note') or '','expires':s.get('expires') or 0,
                          'lifecycle':s.get('lifecycle_state') or '',
                          'lifecycle_label':s.get('lifecycle_label') or '',
                          'credit':0,'self_model':False})
    attention=[
      {'key':'model','label':'模型未配置','ids':[m['id'] for m in metrics if m['model_missing'] and not m['read_error']]},
      {'key':'unbound','label':'尚未绑定圈子','ids':[s['id'] for s in schools if not s['circle']]},
      {'key':'posting_off','label':'自动发帖已关闭','ids':[m['id'] for m in metrics if m['posting_off']]},
      {'key':'expired','label':'有效期已过','ids':[s['id'] for s in schools if s['state']=='expired']},
      {'key':'expired_credit','label':'到期消耗余额中','ids':[s['id'] for s in schools if s.get('lifecycle_state')=='expired_credit']},
      {'key':'stopped','label':'已停用（7天内）','ids':[s['id'] for s in schools if s.get('lifecycle_state')=='stopped']},
      {'key':'locked','label':'已锁定（超7天）','ids':[s['id'] for s in schools if s.get('lifecycle_state')=='locked']},
      {'key':'no_credit','label':'已付费但额度为0','ids':[x['id'] for x in reminders]},
    ]
    return {'summary':{'users':u['count'],'schools':len(schools),'trial':sum(s['trial'] and s['state']=='active' for s in schools),'soon':sum(s['state']=='active' and now<s['expires']<=now+7*86400 for s in schools)},'lifecycle':life_counts,'billing_reminders':reminders,'today':{key:sum(m[key] for m in metrics if not m['read_error']) for key in ('posts','normal','anonymous','comments','materials')},'applications':{'today':con.execute('SELECT count(*) FROM trial_apps WHERE at>=? AND at<=?',(midnight,now)).fetchone()[0],'week':con.execute('SELECT count(*) FROM trial_apps WHERE at>=? AND at<=?',(now-7*86400,now)).fetchone()[0]},'duplicate_contacts':u['duplicate_contacts'],'attention':attention,'soon_ids':[s['id'] for s in schools if s['state']=='active' and now<s['expires']<=now+7*86400],'incomplete':sum(m['read_error'] for m in metrics),'checked':now}
