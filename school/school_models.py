import time
"""Pilot: separate text/image model settings. Image falls back to selected text model."""
import json,os
from pathlib import Path
import model_client,vault
def recharge_url():
    """Optional external link. Never send a key, token or tenant identifier."""
    from urllib.parse import urlsplit
    raw=os.environ.get('HUYOU_MODEL_RECHARGE_URL','').strip()
    if not raw or len(raw)>2048 or '\\' in raw or any(ord(c)<33 or ord(c)==127 for c in raw):
        return ''
    try:
        p=urlsplit(raw)
        if (p.scheme!='https' or not p.hostname or p.username is not None or
            p.password is not None or p.port==0):
            return ''
    except ValueError:
        return ''
    return raw

def config(con,circle,scope):
    r=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(circle,scope)).fetchone()
    return json.loads(r[0]) if r else {}

def image_key(path,provider):
    return Path(path).with_name('vision-model-key'+('' if provider=='deepseek' else '-'+provider)+'.dpapi')

def _valid(key,circle):
    return bool(key and str(key.get('circle'))==str(circle) and key.get('key'))

def resolve_image(con,circle,path,*,resolved_text=None):
    cfg=config(con,circle,'vision')
    if cfg and cfg.get('model'):
        prov=model_client.provider_of(cfg)
        candidate=image_key(path,prov)
        if candidate.exists():
            key=vault.load(candidate)
            if _valid(key,circle) and (prov!='custom' or key.get('base_url')==str(cfg.get('base_url') or '').strip().rstrip('/')):
                return cfg,dict(key,source='school'),False
        return cfg,{},False
    cfg,key=resolved_text if resolved_text is not None else model_client.effective(con,circle,path)
    return cfg,key,True

def _describe(cfg,key,circle,fallback=False):
    ready=_valid(key,circle)
    return {'configured':ready and not fallback,'available':ready,'source':('fallback' if fallback else key.get('source','school')) if ready else 'none',
            'provider':model_client.provider_of(cfg),'label':model_client.PROVIDERS[model_client.provider_of(cfg)]['label'],
            'model':model_client.model_name(cfg) if ready else '','base_url':str(cfg.get('base_url') or ''),'fallback':fallback,
            'platform_name':str(key.get('name') or '') if ready else '',
            'free_fallback':bool(key.get('free_fallback')) if ready else False,
            'credit_exhausted':bool(key.get('credit_exhausted')) if ready else False,
            'is_free':bool(key.get('is_free')) if ready else False,
            'fallback_reason':str(key.get('fallback_reason') or '') if ready else ''}

def _text_sources(con,circle,path):
    raw_cfg=config(con,circle,'model')
    skey=model_client._school_key(raw_cfg,circle,path,'text')
    has_school=_valid(skey,circle)
    sprov=model_client.provider_of(raw_cfg)
    school_info={
        'configured':has_school,
        'provider':sprov,
        'label':model_client.PROVIDERS[sprov]['label'],
        'model':model_client.model_name(raw_cfg) if has_school else str(raw_cfg.get('model') or ''),
        'base_url':str(raw_cfg.get('base_url') or ''),
    }
    return raw_cfg,school_info

def status(con,circle,path,*,resolved_text=None):
    text,key=resolved_text if resolved_text is not None else model_client.effective(con,circle,path)
    image,ik,fallback=resolve_image(con,circle,path,resolved_text=(text,key))
    td=_describe(text,key,circle)
    raw_cfg,school_info=_text_sources(con,circle,path)
    td.update(prefer='school',has_school=bool(school_info['configured']),has_platform=False,
              can_switch=False,school=school_info,platform={'available':False})
    return {'text':td,'image':_describe(image,ik,circle,fallback),'recharge_url':recharge_url()}

