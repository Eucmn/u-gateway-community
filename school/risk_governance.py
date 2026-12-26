"""Opt-in keyword notifications and verified, notification-first removal."""

import json
import re
import secrets
import time
import unicodedata

import dm_session
import move


def schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS risk_rules(circle TEXT PRIMARY KEY,value TEXT NOT NULL)''')
    con.execute('''CREATE TABLE IF NOT EXISTS risk_recipients(
        circle TEXT,uid TEXT,name TEXT,sender TEXT,challenge TEXT,issued INTEGER,verified INTEGER,
        PRIMARY KEY(circle,uid))''')
    con.execute('''CREATE TABLE IF NOT EXISTS risk_actions(
        circle TEXT,feed TEXT,state TEXT,detail TEXT,created INTEGER,PRIMARY KEY(circle,feed))''')


def _text(value):
    return unicodedata.normalize('NFKC', str(value)).casefold()


def _keywords(value):
    if not isinstance(value, str):
        raise ValueError('关键词格式无效')
    words = list(dict.fromkeys(word.strip() for word in _text(value).splitlines() if word.strip()))
    if len(words) > 50 or any(not 2 <= len(word) <= 60 for word in words):
        raise ValueError('每档最多 50 个关键词，每个 2 至 60 个字')
    return words


def classify(content, config):
    text = _text(content)
    for action in ('remove','notify'):
        for word in config.get(action, []):
            if word in text:
                return action, word
    return None


def _config(con, circle):
    row = con.execute('SELECT value FROM risk_rules WHERE circle=?',(circle,)).fetchone()
    return json.loads(row[0]) if row else {}


def _resolve(session, circle, name):
    result = session.core('/v8/circle/search/user',{'query':name,'circle_id':circle,'score':0})
    if result.get('status') != 100000:
        raise ValueError('狐友账号查询失败')
    data = result.get('data') or {}
    ids = {str(row['userId']) for key in ('masterList','adminList','memberList')
           for row in data.get(key) or [] if row.get('userName')==name and row.get('userId')}
    if len(ids)!=1:
        raise ValueError('请填写可唯一匹配的本圈狐友昵称')
    uid=ids.pop()
    if not uid.isdigit() or uid==str(session.uid):
        raise ValueError('接收账号必须与发送账号不同')
    return uid


def _messages(node, sender='', recipient=''):
    if isinstance(node,list):
        for item in node:
            yield from _messages(item,sender,recipient)
    elif isinstance(node,dict):
        sender=str(node.get('from_user_id') or sender)
        recipient=str(node.get('to_user_id') or recipient)
        yield sender,recipient,node
        for value in node.values():
            if isinstance(value,(list,dict)):
                yield from _messages(value,sender,recipient)


def _history(session):
    result=dm_session.exchange(session,'history',{'last_priv_eid':'0','last_grp_eid':'0','limit':100})
    if result.get('status') != 100000:
        raise ValueError('私信读取失败，请检查账号授权卡的私信连接')
    return (result.get('data') or {}).get('priv_msgs',[])


def _send(session, uid, **fields):
    response=dm_session.exchange(session,'send',{'to_user_id':uid,'user_id':session.uid,**fields})
    message=(response.get('data') or {}).get('msg_data') or {}
    if response.get('status') != 100000 or not (message.get('id') or message.get('msg_id')):
        raise ValueError('私信发送未确认，请检查私信连接（%s）'%response.get('status'))
    return message


DISABLED_ACTIONS={'risk_test','risk_verify','risk_add_recipient'}


def handle(session,con,circle,body):
    schema(con)
    action=body.get('action')
    if action in DISABLED_ACTIONS:
        raise ValueError('私信通知已停用，请到「通知设置」绑定企业微信、钉钉或 QQ 机器人 Webhook')
    sender=str(session.uid)
    if action=='risk_get':
        config=_config(con,circle)
        rows=con.execute('SELECT uid,name,sender,verified FROM risk_recipients WHERE circle=? ORDER BY issued',(circle,))
        return {'enabled':bool(config.get('enabled')),'notify':config.get('notify',[]),'remove':config.get('remove',[]),
                'recipients':[{'id':uid,'name':name,'verified':bool(ok and owner==sender)} for uid,name,owner,ok in rows]}
    if not session.authorized:
        raise ValueError('请先扫码授权狐友管理员')
    if action=='risk_save':
        enabled=body.get('enabled')
        if not isinstance(enabled,bool):raise ValueError('开关格式无效')
        notify,remove=_keywords(body.get('notify','')),_keywords(body.get('remove',''))
        if enabled:
            if not notify and not remove:raise ValueError('请先填写关键词')
            if not con.execute('SELECT 1 FROM risk_recipients WHERE circle=? AND sender=? AND verified=1',(circle,sender)).fetchone():
                raise ValueError('请先验证至少一个接收账号')
        old=_config(con,circle)
        stamp=int(time.time())
        if enabled and not old.get('enabled'):
            existing=move.list_feeds(session,circle,'')['items']
            con.executemany('INSERT OR IGNORE INTO risk_actions VALUES (?,?,?,?,?)',
                            [(circle,item['id'],'baseline','{}',stamp) for item in existing])
        value={'enabled':enabled,'notify':notify,'remove':remove,
               'start':old.get('start',stamp) if old.get('enabled') and enabled else stamp,'last':old.get('last',0)}
        con.execute('INSERT OR REPLACE INTO risk_rules VALUES (?,?)',(circle,json.dumps(value,ensure_ascii=False)))
        return {'saved':True}
    if action=='risk_test':
        name=str(body.get('name') or '').strip()
        if not 1<=len(name)<=60:raise ValueError('请输入接收人昵称')
        uid=_resolve(session,circle,name)
        old=con.execute('SELECT issued FROM risk_recipients WHERE circle=? AND uid=?',(circle,uid)).fetchone()
        now=int(time.time())
        if old and now-old[0]<60:raise ValueError('请间隔一分钟再发送测试')
        if not old and con.execute('SELECT count(*) FROM risk_recipients WHERE circle=?',(circle,)).fetchone()[0]>=10:
            raise ValueError('接收人最多 10 个')
        code='确认 '+str(100000+secrets.randbelow(900000))
        con.execute('INSERT OR REPLACE INTO risk_recipients VALUES (?,?,?,?,?,?,0)',(circle,uid,name,sender,code,now))
        con.commit()
        _send(session,uid,type=0,message='【圈子治理】请回复「'+code+'」，确认接收治理通知。')
        return {'sent':True}
    uid=str(body.get('id') or '')
    if action=='risk_remove_recipient':
        con.execute('DELETE FROM risk_recipients WHERE circle=? AND uid=?',(circle,uid))
        return {'saved':True}
    if action=='risk_verify':
        row=con.execute('SELECT sender,challenge,issued FROM risk_recipients WHERE circle=? AND uid=?',(circle,uid)).fetchone()
        if not row or row[0]!=sender or time.time()-row[2]>3600:
            raise ValueError('请重新发送测试消息')
        for frm,to,msg in _messages(_history(session)):
            content=msg.get('msg') or msg.get('message')
            if frm==uid and to==sender and isinstance(content,str) and re.sub(r'\s+','',content)==row[1].replace(' ',''):
                con.execute('UPDATE risk_recipients SET verified=1 WHERE circle=? AND uid=?',(circle,uid))
                return {'verified':True}
        return {'verified':False}
    raise ValueError('风险规则操作无效')


def _confirmed_card(session, uid, feed, receipt):
    mid=str(receipt.get('id') or receipt.get('msg_id'))
    for sender,recipient,item in _messages(_history(session)):
        if sender!=str(session.uid) or recipient!=uid or str(item.get('id') or item.get('msg_id'))!=mid or str(item.get('type'))!='3':
            continue
        links=' '.join(str(item.get(key) or '') for key in ('feed_id','feed_url','feed_original_url'))
        if re.search(r'(?<!\d)'+re.escape(feed)+r'(?!\d)',links):return True
    return False


def _process(session,con,circle,feed,action,word,recipients,before):
    result={'action':'风险通知' if action=='notify' else '风险通知后移出','feed':feed,'keyword':word,'delivered':0}
    try:
        for uid in recipients:
            receipt=_send(session,uid,type=3,feed_id=feed)
            if not _confirmed_card(session,uid,feed,receipt):
                raise ValueError('动态转发回执待核对')
            result['delivered']+=1
        if action=='remove':
            response=session.core('/v8/circle/feed/unlink',{'circle_id':circle,'feed_id':feed,'reason':'其他','note':'命中本圈移出关键词'},post=True)
            result['platform_status']=response.get('status')
            after={x['id'] for x in move.list_feeds(session,circle,'')['items']}
            if feed in after or not (after & (before-{feed}) or response.get('status')==100000):
                raise ValueError('移出请求已提交，结果待核对')
        result['result']='已移出' if action=='remove' else '已通知'
        state='done'
    except Exception as error:
        result['result']='待核对'
        result['reason']=str(error)[:160] if isinstance(error,ValueError) else type(error).__name__
        state='uncertain'
    encoded=json.dumps(result,ensure_ascii=False)
    con.execute('UPDATE risk_actions SET state=?,detail=? WHERE circle=? AND feed=?',(state,encoded,circle,feed))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES (?,?,?,?)',(circle,'governance',int(time.time()),encoded))
    con.commit()


HARD = (
    '入党', '入党积极', '积极分子', '党员', '预备党员', '正式党员',
    '党组织', '党委', '党总支', '党支部', '党支部书记', '党委书记', '党总支书记',
    '党政', '党政机关', '党政办', '党建', '党建工作', '党课', '党课学习',
    '党性', '党纪', '党章', '党费', '党旗', '党徽', '党的', '党中央', '党委会',
    '支部大会', '组织生活', '政治面貌', '政治学习', '思想政治',
    '发展对象', '思想汇报', '推优入党', '三会一课', '两个维护', '四个意识',
    '四个自信', '意识形态', '政治任务', '政治站位',
    '共青团', '共青团员', '团员', '团委', '团总支', '团支部', '团组织', '团干部',
    '团课', '团日', '主题团日', '青年大学习', '智慧团建', '入团', '团费',
    '团旗', '团徽', '少先队', '少先队员', '红领巾',
    '两会', '政协', '党代会', '团代会', '全国人大', '人大代表', '人大常委会',
    '党的二十大', '二十大', '学习强国', '红色教育', '红色活动', '主题教育',
    '主题党日', '组织生活会', '民主生活会', '民主评议',
)

_HARD_LAST = {}


def _hard_tick(session, con, circle, now):
    """Global hard removal for party/league content published by filler accounts.

    Only feeds that have a matching posting_queue record are touched, so
    ordinary user posts are never removed by this rule.
    """
    if now - int(_HARD_LAST.get(circle, 0) or 0) < 900:
        return
    _HARD_LAST[circle] = now
    try:
        items = move.list_feeds(session, circle, '', count=15)['items']
    except Exception:
        return
    handled = 0
    for item in items:
        if handled >= 2:
            break
        feed = str(item.get('id') or '')
        if not feed.isdigit():
            continue
        try:
            mine = con.execute("SELECT 1 FROM posting_queue WHERE circle=? AND json_extract(value,'$.feed_id')=? LIMIT 1", (circle, feed)).fetchone()
        except Exception:
            mine = None
        if not mine:
            continue
        if con.execute('SELECT 1 FROM risk_actions WHERE circle=? AND feed=?',
                       (circle, feed)).fetchone():
            continue
        try:
            full = move._feed(session, circle, feed)
        except Exception:
            continue
        text = _text(full.get('content') or '')
        word = next((w for w in HARD if w in text), '')
        if not word:
            continue
        reserved = con.execute(
            'INSERT OR IGNORE INTO risk_actions VALUES (?,?,?,?,?)',
            (circle, feed, 'pending', '{}', now)).rowcount
        con.commit()
        if reserved != 1:
            continue
        result = {'action': '党政团内容全局移出', 'feed': feed, 'keyword': word}
        state = 'uncertain'
        try:
            response = session.core('/v8/circle/feed/unlink', {
                'circle_id': circle, 'feed_id': feed,
                'reason': '其他', 'note': '命中党政团内容全局规则',
            }, post=True)
            after = {str(x.get('id') or '') for x in
                     move.list_feeds(session, circle, '', count=20)['items']}
            if feed in after:
                raise ValueError('回读仍在圈子动态列表中')
            result['result'] = '已移出'
            result['platform_status'] = response.get('status')
            state = 'done'
        except Exception as error:
            result['result'] = '待核对'
            result['reason'] = str(error)[:160]
        encoded = json.dumps(result, ensure_ascii=False)
        con.execute('UPDATE risk_actions SET state=?,detail=? WHERE circle=? AND feed=?',
                    (state, encoded, circle, feed))
        con.execute('INSERT INTO events(circle,category,at,detail) VALUES (?,?,?,?)',
                    (circle, 'governance', int(time.time()), encoded))
        con.commit()
        handled += 1


def tick(session, con, circle):
    try:
        schema(con)
    except Exception:
        pass
    now=int(time.time())
    try:
        _hard_tick(session, con, circle, now)
    except Exception:
        pass
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_rules'").fetchone():return
    config=_config(con,circle)
    if not config.get('enabled') or now-int(config.get('last',0))<300:return
    recipients=[uid for uid, in con.execute('SELECT uid FROM risk_recipients WHERE circle=? AND sender=? AND verified=1 ORDER BY issued',(circle,str(session.uid)))]
    if not recipients:return
    config['last']=now
    con.execute('UPDATE risk_rules SET value=? WHERE circle=?',(json.dumps(config,ensure_ascii=False),circle));con.commit()
    if dm_session.handle(session,'status')['state']!='connected':return
    items=move.list_feeds(session,circle,'')['items']
    before={item['id'] for item in items}
    handled=0
    for item in items:
        if handled>=3:return
        feed=str(item.get('id') or '')
        stamp=int(item.get('time') or 0)
        if stamp>10**12:stamp//=1000
        if not feed.isdigit() or not config.get('start',now)<=stamp<=now+60:continue
        if con.execute('SELECT 1 FROM risk_actions WHERE circle=? AND feed=?',(circle,feed)).fetchone():continue
        try:
            full=move._feed(session,circle,feed)
        except ValueError:
            continue
        if str(full.get('userId'))==str(session.uid):continue
        match=classify(full.get('content',''),config)
        if not match:continue
        reserve=con.execute('INSERT OR IGNORE INTO risk_actions VALUES (?,?,?,?,?)',(circle,feed,'pending','{}',now))
        con.commit()
        if reserve.rowcount!=1:continue
        _process(session,con,circle,feed,*match,recipients,before)
        handled+=1
