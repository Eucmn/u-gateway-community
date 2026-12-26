
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import time
_usage_scope = ContextVar("model_usage_scope", default=None)
_school_scope = ContextVar("model_school_scope", default=None)
_request_deadline = ContextVar("model_request_deadline", default=None)
_draft_checkpoint = ContextVar("model_draft_checkpoint", default=None)
import hashlib,json,os,socket,urllib.request,urllib.error,urllib.parse
from pathlib import Path
import vault
import free_model_queue
from cryptography.fernet import InvalidToken

# 支持的服务商。内置这 5 家地址固定，免得密钥被发到随便什么地方去。
# 「其他」是给中转站用的：地址和模型名都由圈主自己填，我们不猜。
# image 是生成头像用的模型，只有真能出图的服务商才填。DeepSeek 只有文本模型，
# 这里必须是空串，不能拿文本模型顶上去。
PROVIDERS={
 'deepseek':{'label':'DeepSeek','base_url':'https://api.deepseek.com','models':['deepseek-flash','deepseek-chat'],'default':'deepseek-flash','vision':'deepseek-flash','image':''},
 'zhipu':{'label':'智谱 GLM','base_url':'https://open.bigmodel.cn/api/paas/v4','models':['glm-4.5-flash','glm-4.5'],'default':'glm-4.5-flash','vision':'glm-4v-flash','image':'cogview-3-flash'},
 'openai':{'label':'ChatGPT','base_url':'https://api.openai.com/v1','models':['gpt-4o-mini','gpt-4o'],'default':'gpt-4o-mini','vision':'gpt-4o-mini','image':''},
 'moonshot':{'label':'Kimi','base_url':'https://api.moonshot.cn/v1','models':['moonshot-v1-8k','moonshot-v1-32k'],'default':'moonshot-v1-8k','vision':'moonshot-v1-8k','image':''},
 'dashscope':{'label':'通义千问','base_url':'https://dashscope.aliyuncs.com/compatible-mode/v1','models':['qwen-plus','qwen-flash'],'default':'qwen-plus','vision':'qwen-vl-plus','image':''},
 'custom':{'label':'其他（自填地址）','base_url':'','models':[],'default':'','vision':'','image':''},
}
DEFAULT_PROVIDER='deepseek'
DEFAULT_MODEL=PROVIDERS[DEFAULT_PROVIDER]['default']
DEEP_THINKING_PURPOSES={'qa_engine'}
DEEP_THINKING_MIN_CHARS=1200


def provider_of(cfg):
    """库里的 provider 有旧写法（DeepSeek），统一成小写 key。认不出来就看地址。"""
    raw=str((cfg or {}).get('provider') or '').strip().lower()
    if raw in PROVIDERS:return raw
    base=str((cfg or {}).get('base_url') or '').lower()
    for name,info in PROVIDERS.items():
        host=info['base_url'].split('//')[-1].split('/')[0]
        if host and host in base:return name
    # 地址不是这几家的，就是中转站，按「其他」走，别偷偷换成 DeepSeek
    if base.strip():return 'custom'
    return DEFAULT_PROVIDER


def model_name(cfg):
    """模型名。圈主自己挑过就用他挑的，没挑才回默认。

    2026-11-05 起不再只认白名单：加了「获取模型」，各家模型更新很快，
    白名单跟不上；而且中转站的模型名本来就不在白名单里。能不能用由 probe 验。
    """
    name=str((cfg or {}).get('model') or '').strip()
    if provider_of(cfg)=='custom':return name
    if name:return name
    return PROVIDERS[provider_of(cfg)]['default']


def image_model(cfg):
    """能生成头像的模型名。空串表示这家出不了图，不要拿文本模型硬顶。"""
    return str((PROVIDERS.get(provider_of(cfg)) or {}).get('image') or '')


def _deep_thinking(purpose,data):
    if str(purpose or '') not in DEEP_THINKING_PURPOSES:
        return False
    try:
        size=len(json.dumps(data,ensure_ascii=False))
    except (TypeError,ValueError):
        size=len(str(data or ''))
    return size>=DEEP_THINKING_MIN_CHARS