def handle(con,circle,path,body):
    purpose=body.get('purpose','text')
    if purpose not in ('text','image'):raise ValueError('模型用途无效')
    action=body.get('action','status')
    if action=='status':return status(con,circle,path)
    if action=='defaults':
        return {'providers':[{'id':k,'label':v['label'],'text':v['default'],'image':v['vision']} for k,v in model_client.PROVIDERS.items()]}
    scope='model' if purpose=='text' else 'vision'
    if action=='prefer':
        if body.get('value') != 'school':
            raise ValueError('自部署版只使用本圈保存的模型密钥')
        return {'prefer':'school','status':status(con,circle,path)}
    if action=='clear':
        keys=list(Path(path).parent.glob('model-key*.dpapi')) if purpose=='text' else list(Path(path).parent.glob('vision-model-key*.dpapi'))+[Path(path).with_name('vision-key.dpapi')]
        for file in keys:
            if file.exists():file.unlink()
        old_cfg=config(con,circle,scope)
        kept={'policy':old_cfg['policy']} if purpose=='text' and old_cfg.get('policy') else {}
        if kept:
            con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,scope,json.dumps(kept,ensure_ascii=False)))
        else:
            con.execute('DELETE FROM settings WHERE circle=? AND scope=?',(circle,scope))
        con.execute("INSERT INTO events(circle,category,at,detail) VALUES(?,?,strftime('%s','now'),?)",(circle,'configuration',json.dumps({'action':'清除自配文字模型' if purpose=='text' else '清除自配图像模型'},ensure_ascii=False)))
        con.commit()
        return {'cleared':True}
    cfg=config(con,circle,scope)
    provider=str(body.get('provider') or cfg.get('provider') or 'deepseek').strip().lower()
    if provider not in model_client.PROVIDERS:raise ValueError('模型服务无效')
    kp=model_client.key_file(path,provider) if purpose=='text' else image_key(path,provider)
    entered=str(body.get('api_key') or '').strip()
    if len(entered)>512:raise ValueError('API Key长度无效')
    saved=vault.load(kp) if kp.exists() else {}
    if provider=='custom' and not entered:
        base=str(body.get('base_url') or '').strip().rstrip('/')
        if not base or saved.get('base_url')!=base:
            raise ValueError('首次配置或更改请求地址时须重新填写 API Key')
    key=entered or (saved.get('key','') if _valid(saved,circle) else '')
    if action=='list':
        if not key:raise ValueError('请先填写此服务的API Key')
        c={'provider':provider,'base_url':str(body.get('base_url') or '')}
        return {'models':model_client.list_models(c,key)}
    if action!='save':raise ValueError('操作无效')
    if not key:raise ValueError('请填写你的模型服务 API Key')
    info=model_client.PROVIDERS[provider]
    name=str(body.get('model') or (info['default'] if purpose=='text' else info['vision']) or '').strip()
    if not name or len(name)>120:raise ValueError('请填写有效的模型名称')
    target={'provider':provider,'model':name,'base_url':str(body.get('base_url') or '').strip() if provider=='custom' else info['base_url']}
    model_client.base_of(target) # validates custom URL before key is sent
    if purpose=='text':model_client.probe(target,key)
    else:
        # A tiny image probe verifies actual image input support, not just text completion.
        import io,base64
        from PIL import Image
        buffer=io.BytesIO();Image.new('RGB',(32,32),'white').save(buffer,format='PNG')
        pixel='data:image/png;base64,'+base64.b64encode(buffer.getvalue()).decode()
        payload={'model':name,'max_tokens':80,'messages':[{'role':'user','content':[{'type':'text','text':'仅回复OK。'},{'type':'image_url','image_url':{'url':pixel}}]}]}
        data=model_client._post(model_client.base_of(target),key,payload,timeout=30)
        if not (data.get('choices') or [{}])[0].get('message',{}).get('content'):
            raise ValueError('图像模型未返回有效内容')
    if entered:vault.save(kp,{'circle':circle,'key':key,'base_url':target['base_url'].rstrip('/')})
    prior=config(con,circle,scope);prior.update(target)
    prior['prefer']='school'
    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,scope,json.dumps(prior,ensure_ascii=False)))
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,strftime(\'%s\',\'now\'),?)',(circle,'configuration',json.dumps({'action':'保存文字模型' if purpose=='text' else '保存图像模型','provider':provider,'model':name},ensure_ascii=False)))
    con.commit()
    return {'saved':True,'synced':False}
