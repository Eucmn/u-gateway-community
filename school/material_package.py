"""V0.96：离线审稿素材导入包。

包是塔菲从外部来源（腾讯文档《每日热点话题》等公开表格）拉取并粗筛后生成的
JSON 文件，放在 <HUYOU_WORK>/import/ 下。这里走和每日采集完全相同的分类、
入库链路：

 1. material_catalog 已有同源记录 → 跳过（existing）；
 2. 敏感来源（尺度较大/瓜两表）：强制 kind=anonymous，绝不进普通帖；
 3. material_importer._batch 用同一份 POLICY 逐条判 usable/why/kind/时段/专业
    （专科拦考研、专业大类不符照拦）；
 4. material_store.add(check_dup=False)：查重已在离线阶段完成（跨表去重 +
    与现有全量素材内容比对），不再跑 30 天窗口的逐条扫描，不然 2 万条要扫到天亮；
 5. 进度落在 material_packages 表，worker 重启后从断点继续，不重复花钱。

发布端的第二道闸在 material_store.pending_pool（自动选材）和
publication_queue.schedule（人工排期）：敏感素材同圈至少隔
material_store.SENSITIVE_DAYS 天才能再发一条。
"""
import json,os,threading,time
from pathlib import Path

# 每批送模型的条数，与 material_importer.classify 一致
BATCH=20

def _dir():
    return Path(os.environ.get('HUYOU_WORK') or '.')/'import'

def schema(con):
    con.execute('''CREATE TABLE IF NOT EXISTS material_packages(
        name TEXT PRIMARY KEY,total INTEGER,cursor INTEGER DEFAULT 0,
        added INTEGER DEFAULT 0,existing INTEGER DEFAULT 0,skipped INTEGER DEFAULT 0,
        disputed INTEGER DEFAULT 0,done INTEGER DEFAULT 0,error TEXT,updated INTEGER)''')

def label_of(name):
    """给圈主看的中文名，不暴露文件名。"""
    low=str(name or '').lower()
    if 'sensitive' in low:
        return '敏感内容（只进匿名）'
    digits=''.join(ch for ch in low if ch.isdigit())
    if digits:
        return '第 %d 批' % int(digits)
    return '素材包'


def packages():
    """import/ 目录下的包清单（不含进度，进度查 status）。"""
    out=[];d=_dir()
    if d.is_dir():
        for p in sorted(d.glob('*.json')):
            try:
                head=json.loads(p.read_text(encoding='utf-8'))
                items=head.get('items') or []
                out.append({'name':p.name,'label':label_of(p.name),
                    'source':str(head.get('source') or '')[:120],
                    'total':len(items),'sensitive':sum(1 for x in items if x.get('sensitive'))})
            except Exception:
                out.append({'name':p.name,'label':label_of(p.name),'source':'（文件损坏）','total':-1,'sensitive':0})
    return out

_STATE={}

def status(con,name):
    """DB 里的断点进度 + 本进程的运行标记。"""
    schema(con)
    out={'name':name,'running':False,'total':0,'cursor':0,'added':0,'existing':0,
         'skipped':0,'disputed':0,'done':False,'error':None,'updated':0}
    row=con.execute('SELECT name,total,cursor,added,existing,skipped,disputed,done,error,updated FROM material_packages WHERE name=?',(name,)).fetchone()
    if row:
        out.update(name=row[0],total=row[1],cursor=row[2],added=row[3],existing=row[4],
                   skipped=row[5],disputed=row[6],done=bool(row[7]),error=row[8],updated=row[9])
    st=_STATE.get(name) or {}
    if st.get('running'):out['running']=True
    if st.get('error') and not out['error']:out['error']=st['error']
    return out

_LOCKS={}
def _lock(name):
    return _LOCKS.setdefault(name,threading.Lock())