def thinking_disabled_for(model,purpose='',data=None,provider='',base=''):
    name=str(model or '').lower()
    if str(provider or '').lower()=='zhipu' and name.startswith(('glm-4.5','glm-4.6','glm-4.7')):
        return True
    return False


def list_models(cfg, key, timeout=20):
    """拉这个服务有哪些模型。各家都是 GET {base}/models，中转站一般也有。"""
    url=base_of(cfg).rstrip('/')+'/models'
    req=urllib.request.Request(url,headers={'Authorization':'Bearer '+str(key or ''),
                                            'Content-Type':'application/json'})
    try:
        with _safe_urlopen(req,timeout=timeout) as r:
            data=json.loads(r.read(1000000))
    except urllib.error.HTTPError as e:
        if e.code in (401,403):raise ValueError('密钥无效或没有权限，先确认密钥再获取模型') from None
        if e.code==404:raise ValueError('这个地址没有模型列表（404），模型名请自己填') from None
        raise ValueError('获取模型失败（%s），模型名可以自己填'%e.code) from None
    except urllib.error.URLError as e:
        raise ValueError('连不上这个地址（%s），检查一下请求地址'%str(getattr(e,'reason',None) or '网络不通')[:60]) from None
    except ValueError:raise
    except Exception:raise ValueError('获取模型失败，模型名可以自己填') from None
    rows=data.get('data') if isinstance(data,dict) else data
    if not isinstance(rows,list):rows=[]
    out=[]
    for x in rows:
        name=str((x.get('id') or x.get('name') or '') if isinstance(x,dict) else (x or '')).strip()
        if name and name not in out:out.append(name)
    if not out:raise ValueError('这个服务没返回模型列表，模型名请自己填')
    return out[:200]



def _validate_outbound_url(url):
    import ipaddress, socket
    parts = urllib.parse.urlsplit(str(url or '').strip())
    if parts.scheme.lower() != 'https' or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError('模型请求地址须为不包含账号密码的 HTTPS 地址')
    host = parts.hostname.strip().lower()
    if host in ('localhost', 'localhost.localdomain') or host.endswith('.local'):
        raise ValueError('模型请求地址不允许指向内网或本机地址')
    port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError('模型请求地址无法解析') from exc
    if not infos:
        raise ValueError('模型请求地址无法解析')
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split('%')[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError('模型请求地址不允许指向内网或本机地址')
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_host = (urllib.parse.urlsplit(req.full_url).hostname or '').lower()
        new_host = (urllib.parse.urlsplit(newurl).hostname or '').lower()
        if not new_host or new_host != old_host:
            raise ValueError('模型请求不允许跨域名重定向')
        _validate_outbound_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _resolve_safe_ip(url):
    import ipaddress, socket
    parts = urllib.parse.urlsplit(str(url or '').strip())
    host = (parts.hostname or '').strip().lower()
    port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    first_ip = None
    for info in infos:
        ip_str = info[4][0].split('%')[0]
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError('模型请求地址不允许指向内网或本机地址')
        if first_ip is None:
            first_ip = ip_str
    if not first_ip:
        raise ValueError('模型请求地址无法解析')
    return first_ip


def _safe_urlopen(req, timeout=30):
    import http.client, socket, ssl
    url = req.full_url if hasattr(req, 'full_url') else str(req)
    _validate_outbound_url(url)
    pinned_ip = _resolve_safe_ip(url)
    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            raw = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
            ctx = self._context if hasattr(self, '_context') and self._context else ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, r):
            return self.do_open(_PinnedHTTPConnection, r)
    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, r):
            return self.do_open(_PinnedHTTPSConnection, r)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PinnedHTTPHandler(), _PinnedHTTPSHandler(), _SafeRedirectHandler())
    return opener.open(req, timeout=timeout)


def base_of(cfg):
    """请求地址。内置服务商固定；「其他」用圈主填的那个。"""
    prov=provider_of(cfg)
    if prov!='custom':return PROVIDERS[prov]['base_url'].rstrip('/')
    base=str((cfg or {}).get('base_url') or '').strip().rstrip('/')
    if not base:raise ValueError('请填写模型请求地址（中转站给的接口地址，通常以 /v1 结尾）')
    if not base.lower().startswith(('http://','https://')):
        raise ValueError('模型请求地址须为不包含账号密码的 HTTPS 地址')
    _validate_outbound_url(base)
    return base


