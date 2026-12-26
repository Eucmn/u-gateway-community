"""试用资格校验：一个管理员号只能开一所体验校；登记名和真实圈子名严格比对。

只对「体验校」生效：trial_apps 有记录且 promoted_at 为空。
正式校、主校、已转正、已归档：不写 uid、不查重、不比对 —— 一律跳过。

三条容易做错的地方（方案第 1 节、第 3 节）：
1. 平台接口读不到真实名时，跳过比对，按「未锁定」处理，不误伤。
2. 超管改名称必须同时改 schools.name 和 trial_apps.circle_name（在 platform_admin 里）。
3. 严格相等，不去后缀、不做模糊 —— 填简称必然被锁，这是已知代价。

本模块只读单校库不动，写的是中央登记库的两个新列。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import os, sqlite3, time

import errlog

MESSAGE = '圈子名称和申请时填的不一致，暂时不能操作，请联系管理员'
USED = '这个狐友账号已经用过一次体验了，一所学校只能体验一次'

REFRESH_TTL = 30          # 平台调用 30 秒内不重复打（比对本身每次读库，很便宜）
_REFRESH = {}             # school -> 上次向平台要真实名的时间


class TrialUsed(ValueError):
    """扫的这个狐友号已经开过别的体验校。"""


def _db():
    return os.environ.get('HUYOU_REGISTRY', (_data_home() + '/registry/registry.sqlite3'))


def _ro():
    return sqlite3.connect('file:%s?mode=ro' % _db(), uri=True, timeout=2)


def _rw():
    con = sqlite3.connect(_db(), timeout=20)
    con.isolation_level = None
    return con


def _row(school):
    """返回 (circle_name, name_real, promoted_at, admin_uid, schools.name, archived)。

    表是新加的列、老库还没 ALTER 过时会抛错 —— 一律当「读不到」，按未锁定处理。
    """
    try:
        con = _ro()
        try:
            return con.execute(
                'SELECT t.circle_name,t.name_real,t.promoted_at,t.admin_uid,s.name,s.archived'
                ' FROM trial_apps t JOIN schools s ON s.id=t.school'
                ' WHERE t.school=? ORDER BY t.id DESC LIMIT 1', (school,)).fetchone()
        finally:
            con.close()
    except Exception:
        return None


def _write(sql, args):
    try:
        con = _rw()
        try:
            con.execute(sql, args)
        finally:
            con.close()
        return True
    except Exception:
        errlog.note('写 trial_apps 失败')
        return False


def _circle_name(session, circle):
    """从平台读这个圈子的真实名字。读不到返回空串，调用方据此跳过比对。"""
    if not circle or session is None:
        return ''
    try:
        r = session.core('/circle/show/v21', {'circle_id': circle, 'with_share': 0})
        data = (r or {}).get('data') or {}
        for key in ('circleName', 'name'):
            value = str(data.get(key) or '').strip()
            if value:
                return value
        inner = data.get('circle') or {}
        for key in ('circleName', 'name'):
            value = str(inner.get(key) or '').strip()
            if value:
                return value
    except Exception:
        pass
    # 退一步：管理圈子列表里本来就有名字，扫码时刚拉过同一份数据。
    try:
        r = session.core('/circle/manage/joined/list/v20', {'score': 0, 'count': 100})
        for item in ((r or {}).get('data') or {}).get('list', []):
            if str(item.get('circleId')) == str(circle):
                return str(item.get('circleName') or '').strip()
    except Exception:
        pass
    return ''


def state(school):
    """这门校现在锁不锁。只读库，不调平台，慢不了。

    返回 {'locked','applied','real','trial'}：
      applied = 申请时填的名字（总后台改名后会跟着一起变）
      real    = 最近一次从平台读到的真实圈子名
    """
    blank = {'locked': False, 'applied': '', 'real': '', 'trial': False}
    row = _row(school)
    if not row:
        return blank                      # 正式校 / 主校 / 没记录：完全不参与
    circle_name, name_real, promoted, _uid, name_now, archived = row
    if promoted or archived:
        return blank                      # 已转正、已归档：不比对
    real = (name_real or '').strip()
    now = (name_now or '').strip()
    applied = (circle_name or '').strip()
    if not real or not now:
        return dict(blank, trial=True, applied=applied, real=real)   # 没读到真实名：不锁
    return {'locked': now != real, 'applied': applied, 'real': real, 'trial': True}


def refresh(school, circle, session):
    """运行概况加载时向平台要一次真实圈子名，写回 name_real 再比对。

    只对体验校做；正式校连平台都不调。30 秒内不重复调。
    """
    row = _row(school)
    if not row:
        return None
    if row[2] or row[5]:
        return None
    now = time.time()
    last = _REFRESH.get(school) or 0
    if now - last < REFRESH_TTL:
        return None
    _REFRESH[school] = now
    name = _circle_name(session, circle)
    if not name:
        return None                       # 平台抽风：保留旧值，不锁
    if name != (row[1] or '').strip():
        _write('UPDATE trial_apps SET name_real=? WHERE school=?', (name, school))
    return name


def on_authorized(school, circle, session):
    """扫码成功后：记 uid、查这个号有没有别的体验校、顺手记真实圈子名。

    拿不到 uid 或读不到库时什么都不写、也不拦 —— 不能因为平台抽风把客户挡在门外。
    """
    uid = str(getattr(session, 'uid', '') or '').strip()
    if not uid:
        return {'recorded': False}
    row = _row(school)
    if not row:
        return {'recorded': False}        # 正式校：不记、不拦
    if row[2]:
        return {'recorded': False}        # 已转正：不记、不拦
    con = _rw()
    try:
        con.execute('BEGIN IMMEDIATE')
        hit = con.execute(
            'SELECT 1 FROM trial_apps WHERE admin_uid=? AND school<>? AND promoted_at IS NULL LIMIT 1',
            (uid, school)).fetchone()
        if hit:
            con.execute('ROLLBACK')
            raise TrialUsed(USED)
        con.execute('UPDATE trial_apps SET admin_uid=? WHERE school=?', (uid, school))
        con.execute('COMMIT')
    except TrialUsed:
        raise
    except Exception:
        try:
            con.execute('ROLLBACK')
        except Exception:
            pass
        errlog.note('记 admin_uid 失败，先放行')
        return {'recorded': False}
    finally:
        con.close()
    name = _circle_name(session, circle)
    if name:
        _write('UPDATE trial_apps SET name_real=? WHERE school=?', (name, school))
    return {'recorded': True, 'real': name}


# ---------------------------------------------------------------- 写接口判定

# 读接口白名单：列出来的都是「看了不会改东西」的。
# 值是允许的 action 集合；None 表示这个接口整个都算读。
# 没列进来的 /api/* 一律算写 —— 锁定期间宁可挡住，也不留后门。
READS = {
    # 纯读
    '/api/anonymous-status': None,
    '/api/overview': None,
    '/api/logs': None,
    '/api/persona-templates': None,
    '/api/knowledge/list': None,
    '/api/knowledge/preview': None,
    '/api/model-list': None,
    '/api/activity': None,
    '/api/admin': None,
    '/api/auth': None,
    '/api/circles': None,
    '/api/notices': None,
    '/api/lock-state': None,
    # 登录/注册/验证卡密/改密码/绑圈子永远放行，不然客户彻底进不去
    '/api/school-login': None,
    '/api/school-register': None,
    '/api/school-signup': None,
    '/api/school-verify': None,
    '/api/school-password': None,
    '/api/school-logout': None,
    '/api/bind-circle': None,
    # 同一个接口读写在 action 上区分
    '/api/comments': {'list', 'stats', 'keyword_list', 'pending'},
    '/api/move': {'list', 'boards', 'rules_get', 'rules_table', 'auto_get', 'risk_get', 'history', 'detail'},
    '/api/hot-topics': {'', 'list', 'refresh_status', 'inspect', 'school_rule_list'},
    '/api/channel-source': {'status', 'poll', 'choices', 'search', 'boards'},
    '/api/persona-lib': {'list', 'bulk_status'},
    '/api/tasks': {'list'},
    '/api/posting-queue': {'list'},
    '/api/collector': {'', 'list', 'status'},
    '/api/knowledge/learning': {'', 'status'},
    '/api/qa': {'', 'list', 'pending'},
    '/api/identities': {'', 'list'},
    '/api/dm-session': {'status'},
    '/api/workspaces': {'list'},
}


def is_write(path, body):
    """这个请求算不算「写」。算写才会在锁定状态下被拒。

    白名单之外一律算写：漏判一个读接口，客户只是某一页打不开；
    漏判一个写接口，整个锁定就成了一句空话。所以取「默认拒绝」。
    """
    body = body or {}
    act = str(body.get('action') or '')
    if path=='/api/identity-switch':
        return str(body.get('action') or 'status') not in {'status','records'}
    if path in {'/api/avatar-batch','/api/nickname-batch'}:return str(body.get('action') or 'status')!='status'
    if path == '/api/post-retention':return str(body.get('action') or 'list')!='list'
    if path == '/api/config':
        return bool(body.get('save'))
    allow = READS.get(path, 'MISSING')
    if allow == 'MISSING':
        return True
    if allow is None:
        return False
    return act not in allow


# 后台顶部红条：页面渲染时直接拼进 HTML（改名的名字要转义）
def banner(lock):
    import html as _html
    if not lock.get('locked'):
        return ''
    esc = _html.escape
    return ('<div class="lockbar" id="lockbar"><div class="lb-t">' + MESSAGE + '</div>'
            '<div class="lb-c">申请时填的：<b>' + esc(lock.get('applied') or '—') +
            '</b>　·　圈子里实际叫：<b>' + esc(lock.get('real') or '—') + '</b></div></div>')


# 锁定状态变了要能自己更新，不然客户得刷新才知道
LOCK_SCRIPT = """
(function(){
  // 学校跑的是快照页（releases/<版本>.html），可能没有 data-lock 这个属性，这里自己补上。
  document.documentElement.setAttribute('data-lock',__LOCK_STATE__==='1'?'1':'0');
  var bar=document.getElementById('lockbar'),cur=__LOCK_STATE__==='1';
  function paint(lock){
    if(!lock)return;
    var now=!!lock.locked;
    document.documentElement.setAttribute('data-lock',now?'1':'0');
    if(now&&!bar){
      bar=document.createElement('div');bar.className='lockbar';bar.id='lockbar';document.body.appendChild(bar);
    }
    if(bar&&now){
      bar.innerHTML='<div class="lb-t">圈子名称和申请时填的不一致，暂时不能操作，请联系管理员</div>'+
        '<div class="lb-c">申请时填的：<b>'+(lock.applied||'—')+'</b>　·　圈子里实际叫：<b>'+(lock.real||'—')+'</b></div>';
    }
    if(!now&&bar){bar.remove();bar=null}
    cur=now;
  }
  function tick(){
    fetch('/api/lock-state',{method:'POST',headers:{'Content-Type':'application/json','X-Api-Key':'__LOCK_TOKEN__'},
      body:'{}'}).then(function(r){return r.ok?r.json():null}).then(function(d){if(d&&typeof d.locked==='boolean')paint(d)}).catch(function(){});
  }
  setInterval(tick,60000);
})();
"""
