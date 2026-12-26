"""Private local credential resolver. No HTTP route or master key access for schools."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json,os,pwd,socket,socketserver,sqlite3,struct,threading,time
from pathlib import Path
from cryptography.fernet import Fernet
import lifecycle
SOCKET=(_data_home() + '/registry/model-resolver.sock')
DB=(_data_home() + '/registry/registry.sqlite3')
CREDIT_DB=(_data_home() + '/registry/credit.sqlite3')
KEY_FILE=(_data_home() + '/admin/secret.key')
TRIAL_DAYS=3
TRIAL_SECONDS=TRIAL_DAYS*86400
SWEEP_INTERVAL=600


def _credit_active(school):
    """这个圈是否已经买了额度且在有效状态（启用计费 + 余额 > 0）。"""
    try:
        cc=sqlite3.connect('file:'+CREDIT_DB+'?mode=ro',uri=True,timeout=15)
        try:
            row=cc.execute("SELECT balance,enabled FROM credit_accounts WHERE product_line='huyou' AND account=?",
                           (school,)).fetchone()
            return bool(row and int(row[1])==1 and int(row[0])>0)
        finally:cc.close()
    except Exception:
        return False


def _has_credit_account(school):
    """这个圈是否已纳入付费额度体系（有 enabled=1 的额度账户，不按免费体验到期处理）。"""
    try:
        cc=sqlite3.connect('file:'+CREDIT_DB+'?mode=ro',uri=True,timeout=15)
        try:
            row=cc.execute("SELECT enabled FROM credit_accounts WHERE product_line='huyou' AND account=?",
                           (school,)).fetchone()
            return bool(row and int(row[0])==1)
        finally:cc.close()
    except Exception:
        return False


def _trial_active(c,school,now=None):
    """新注册/新开通圈子自建校时间起 72 小时内享消费模型免费体验。"""
    now=int(time.time() if now is None else now)
    row=c.execute('SELECT created FROM schools WHERE id=?',(school,)).fetchone()
    if not row or not row[0]:
        return False
    return now < int(row[0]) + TRIAL_SECONDS


MODEL2_NAME='deepseek-v4.1-flash-1214'
MODEL2_BASE='https://provider.example.invalid/v1'


def _pick(c,name_like):
    return c.execute('SELECT id,name,provider,base_url,key_enc,text_model FROM platform_models'
                     ' WHERE uses_text=1 AND name LIKE ? ORDER BY created DESC,id LIMIT 1',(name_like,)).fetchone()


def _pick_paid(c):
    """新购/体验圈默认消费模型 2；缺失时才回退任一消费模型。"""
    row=c.execute('SELECT id,name,provider,base_url,key_enc,text_model FROM platform_models'
                  ' WHERE uses_text=1 AND (text_model=? OR base_url LIKE ? OR name LIKE ?)'
                  ' ORDER BY created DESC,id LIMIT 1',
                  (MODEL2_NAME,'https://provider.example.invalid/%','消费模型 2%')).fetchone()
    return row or _pick(c,'消费模型%')


def _pick_fallback(c):
    """容灾兜底只选消费模型 1-DeepSeek，绝不把失败的模型 2 再兜一次。"""
    return _pick(c,'消费模型 1%')


def _persist(school,model_id,event_action=None):
    """把自动选的结果写回分配表，总后台才看得见。写不进去也不影响本次解析。"""
    try:
        w=sqlite3.connect(DB,timeout=30)
        w.execute('PRAGMA busy_timeout=30000')
        try:
            with w:
                w.execute('DELETE FROM model_assignments WHERE school=? AND uses_text=1',(school,))
                w.execute('INSERT OR REPLACE INTO model_assignments(school,model_id,uses_text,uses_image)'
                          ' VALUES(?,?,1,0)',(school,model_id))
                if event_action:
                    w.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                              ('__platform__','platform',int(time.time()),
                               json.dumps({'action':event_action,'school':school,'model_id':model_id},ensure_ascii=False)))
        finally:w.close()
        return True
    except Exception:
        return False


def _auto_model(c,school,now=None):
    """没分配时自动决定用哪个模型：买过额度或 3 天新圈体验期内用消费模型，其余用免费模型。"""
    use_paid=_credit_active(school) or _trial_active(c,school,now)
    row=_pick_paid(c) if use_paid else _pick(c,'免费模型%')
    if not row:
        row=_pick(c,'免费模型%') or _pick(c,'消费模型%')
    if row:
        _persist(school,row[0])
    return row


def sweep_expired_trials(now=None):
    """定期把已满 3 天体验期且未买额度的圈子从消费模型自动降回免费模型。"""
    now=int(time.time() if now is None else now)
    downgraded=[]
    c=sqlite3.connect('file:'+DB+'?mode=ro',uri=True,timeout=15)
    try:
        free_row=_pick(c,'免费模型%')
        if not free_row:
            return downgraded
        candidates=c.execute(
            "SELECT a.school,s.created FROM model_assignments a "
            "JOIN platform_models m ON m.id=a.model_id "
            "JOIN schools s ON s.id=a.school "
            "WHERE a.uses_text=1 AND m.name LIKE '消费模型%'"
        ).fetchall()
        for school,created in candidates:
            if _has_credit_account(school):
                continue
            if created and now < int(created) + TRIAL_SECONDS:
                continue
            if _persist(school,free_row[0],event_action='3天体验到期自动降级免费模型'):
                downgraded.append(school)
    finally:
        c.close()
    return downgraded


def resolve(school,circle,purpose,now=None):
    if purpose not in ('text','image','text-paid','text-free','text-paid-fallback') or not school or not circle:
        return {}
    now=int(time.time() if now is None else now)
    c=sqlite3.connect('file:'+DB+'?mode=ro',uri=True,timeout=15)
    try:
        row=c.execute('SELECT t.circle,s.suspended,s.archived FROM schools s JOIN tenants t ON t.school=s.id WHERE s.id=?',(school,)).fetchone()
        if not row or str(row[0])!=str(circle) or row[1] or row[2]:
            return {}
        life=lifecycle.state(c,school,now,persist=False)
        if not life.get('auto'):
            return {}
        explicit=purpose in ('text-paid','text-free','text-paid-fallback')
        fallback=purpose=='text-paid-fallback'
        if explicit:
            mode=purpose
            purpose='text'
        column='uses_text' if purpose=='text' else 'uses_image'
        rows=c.execute('SELECT m.id,m.name,m.provider,m.base_url,m.key_enc,m.text_model FROM model_assignments a JOIN platform_models m ON m.id=a.model_id WHERE a.school=? AND a.'+column+'=1 ORDER BY m.created DESC,m.id',(school,)).fetchall()
        free_fallback=False
        credit_exhausted=False
        if explicit:
            membership=c.execute('SELECT owner_school FROM school_memberships WHERE school=?',(school,)).fetchone()
            owner=membership[0] if membership else school
            if mode in ('text-paid','text-paid-fallback') and not (_trial_active(c,school,now) or _credit_active(owner)):
                return {}
            if mode=='text-paid':
                row=_pick_paid(c)
            elif mode=='text-paid-fallback':
                row=_pick_fallback(c)
            else:
                row=_pick(c,'免费模型%')
            rows=[row] if row else []
        elif purpose=='text':
            # 没分配：自动给一个（买过额度或 3 天新圈体验期内用消费模型，其余用免费模型）。
            if not rows:
                row=_auto_model(c,school,now)
                if row:rows=[row]
            # 已分配但还挂在免费模型上，而现在已经买了额度或在 3 天体验期内：立刻升到消费模型。
            elif len(rows)==1 and str(rows[0][1] or '').startswith('免费模型') and (_credit_active(school) or _trial_active(c,school,now)):
                row=_pick_paid(c)
                if row:
                    _persist(school,row[0]);rows=[row]
            # 已分配消费模型，但未纳入付费额度且 3 天免费体验已到期：立刻降回免费模型。
            elif len(rows)==1 and str(rows[0][1] or '').startswith('消费模型') and (not _has_credit_account(school)) and (not _trial_active(c,school,now)):
                row=_pick(c,'免费模型%')
                if row:
                    _persist(school,row[0],event_action='3天体验到期自动降级免费模型');rows=[row]
            # 已分配消费模型且纳入付费计费，但余额<=0：本次解析临时回落到免费模型，不覆盖分配表（充值后自动恢复消费模型）。
            elif len(rows)==1 and str(rows[0][1] or '').startswith('消费模型') and _has_credit_account(school) and (not _credit_active(school)):
                credit_exhausted=True
                free_row=_pick(c,'免费模型%')
                if free_row:
                    rows=[free_row]
                    free_fallback=True
        if not rows:return {}
        if len(rows)>1:raise ValueError('当前学校存在重复的模型用途分配，请在总后台调整')
        mid,name,provider,base,encrypted,text_model=rows[0]
        if provider not in ('deepseek','zhipu','custom') or (provider=='custom' and not (base or '').strip()):
            raise ValueError('此分配尚缺模型名称，请使用已支持的服务商')
        key=Fernet(Path(KEY_FILE).read_bytes()).decrypt(encrypted.encode()).decode()
        is_free=bool(free_fallback or str(name or '').startswith('免费模型'))
        return {'id':mid,'name':name,'provider':provider,'base_url':base or '','key':key,
                'model':text_model if purpose=='text' else '','free_fallback':free_fallback,
                'credit_exhausted':credit_exhausted,'is_free':is_free,'fallback':fallback}
    finally:c.close()

def cancel_assignment(school,circle,purpose):
    if purpose not in ('text','image') or not school or not circle:
        raise ValueError('模型用途或学校无效')
    c=sqlite3.connect(DB,timeout=30)
    c.execute('PRAGMA busy_timeout=30000')
    try:
        with c:
            row=c.execute('SELECT circle FROM tenants WHERE school=?',(school,)).fetchone()
            if not row or str(row[0])!=str(circle):raise ValueError('学校与圈子不匹配')
            column='uses_text' if purpose=='text' else 'uses_image'
            c.execute('UPDATE model_assignments SET '+column+'=0 WHERE school=?',(school,))
            c.execute('DELETE FROM model_assignments WHERE school=? AND uses_text=0 AND uses_image=0',(school,))
            c.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                      ('__platform__','platform',int(time.time()),json.dumps({'action':'取消模型分配','school':school,'purpose':purpose,'via':'school-config'},ensure_ascii=False)))
        return {'cancelled':True}
    finally:c.close()

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        uid=struct.unpack('3i',self.request.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]
        if uid not in (0,pwd.getpwnam('huyou-school').pw_uid,pwd.getpwnam('huyou-admin').pw_uid):return
        try:
            raw=self.rfile.readline(4097)
            if len(raw)>4096:raise ValueError('请求过大')
            b=json.loads(raw)
            if b.get('action')=='cancel-assignment':
                result=cancel_assignment(str(b.get('school') or ''),str(b.get('circle') or ''),b.get('purpose'))
            else:
                result={'credential':resolve(str(b.get('school') or ''),str(b.get('circle') or ''),b.get('purpose'))}
        except ValueError as e:result={'error':str(e)}
        except Exception:result={'error':'暂时无法读取分配模型'}
        self.wfile.write(json.dumps(result).encode()+b'\n')

class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads=True

def _sweep_loop():
    time.sleep(30)
    while True:
        try:
            sweep_expired_trials()
        except Exception:
            pass
        time.sleep(SWEEP_INTERVAL)

def start():
    path=Path(SOCKET)
    if path.exists():path.unlink()
    server=Server(SOCKET,Handler)
    os.chmod(SOCKET,0o660) # directory setgid gives huyou-registry group
    threading.Thread(target=server.serve_forever,daemon=True,name='model-resolver').start()
    threading.Thread(target=_sweep_loop,daemon=True,name='trial-model-sweep').start()
    return server