def key_file(key_path,provider):
    """DeepSeek 沿用老的 model-key.dpapi，其它服务各存各的。
    这样换服务商再换回来，原来的密钥还在，不会被覆盖掉。"""
    p=Path(key_path)
    if provider==DEFAULT_PROVIDER:return p
    return p.with_name(p.name[:-len('.dpapi')]+'-'+provider+'.dpapi')


def school_text_enabled():
    return True


def key_ready(key_path,cfg):
    return key_file(key_path,provider_of(cfg)).exists()


def _strip_fence(t):
    """有的模型会把 JSON 包在 ```json 里，剥掉再解析。"""
    t=str(t or '').strip()
    if t.startswith('```'):
        t=t[3:]
        if t[:4].lower()=='json':t=t[4:]
        t=t.strip()
        if t.endswith('```'):t=t[:-3]
    return t.strip()


def _why_of(e):
    """把中转站自己说的话捞出来。

    它们常用 502 / 403 表达「这个分组没开通」「上游拒绝」，有的还把真正的
    原因藏在 body 里。只看状态码就只会说「请检查密钥与余额」，把圈主引到
    错误的方向 —— 余额可能是够的，问题在分组权限。
    """
    try:raw=e.read(4000).decode('utf-8','ignore')
    except Exception:return ''
    if not raw.strip():return ''
    try:d=json.loads(raw)
    except Exception:return raw.strip()[:160]
    if not isinstance(d,dict):return str(d)[:160]
    err=d.get('error')
    if isinstance(err,dict):
        msg=str(err.get('message') or '')
        if msg:return msg[:160]
    if isinstance(err,str) and err.strip():return err.strip()[:160]
    for k in ('message','msg','detail'):
        if d.get(k):return str(d[k])[:160]
    return raw.strip()[:160]


_PLATFORM_COOLDOWN_DB = Path((_data_home() + '/school/model-cooldown.sqlite3'))