def _one_batch(con,circle,key_path,name,now):
    """导入一批（≤BATCH 条）。返回 (本批条数, status)。"""
    import material_store,material_importer,subject_policy
    material_store.schema(con)
    path=_dir()/name
    head=json.loads(path.read_text(encoding='utf-8'))
    items=head.get('items') or []
    schema(con)
    # 建表是写语句；下面分类要调模型，先提交再等。
    con.commit()
    row=con.execute('SELECT cursor,added,existing,skipped,disputed FROM material_packages WHERE name=?',(name,)).fetchone()
    if row:
        cur,added,existing,skipped,disputed=row
    else:
        cur,added,existing,skipped,disputed=0,0,0,0,0
    if cur>=len(items):
        con.execute('UPDATE material_packages SET done=1,updated=? WHERE name=?',(now,name));con.commit()
        return 0,status(con,name)
    chunk=items[cur:cur+BATCH]
    pool=[]
    for it in chunk:
        ident=str(it.get('id') or '')
        if not ident:continue
        if con.execute('SELECT 1 FROM material_catalog WHERE circle=? AND source=?',(circle,ident)).fetchone():
            existing+=1;continue
        value={'id':ident,'content':str(it.get('content') or '')[:6000],'images':[],
            'source_circle':str(it.get('source_circle') or ''),'source_circle_id':'',
            'source_anonymous':False,
            'url':'https://hy.sns.sohu.com/?feedDetail='+ident if ident.isdigit() else '',
            'collected':now,'source_type':'package',
            'package':str(head.get('source') or name)[:120],
            'package_sheet':str(it.get('sheet') or ''),'package_date':str(it.get('date') or '')}
        if it.get('sensitive'):value['sensitive']=True
        value['content']=subject_policy.strip_today_title(value['content'])
        if material_store.blocked(con,circle,ident,material_store.fingerprint(value)):
            skipped+=1;continue
        if material_store.recent_package_duplicate(con,circle,value,now):
            existing+=1;continue
        decision=subject_policy.assess(con,circle,value,now)
        if decision.get('blocked') or subject_policy.sensitive_reason(value['content']):
            skipped+=1;continue
        pool.append(value)
    con.commit()
    if pool:
        # 素材包也不能绕过入库检查：先按敏感规则过一遍，命中的直接跳过。
        import subject_policy
        skipped=[];clean=[]
        for value in pool:
            hit=subject_policy.sensitive_reason(value.get('content',''))
            if hit:
                value.update(usable=False,why=hit[0],suggested_kind='anonymous',preferred_kind='anonymous',
                             classification_reason='敏感内容（%s）：%s'%(hit[1],hit[2]))
                skipped.append(value)
            else:
                clean.append(value)
        rows=material_importer._batch(con,circle,key_path,clean)[0] if clean else []
        for value in skipped+rows:
            if value.get('sensitive'):
                # 用户定的规矩：尺度较大/瓜两表的内容绝不进普通素材，一律匿名发。
                value['suggested_kind']='anonymous';value['preferred_kind']='anonymous'
                if value.get('usable'):
                    value['classification_reason']='敏感来源(%s)：只走匿名，至少隔%d天发1条'%(value.get('package_sheet') or '敏感',material_store.SENSITIVE_DAYS)
            if value.get('usable') is False:
                skipped+=1;continue
            if not con.in_transaction:
                con.execute('BEGIN IMMEDIATE')
            if material_store.recent_package_duplicate(con,circle,value,now):
                existing+=1;continue
            result=material_store.add(con,circle,value['id'],value,now,check_dup=False)
            if result in ('existing','duplicate'):
                existing+=1
            else:
                st=con.execute('SELECT state FROM material_catalog WHERE circle=? AND source=?',(circle,value['id'])).fetchone()
                state=st[0] if st else ''
                if state=='disputed':disputed+=1
                elif state=='skipped' or result in ('skipped','blocked'):skipped+=1
                else:added+=1
    cur+=len(chunk)
    finished=cur>=len(items)
    con.execute('INSERT OR REPLACE INTO material_packages(name,total,cursor,added,existing,skipped,disputed,done,updated) VALUES(?,?,?,?,?,?,?,?,?)',
        (name,len(items),cur,added,existing,skipped,disputed,1 if finished else 0,now))
    if finished:
        # 每个包完成时留一条总账，模型花了多少钱可查
        try:
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle,'configuration',now,json.dumps({'action':'素材包导入完成','package':name,
                    'total':len(items),'added':added,'existing':existing,'skipped':skipped,
                    'disputed':disputed},ensure_ascii=False)))
        except Exception:
            pass
    con.commit()
    return len(chunk),status(con,name)

def start(connect,circle,key_path,name):
    """点一下就返回，导入在后台线程跑；进度用 status() 查。"""
    name=str(name or '')
    if '/' in name or '\\' in name or '..' in name or not name.endswith('.json'):
        raise ValueError('素材包文件名不合法')
    if not (_dir()/name).is_file():raise ValueError('没有找到这个素材包')
    lk=_lock(name)
    if not lk.acquire(False):raise ValueError('这个素材包正在导入，请稍后查看进度')
    st=_STATE.setdefault(name,{})
    if st.get('running'):
        try:lk.release()
        except Exception:pass
        return {'started':False,'running':True}
    st.update(running=True,started=int(time.time()),error=None)
    def _fail(msg):
        st.update(error=msg)
        try:
            with connect() as bg:
                schema(bg);bg.execute('UPDATE material_packages SET error=? WHERE name=?',(msg,name));bg.commit()
        except Exception:
            pass
    def run():
        try:
            with connect() as bg:
                while True:
                    n,info=_one_batch(bg,circle,key_path,name,int(time.time()))
                    st.update(info)
                    if info.get('done') or n==0:break
                    time.sleep(1.0)  # 平台模型键是几个学校共享的，留口气
        except ValueError as e:
            _fail(str(e)[:300])
        except Exception as e:
            _fail('素材包导入出错：%s'%str(e)[:200])
            print('[package] 导入 %s 出错 %s: %s'%(name,type(e).__name__,str(e)[:200]),flush=True)
        finally:
            st.update(running=False)
            try:lk.release()
            except Exception:pass
    threading.Thread(target=run,daemon=True).start()
    return {'started':True,'running':True}