def _platform_window(upstream, now, *, hold=None, release=None):
    import logging
    import sqlite3
    from contextlib import closing
    try:
        with closing(sqlite3.connect(_PLATFORM_COOLDOWN_DB,timeout=.4)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS upstream_cooldown (upstream TEXT PRIMARY KEY, until INTEGER NOT NULL)')
            if hold is not None:
                db.execute('''INSERT INTO upstream_cooldown VALUES(?,?)
                    ON CONFLICT(upstream) DO UPDATE SET until=max(until,excluded.until)''',(upstream,now+hold))
                return
            if release is not None:
                db.execute('DELETE FROM upstream_cooldown WHERE upstream=? AND until=?',(upstream,release))
                return
            row=db.execute('SELECT until FROM upstream_cooldown WHERE upstream=?',(upstream,)).fetchone()
            if not row:return 0
            if row[0]>now:return -1
            lease=now+120
            claim=db.execute('UPDATE upstream_cooldown SET until=? WHERE upstream=? AND until<=?',(lease,upstream,now))
            return lease if claim.rowcount==1 else -1
    except (OSError,sqlite3.Error):
        logging.getLogger(__name__).warning('本地模型限流状态读取或写入失败')
        return 0


class ModelRateLimited(ValueError):
    """The provider or shared cooldown deferred a model request."""


class ModelUnavailable(ModelRateLimited):
    """A definite rejection before model work, safe to fall back from."""


class ModelAuthError(ModelUnavailable):
    """401/403 from the provider; safe to switch to the fallback model."""


class FreeQueueWait(ModelRateLimited):
    """The free request was not admitted."""


class ModelWindowClosed(ModelRateLimited):
    pass


@contextmanager
def request_deadline(deadline):
    token=_request_deadline.set(deadline)
    try:
        yield
    finally:
        _request_deadline.reset(token)


def _post(base,key,payload,timeout=90,*,hold_429=True):
    scope=_usage_scope.get()
    upstream=base.rstrip('/')+'|'+str(payload.get('model',''))
    pilot_free=bool(scope and len(scope)>6 and scope[6] and scope[5])
    guarded=bool(scope and scope[3] in ('platform','school') and not pilot_free)
    if guarded and scope[3]=='school':
        upstream='school:'+str(scope[1])+'|'+upstream
    lease=_platform_window(upstream,int(time.time())) if guarded else 0
    if lease==-1:
        error_type=ModelUnavailable if scope and len(scope)>6 and scope[6] else ModelRateLimited
        raise error_type('模型冷却中，未向上游发起请求')
    req=urllib.request.Request(base+'/chat/completions',data=json.dumps(payload).encode(),
                               headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
    started=time.monotonic()
    request_at=int(time.time())
    deadline=_request_deadline.get()
    if deadline is not None and request_at>=deadline:
        if lease:
            _platform_window(upstream,request_at,release=lease)
        raise ModelWindowClosed('自动备稿时段已结束，等待次日备稿窗口')
    usage={}
    outcome='request_error'
    try:
        lane=_credential_lane(base,key)
        urgent=bool(scope and scope[4] and scope[4][0]=='正式发布')
        admission=free_model_queue.admission(lane,_school_scope.get(),urgent) if pilot_free else nullcontext()
        with admission:
            request_at=int(time.time())
            if deadline is not None and request_at>=deadline:
                if lease:
                    _platform_window(upstream,request_at,release=lease)
                request_at=None
                raise ModelWindowClosed('自动备稿时段已结束，等待次日备稿窗口')
            with _safe_urlopen(req,timeout=timeout) as r:
                response=json.loads(r.read(1000000))
        reported=response.get('usage') if isinstance(response,dict) else None
        usage=reported if isinstance(reported,dict) else {}
        outcome='request_ok'
        if lease:
            _platform_window(upstream,int(time.time()),release=lease)
        return response
    except free_model_queue.Waiting as error:
        request_at=None
        raise FreeQueueWait(str(error)) from error
    except urllib.error.HTTPError as error:
        outcome=f'http_{error.code}'
        if guarded and error.code in (400,402,403,429,502,503,504):
            why=_why_of(error)
            error.huyou_why=why
            exhausted=error.code==402 or _quota_exhausted(why)
            delay=(error.headers or {}).get('Retry-After','')
            minimum=120 if error.code in (402,429) else 90
            hold=3600 if exhausted else (min(900,max(minimum,int(delay))) if str(delay).isdigit() else minimum)
            if (exhausted or error.code in (429,502,503,504)) and not (error.code==429 and not hold_429):
                _platform_window(upstream,int(time.time()),hold=hold)
        raise


def _quota_exhausted(message):
    normalized=' '.join(str(message or '').casefold().replace('_',' ').replace('-',' ').split())
    return any(term in normalized for term in (
        'insufficient user quota','insufficient quota','insufficient balance','quota exhausted',
        'out of credits','quota exceeded','balance is insufficient',
        '余额不足','余额已用完','资源包已用完','额度已用完','额度耗尽','用量已耗尽','额度不足',
    ))


def _ask(base,key,model,system,data,max_tokens=2000,thinking=False,timeout=90,hold_429=True):
    """真正发一次请求并把 JSON 拿回来。call 和 probe 都走这里，错误说法保持一致。"""
    if not model:raise ValueError('请填写模型名称（中转站文档里写的那个）')
    payload={'model':model,'messages':[{'role':'system','content':system},{'role':'user','content':json.dumps(data,ensure_ascii=False)}],'response_format':{'type':'json_object'},'max_tokens':max_tokens}
    # 思考开关只有 DeepSeek 和智谱认，别家发了会报错。
    # 智谱 glm-4.5 默认开思考：一次人设要 30 秒，还吃掉 800 多 token，
    # 900 的 max_tokens 被挤得正文都没了 —— 必须一起关掉。
    if model.lower().startswith('glm-5.3'):
        payload['reasoning_effort']='low'
    elif thinking:
        payload['thinking']={'type':'disabled'}
    try:
        try:result=_post(base,key,payload,timeout,hold_429=hold_429)
        except urllib.error.HTTPError as e:
            # 有些中转站不认 response_format，去掉再试一次，别直接判死
            body=getattr(e,'huyou_why',None)
            if body is None:body=_why_of(e)
            e.huyou_why=body
            if e.code==400 and 'response_format' in body:
                payload.pop('response_format',None);result=_post(base,key,payload,timeout,hold_429=hold_429)
            elif e.code==400 and 'thinking' in body and 'thinking' in payload:
                # 有的中转站不认这个开关，去掉再试一次，不能因为关了思考反而调不通
                payload.pop('thinking',None);result=_post(base,key,payload,timeout,hold_429=hold_429)
            else:raise
        scope=_usage_scope.get()
        if scope and len(scope)>6 and scope[6] and not result.get('choices'):
            error=result.get('error')
            if isinstance(error,dict):
                why=' '.join(str(error.get(k) or '') for k in ('code','message'))
            else:
                why=error
            if _quota_exhausted(why):
                raise ModelUnavailable('模型额度已耗尽')
        _msg=(result.get('choices') or [{}])[0].get('message') or {}
        _text=_msg.get('content') or ''
        if not _text.strip():raise ValueError('模型返回了空内容（多半是被 token 上限截断），请重试')
        out=json.loads(_strip_fence(_text))
        if not isinstance(out,dict):raise ValueError('模型返回的不是 JSON 对象，请重试')
    except urllib.error.HTTPError as e:
        # 429 是限流，401/403 是密钥，404 可能是地址也可能是「这个分组没开通这个模型」，
        # 502 多半是上游拒绝。光看状态码分不清，必须把上游自己说的话一起给出来。
        why=getattr(e,'huyou_why',None)
        if why is None:why=_why_of(e)
        tail=('：'+why) if why else ''
        scope=_usage_scope.get()
        if scope and len(scope)>6 and scope[6]:
            if e.code==402 or e.code in (400,403,429) and _quota_exhausted(why):
                raise ModelUnavailable('模型额度已耗尽'+tail) from None
            if e.code in (401,403):
                raise ModelAuthError('模型密钥或授权不可用'+tail) from None
            if e.code==429:
                raise ModelUnavailable('模型限流，等待恢复'+tail) from None
        if e.code==402:raise ModelRateLimited('模型额度或余额不足%s；未执行外部操作'%tail) from None
        if e.code==429:raise ModelRateLimited('模型服务繁忙（请求过于频繁），请过几分钟再试%s；未执行外部操作'%tail) from None
        if e.code in (502,503,504) and _usage_scope.get():
            raise ModelRateLimited('模型上游暂不可用（%s）%s，等待恢复；未执行外部操作'%(e.code,tail)) from None
        if e.code in (401,403):raise ModelAuthError('模型密钥无效或没有权限%s；未执行外部操作'%tail) from None
        if e.code==404:raise ValueError('模型地址或模型名不对（404）%s；未执行外部操作'%tail) from None
        raise ValueError('模型服务返回错误（%s）%s；未执行外部操作'%(e.code,tail or '，请检查密钥与余额')) from None
    except ValueError:raise
    except urllib.error.URLError as e:
        # 地址写错、域名解析不了、端口不通都落到这里。必须点名是地址，
        # 不然圈主看到「请检查余额」会去充钱，问题根本不在那儿。
        _why=getattr(e,'reason',None)
        if isinstance(_why,(socket.timeout,TimeoutError)) or 'timed out' in str(_why):
            raise ValueError('连不上模型地址（超时），请检查请求地址是否可访问；未执行外部操作') from None
        raise ValueError('连不上模型地址（%s），请检查请求地址有没有写错；未执行外部操作'%str(_why or '网络不通')[:80]) from None
    except OSError as e:
        # 有些情况 urllib 不包 URLError，连接被重置/拒绝会直接漏出来
        if isinstance(e,(socket.timeout,TimeoutError)):
            raise ValueError('连不上模型地址（超时），请检查请求地址是否可访问；未执行外部操作') from None
        raise ValueError('连不上模型地址（%s），请检查请求地址有没有写错；未执行外部操作'%(str(e) or type(e).__name__)[:80]) from None
    except Exception:raise ValueError('模型处理失败，请检查模型设置与余额；未执行外部操作') from None
    return out,{'model':result.get('model',model),'usage':result.get('usage',{})}


def _thinks(model):
    """中转站常把思考模型挂在「其他」下面，光看 provider 判不出来，只能看模型名。"""
    name=(model or '').lower()
    return ('deepseek' in name and 'flash' in name) or 'glm-4.5' in name or 'glm-4.6' in name


def probe(cfg,key,timeout=30):
    """保存前试一次：拿还没落库的配置真调一遍，通不过就抛 ValueError。

    存进去一个用不了的配置，圈主只会以为整个后台坏了 —— 宁可当场告诉他哪不对。
    超时给 30 秒：保存按钮只是变灰，等太久圈主会以为页面卡死了。
    """
    prov=provider_of(cfg)
    model=model_name(cfg)
    return _ask(base_of(cfg),str(key or ''),model,
                '你是测试助手，只回 JSON。',{'task':'返回 {"ok":true}'},
                800,thinking_disabled_for(model,'probe',{'task':'返回 {"ok":true}'},prov,base_of(cfg)),timeout)



def _school_key(cfg,circle,key_path,purpose='text'):
    if purpose!='text' or school_text_enabled():
        provider=provider_of(cfg)
        kp=key_file(key_path,provider)
        key=vault.load(kp) if kp.exists() else {}
        if key and str(key.get('circle'))==str(circle) and key.get('key'):
            if provider=='custom' and key.get('base_url') != str(cfg.get('base_url') or '').strip().rstrip('/'):
                return {}
            return dict(key,source='school')
    return {}


def effective(con,circle,key_path,purpose='text',cfg=None):
    if cfg is None:
        row=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(circle,'model' if purpose=='text' else 'vision')).fetchone()
        cfg=json.loads(row[0]) if row else {}
    skey=_school_key(cfg,circle,key_path,purpose)
    return cfg,skey



_LEGACY_SCHOOL = {'v': None}


def _school_of(con):
    """从连接的文件路径推断当前学校。租户库路径里带 school id，主校走 legacy 记录。"""
    import sqlite3
    try:
        for row in con.execute('PRAGMA database_list'):
            path = str(row[2] or '')
            if '/tenants/' in path:
                return path.split('/tenants/', 1)[1].split('/', 1)[0]
    except Exception:
        pass
    if _LEGACY_SCHOOL['v'] is None:
        value = ''
        try:
            reg = sqlite3.connect('file:' + os.environ.get('HUYOU_REGISTRY', (_data_home() + '/registry/registry.sqlite3')) + '?mode=ro', uri=True, timeout=3)
            try:
                row = reg.execute('SELECT school FROM tenants WHERE legacy=1').fetchone()
                value = str(row[0]) if row else ''
            finally:
                reg.close()
        except Exception:
            value = ''
        _LEGACY_SCHOOL['v'] = value
    return _LEGACY_SCHOOL['v'] or ''


_HOURLY_CAP = 80


def _offpeak_window():
    """DeepSeek 谷价时段（00:30–08:30）。这段时间单价低，允许一次把当天配额跑完。"""
    lt=time.localtime()
    return (lt.tm_hour==0 and lt.tm_min>=30) or (1<=lt.tm_hour<8) or (lt.tm_hour==8 and lt.tm_min<30)


_REVIEW_PURPOSES = ('catalog_review', 'material_importer', 'patrol')
_REVIEW_HOURLY_CAP = 60      # 审核类每小时上限：正常 20–40，超出就是在反复试素材


def _hourly_cap(key_path, circle, purpose=''):
    """超过本小时上限就抛限流，让调用方按「稍后重试」处理，不再烧钱。"""
    import sqlite3
    import time as _t
    from contextlib import closing
    try:
        path = Path(key_path).with_name('model-usage.sqlite3')
        if not path.exists():
            return
        hour_start = int(_t.time()) // 3600 * 3600
        review = str(purpose or '') in _REVIEW_PURPOSES
        cap = _REVIEW_HOURLY_CAP if review else _HOURLY_CAP
        if _offpeak_window():cap*=5   # 谷价时段放开上限，避免批次被挤到白天峰价
        sql = ('SELECT count(*) FROM text_calls WHERE at>=? AND circle=? AND purpose=?'
               if review else 'SELECT count(*) FROM text_calls WHERE at>=? AND circle=?')
        args = (hour_start, circle, purpose) if review else (hour_start, circle)
        with closing(sqlite3.connect(path, timeout=0.4)) as con:
            row = con.execute(sql, args).fetchone()
        if row and row[0] >= cap:
            raise ModelRateLimited('%s本小时已达上限（%d 次），下个小时再继续；未执行外部操作'
                                   % ('审核' if review else '模型调用', cap))
    except ModelRateLimited:
        raise
    except Exception:
        return


def _credential_lane(base,key):
 return hashlib.sha256((base.rstrip('/')+'\0'+key).encode()).hexdigest()


def routing_pilot(school):
    return False


@contextmanager
def draft_checkpoint(path,identity):
 token=_draft_checkpoint.set((Path(path).with_name('model-draft-checkpoints.sqlite3'),identity))
 try:
  yield
 finally:
  _draft_checkpoint.reset(token)


def _checkpoint(path,digest,result=None):
 import sqlite3
 from contextlib import closing
 now=int(time.time())
 with closing(sqlite3.connect(path,timeout=3)) as db, db:
  db.execute('CREATE TABLE IF NOT EXISTS draft_steps(digest TEXT PRIMARY KEY, at INTEGER, value TEXT)')
  if result is None:
   row=db.execute('SELECT value FROM draft_steps WHERE digest=? AND at>=?',(digest,now-21600)).fetchone()
   return tuple(json.loads(row[0])) if row else None
  db.execute('DELETE FROM draft_steps WHERE at<?',(now-21600,))
  db.execute('INSERT OR REPLACE INTO draft_steps VALUES(?,?,?)',(digest,now,json.dumps(result,ensure_ascii=False)))



def task_ref(con,circle,stage,identity):
    step=_draft_checkpoint.get()
    # The scheduler's stable attempt identifies a slot even if the candidate pool changes.
    if step and stage in ('source_selector/0','source_editor/0'):
        identity=None
    def canonical(v):
        if isinstance(v,dict):return ['dict',sorted([(str(type(k).__name__),str(k),canonical(x)) for k,x in v.items()])]
        if isinstance(v,(tuple,list)):return [canonical(x) for x in v]
        if isinstance(v,(set,frozenset)):return sorted((canonical(x) for x in v),key=repr)
        return v
    data=['huyou',str(_school_of(con)),str(circle),stage,step[1] if step else None,canonical(identity)]
    encoded=json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':'),default=str)
    return 'model/'+hashlib.sha256(encoded.encode()).hexdigest()

_bill_ref=ContextVar('bill_ref',default=None)
def call(con,circle,key_path,system,data,max_tokens=2000,*,timeout=90,trace=None,business_ref=None):
 import sys
 purpose=Path(sys._getframe(1).f_code.co_filename).stem
 school=_school_of(con)
 if business_ref is None:
  business_ref=task_ref(con,circle,'compat/'+purpose,trace or (system,data,max_tokens))
 token=_bill_ref.set(business_ref)
 try:
  cfg,key=effective(con,circle,key_path)
  return _call_one(con,circle,key_path,system,data,max_tokens,timeout,trace,school,cfg,key,False,purpose)
 finally:_bill_ref.reset(token)

def _call_one(con,circle,key_path,system,data,max_tokens,timeout,trace,school,cfg,key,pilot,purpose):
 provider=provider_of(cfg)
 if not key or key.get('source')!='school' or str(key.get('circle'))!=str(circle) or not key.get('key'):
  raise ValueError('请先在运行概况中配置本圈的文字模型和密钥')
 system=system+'\n社区全局要求：'+str(cfg.get('policy',''))
 _hourly_cap(key_path,circle,purpose)
 model=model_name(cfg)
 thinking=thinking_disabled_for(model,purpose,data,provider,base_of(cfg))
 token=_usage_scope.set((key_path,circle,purpose,'school',trace,False,False))
 stoken=_school_scope.set(school)
 try:
  result,meta=_ask(base_of(cfg),key['key'],model,system,data,max_tokens,thinking,timeout,hold_429=True)
  meta=dict(meta or {})
  meta['actual_model']=str(meta.get('model') or model)
  meta['fallback']=False
  return result,meta
 finally:
  _usage_scope.reset(token)
  _school_scope.reset(stoken)


def sync_school_model(*args,**kwargs):
    """Keys are never copied into another tenant."""
    return False
