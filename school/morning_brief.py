"""Morning brief pilot. The external generator supplies news and renders the PNG."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import filler_pause as fp
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import secrets
import threading
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image

SCHOOL = __import__('os').environ.get('HUYOU_SCHOOL', '')
_BRIEF_TIMEOUT = 45
_BRIEF_WINDOW = 5400      # 发送窗口 90 分钟
_BRIEF_RETRY_GAP = 600     # 失败后至少隔 10 分钟再试
_BRIEF_MAX_TRIES = 5
_BRIEF_PREP_MINUTES = 40   # 发帖前 40 分钟就把图准备好，别卡在发帖时刻
SITE = __import__('os').environ.get('HUYOU_BRIEF_URL','')
SHARE = 'RFOGXE6IFI'
ZONE = ZoneInfo('Asia/Shanghai')
DEFAULT_TIME = '08:30'
CITY = {'name':'西安','admin':'陕西省','lat':34.3416,'lon':108.9398}
ROLLOUT = Path((_data_home() + '/school/morning-brief-all-schools'))

def available(school):
    return school==SCHOOL or ROLLOUT.is_file()

def suggested_city(title):
    import subject_policy
    aliases={'苏电论坛':'淮安','淮师':'淮安'}
    for name,city in aliases.items():
        if name in title:return city
    return subject_policy.school_city(title)

def weather_city(name):
    if name=='西安':return CITY
    query=urllib.parse.urlencode({'name':name.removesuffix('市'),'count':10,'language':'zh','format':'json'})
    try:
        with urllib.request.urlopen('https://geocoding-api.open-meteo.com/v1/search?'+query,timeout=7) as res:
            rows=json.load(res).get('results') or []
    except (OSError,ValueError) as error:
        raise ValueError('暂时无法查询天气城市') from error
    label=name.removesuffix('市')
    match=next((x for x in rows if x.get('country_code')=='CN' and str(x.get('name','')).removesuffix('市')==label),None)
    if not match:raise ValueError('未找到该天气城市，请填写城市名')
    return {'name':name,'admin':match.get('admin1',''),'lat':match['latitude'],'lon':match['longitude']}


def config(con,circle):
    row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='morning_brief'",(circle,)).fetchone()
    return dict({'time':DEFAULT_TIME,'enabled':False,'qr':'','actor':'','city':''},**(json.loads(row[0]) if row else {}))


def validate_qr(src):
    if not isinstance(src,str) or len(src)>13000 or not re.fullmatch(r'data:image/(?:png|jpeg);base64,[A-Za-z0-9+/]+=*',src):
        raise ValueError('请选择有效的小程序码图片')
    raw=base64.b64decode(src.split(',',1)[1],validate=True)
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in ('JPEG','PNG') or not all(64<=n<=384 for n in img.size):
                raise ValueError
            img.verify()
    except (OSError,ValueError,Image.DecompressionBombError) as err:
        raise ValueError('小程序码图片格式或尺寸无效') from err
    return src


def normalize_upload(src):
    from PIL import ImageOps, UnidentifiedImageError

    if not isinstance(src,str) or ',' not in src:
        raise ValueError('没有收到图片文件，请重新选择')
    if len(src)>11_200_000:
        raise ValueError('图片超过 8 MB，请上传较小的图片')
    try:
        raw=base64.b64decode(src.split(',',1)[1],validate=True)
    except ValueError as err:
        raise ValueError('上传数据不完整，请重新选择图片') from err
    if len(raw)>8*1024*1024:
        raise ValueError('图片超过 8 MB，请上传较小的图片')
    try:
        with Image.open(io.BytesIO(raw)) as original:
            if original.format not in ('PNG','JPEG','WEBP','GIF','BMP','TIFF'):
                raise ValueError(f'暂不支持 {original.format or "该"} 图片，请另存为 PNG 或 JPG')
            width,height=original.size
            if width*height>40_000_000:
                raise ValueError(f'图片尺寸过大（{width} × {height}），请裁剪后上传')
            original=ImageOps.exif_transpose(original)
            original.thumbnail((192,192),getattr(Image,'Resampling',Image).LANCZOS)
            rgba=original.convert('RGBA')
            image=Image.new('RGB',(192,192),'white')
            image.paste(rgba,((192-rgba.width)//2,(192-rgba.height)//2),rgba)
            for fmt,quality in [('PNG',None),('JPEG',92),('JPEG',82),('JPEG',72),('JPEG',60),('JPEG',48)]:
                buf=io.BytesIO()
                image.save(buf,format=fmt,optimize=True,**({'quality':quality} if quality else {}))
                encoded='data:image/'+fmt.lower()+';base64,'+base64.b64encode(buf.getvalue()).decode()
                if len(encoded)<=13000:break
            else:
                raise ValueError('图片细节太多，请裁掉小程序码周围的内容后再上传')
    except UnidentifiedImageError as err:
        signature=raw[:16]
        if signature[4:8]==b'ftyp':
            raise ValueError('收到 HEIC、AVIF 或视频文件，请另存为 PNG 或 JPG') from err
        if raw.lstrip().startswith((b'<svg',b'<?xml')):
            raise ValueError('收到 SVG 矢量图，请先另存为 PNG 或 JPG') from err
        raise ValueError('文件内容无法识别为图片，请重新下载小程序码') from err
    except Image.DecompressionBombError as err:
        raise ValueError('图片像素过多，请裁剪后上传') from err
    except OSError as err:
        raise ValueError('图片数据损坏或不完整，请重新下载小程序码') from err
    return encoded


def upload_qr(con,circle,src):
    cfg=config(con,circle)
    cfg['qr']=normalize_upload(src)
    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'morning_brief',json.dumps(cfg)))


def save(session,con,circle,body,title=""):
    cfg=config(con,circle)
    when=body.get('time')
    if not isinstance(when,str) or not re.fullmatch(r'(?:0[5-9]|1[01]):[0-5][0-9]',when):
        raise ValueError('请选择 05:00 至 11:59 的发帖时间')
    cfg['time']=when
    city=str(body.get('city') or cfg['city'] or suggested_city(title)).strip()
    if city and not re.fullmatch(r'[㐀-鿿]{2,12}',city):
        raise ValueError('请填写中文城市名')
    cfg['city']=city
    if 'qr' in body:
        cfg['qr']=normalize_upload(body['qr'])
    cfg['actor']=str(body.get('actor') or cfg['actor'] or session.uid or '')
    cfg['enabled']=body.get('enabled') is True
    if cfg['enabled'] or body.get('actor'):
        import actor_preferences
        actor_preferences.require_fixed_publisher(con,circle,session.uid,cfg['actor'])
    if cfg['enabled'] and not cfg['city']:
        raise ValueError('请先填写天气城市')
    if cfg['enabled'] and not cfg['qr']:
        raise ValueError('先上传入圈小程序码，再开启每日早报')
    con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'morning_brief',json.dumps(cfg)))


def render(title,qr,day,city="西安"):
    import websocket

    query=urllib.parse.urlencode({'sharecode':SHARE})
    try:
        with urllib.request.urlopen(SITE+'/api/news?'+query,timeout=12) as res:
            news=json.loads(res.read(128000))
    except (OSError,ValueError) as err:
        raise ValueError('暂时无法读取当天新闻') from err
    items=news.get('items')
    if news.get('date')!=day or not isinstance(items,list) or not items or not all(isinstance(x,str) and x.strip() for x in items):
        raise ValueError('新闻为空或日期不符，未生成卡片')
    payload={'city':weather_city(city),'promo':{'title':title},'content':{'items':items}}
    encoded=base64.b64encode(json.dumps(payload,ensure_ascii=False).encode()).decode()
    url=SITE+'/?'+urllib.parse.urlencode({'sharecode':SHARE,'date':day,'export':1,'cfg':encoded})
    with tempfile.TemporaryDirectory(prefix='huyou-brief-chrome-') as tmp:
        _chrome_err=os.path.join(tmp,'chrome.err')
        proc=subprocess.Popen(['/usr/bin/google-chrome','--headless','--disable-gpu',
            '--no-first-run','--remote-debugging-port=0','--user-data-dir='+tmp,'about:blank'],
            stdout=subprocess.DEVNULL,stderr=open(_chrome_err,'wb'),env={**os.environ,'TZ':'Asia/Shanghai'})
        ws=None
        try:
            until=time.monotonic()+_BRIEF_TIMEOUT
            endpoint=Path(tmp)/'DevToolsActivePort'
            while not endpoint.exists() and proc.poll() is None and time.monotonic()<until:time.sleep(.1)
            port=int(endpoint.read_text().splitlines()[0])
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list',timeout=3) as res:targets=json.load(res)
            ws=websocket.create_connection(next(x['webSocketDebuggerUrl'] for x in targets if x['type']=='page'),timeout=6,suppress_origin=True)
            counter=0
            def send(method,params):
                nonlocal counter
                counter+=1
                ws.send(json.dumps({'id':counter,'method':method,'params':params}))
                while True:
                    resp=json.loads(ws.recv())
                    if resp.get('id')==counter:return resp.get('result') or {}
            send('Page.navigate',{'url':url})
            expr='''(document.readyState==="complete" && typeof cfg!=="undefined" &&
              window.__cfgFromUrl && typeof draw==="function" && document.fonts.status==="loaded"
              && (!cfg.qr || (typeof qrImg!=="undefined" && qrImg && qrImg.complete && qrImg.naturalWidth))
              && document.getElementById("cv")) ? (draw(), document.getElementById("cv").toDataURL("image/png")) : ""'''
            time.sleep(3)
            injected=not qr
            while time.monotonic()<until:
                if not injected:
                    setup=send('Runtime.evaluate',{'expression':
                        'window.__cfgFromUrl && typeof setQr==="function" && '
                        '(cfg.qr='+json.dumps(qr)+', setQr(cfg.qr), true)','returnByValue':True})
                    injected=(setup.get('result') or {}).get('value') is True
                    if not injected:
                        time.sleep(.25)
                        continue
                result=send('Runtime.evaluate',{'expression':expr,'returnByValue':True})
                image=(result.get('result') or {}).get('value')
                if isinstance(image,str) and image.startswith('data:image/png;base64,') and len(image)>5000:
                    return image
                time.sleep(.25)
            raise ValueError('生成器未能输出完整卡片')
        except Exception as err:
            # 把 Chrome 自己的报错带出来，下次失败能直接看到原因
            tail=''
            try:
                with open(_chrome_err,'rb') as f:
                    tail=f.read()[-400:].decode('utf-8','replace').replace('\n',' ').strip()
            except OSError:
                pass
            raise ValueError('早报出图失败，请稍后预览重试'+('（'+tail[:200]+'）' if tail else '')) from err
        finally:
            if ws:ws.close()
            proc.terminate()
            try:proc.wait(timeout=4)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()


def accounts(session,con,circle):
    import actor_preferences
    import anonymous_identity
    # 早报的发帖账号只允许两类：管理员账号、在填充账号页面勾了「长期账号」的账号。
    # 普通填充号有自己发帖/评论的任务，不能拿来发早报。
    protected={str(x) for x in actor_preferences.long_term(con,circle)}
    admin=str(session.uid or '')
    items=[{'id':admin,'name':'管理员账号'}] if admin else []
    try:
        users=anonymous_identity.users(session,circle)
    except (OSError,ValueError):
        users=[]
    items.extend({'id':str(x['userId']),'name':str(x.get('userName') or x['userId'])}
                 for x in users if str(x['userId']) in protected and str(x['userId'])!=admin)
    return {'items':items}



BRIEF_DIR = Path((_data_home() + '/school/brief-images'))


def _cache_file(circle, day):
    """统一放一个文件夹，文件名 = 日期-圈子编号，例如 20261128-removed.png。"""
    return BRIEF_DIR / ('%s-%s.png' % (day.replace('-', ''), circle))


def _cache_read(circle, day):
    path = _cache_file(circle, day)
    try:
        if path.exists() and path.stat().st_size > 5000:
            return path.read_text()
    except OSError:
        pass
    return ''


def _cache_clean(circle, day):
    """只留今天的图，前一天的自动删掉，不占服务器空间。"""
    path = _cache_file(circle, day)
    try:
        for old in path.parent.glob('*-%s.png' % circle):
            if old.name != path.name:
                old.unlink()
    except OSError:
        pass


def _cache_write(circle, day, data):
    path = _cache_file(circle, day)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    except OSError:
        pass


def status(con,circle,title=""):
    cfg=config(con,circle)
    result={'time':cfg['time'],'enabled':cfg['enabled'],'hasQr':bool(cfg['qr']),'city':cfg['city'] or suggested_city(title),'actor':cfg['actor'],'qr':cfg['qr']}
    found=con.execute("SELECT json_extract(detail,'$.result'),json_extract(detail,'$.reason') "
        "FROM events WHERE circle=? AND category='posting' AND json_valid(detail) "
        "AND json_extract(detail,'$.action')='每日早报' ORDER BY id DESC LIMIT 1",(circle,)).fetchone()
    if found:result.update(last=found[0],reason=found[1])
    return result




def tick(session,con,circle,title,now=None):
    import activity
    import errlog
    import proxy_pool
    import anonymous_identity
    import source_images
    import tasks

    now=now or datetime.now(ZONE)
    cfg=config(con,circle)
    if fp.PAUSED and not fp.admin(session,cfg.get('actor')):return {'state':'paused'}
    slot=datetime.fromisoformat(now.date().isoformat()+'T'+cfg['time']).replace(tzinfo=ZONE)
    day=now.date().isoformat()
    # 提前把图准备好：发帖前 40 分钟开始生成并缓存，到点直接用，不现场出图
    if cfg['enabled'] and cfg['qr'] and session.authorized:
        lead=(slot-now).total_seconds()
        if 0<lead<=_BRIEF_PREP_MINUTES*60 and not _cache_read(circle,day):
            try:
                _cache_write(circle,day,render(title,cfg['qr'],day,cfg['city'] or suggested_city(title)))
                _cache_clean(circle,day)
            except Exception:
                pass
    if not (cfg['enabled'] and cfg['qr'] and session.authorized and 0<=(now-slot).total_seconds()<_BRIEF_WINDOW):
        return
    uid=hashlib.sha256(f'morning-brief:{circle}:{day}'.encode()).hexdigest()[:24]
    con.execute('CREATE TABLE IF NOT EXISTS morning_brief_runs(circle TEXT, day TEXT, PRIMARY KEY(circle,day))')
    # 发成功了才占坑；失败不占坑，窗口内还能再来
    if con.execute('SELECT 1 FROM morning_brief_runs WHERE circle=? AND day=?',(circle,day)).fetchone():
        return
    _tries,_last=0,0
    _row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='morning_brief_retry'",(circle,)).fetchone()
    if _row:
        try:
            _st=json.loads(_row[0])
            if _st.get('day')==day:_tries,_last=int(_st.get('tries') or 0),int(_st.get('last') or 0)
        except (ValueError,TypeError):pass
    if _tries>=_BRIEF_MAX_TRIES:return
    if _last and int(time.time())-_last<_BRIEF_RETRY_GAP:return
    con.commit()
    outcome='失败'
    why=''
    feed=''
    try:
        import actor_preferences
        actor=actor_preferences.require_fixed_publisher(con,circle,session.uid,cfg['actor'])
        if actor!=str(session.uid):
            users=anonymous_identity.users(session,circle)
            if actor not in {str(u['userId']) for u in users} or actor in tasks.muted_actors(con,circle):
                raise ValueError('所选长期账号当前不可用')
        board_cfg=tasks.default_task(session,con,circle,actor,'normal')
        boards=[str(x) for x in board_cfg.get('boards',[])]
        board=boards[0] if boards else None
        if not board:raise ValueError('没有可用的普通发帖版块')
        con.commit()
        proxy=None
        data=_cache_read(circle,day)
        if not data:
            try:
                data=render(title,cfg['qr'],day,cfg['city'] or suggested_city(title))
            except ValueError:
                # 冷启动容易超时，隔 2 秒再来一次；仍失败才记失败
                time.sleep(2)
                data=render(title,cfg['qr'],day,cfg['city'] or suggested_city(title))
            _cache_write(circle,day,data)
        if datetime.now(ZONE).date().isoformat()!=day:raise ValueError('日期已变化，未发布')
        fresh=config(con,circle)
        if fresh!=cfg:raise ValueError('早报配置已变化，本轮未发布')
        raw=base64.b64decode(data.split(',',1)[1],validate=True)
        with Image.open(io.BytesIO(raw)) as im:width,height=im.size
        pic=source_images.upload_bytes(session,raw,width,height,proxy=proxy)
        params={'circle_id':circle,'board_id':board,'content':day+' 每日早报',
                'user_id':session.uid,'tid':uid,'decoration':'','statement_code':0,
                'dynamic_pic':json.dumps([pic])}
        if str(actor)==str(session.uid):
            path='/v7/feeds/dynamic'
        else:
            path='/circle/bump/feeds/dynamic/v20'
            params['bump_user_id']=actor
        # Persist the per-day claim before transmission, including across a worker restart.
        claimed=con.execute('INSERT OR IGNORE INTO morning_brief_runs VALUES(?,?)',(circle,day)).rowcount
        con.commit()
        if not claimed:
            return
        outcome='平台未确认发布'
        kwargs={'proxy':proxy} if proxy else {}
        result=session.core(path,params,post=True,**kwargs)
        payload=result.get('data') if isinstance(result,dict) else None
        if not isinstance(result,dict) or not isinstance(payload,dict):
            why='发帖回包格式无效，发布结果待核对'
        else:
            feed=str(payload.get('newFeedId') or '')
            if result.get('status')==100000 and feed:
                outcome='已发送'
            else:
                reason=proxy_pool.safe_error(result.get('desc') or '')
                why='平台返回 %s%s'%(proxy_pool.safe_error(result.get('status')),('：'+reason) if reason else '')
    except Exception as err:
        safe=proxy_pool.safe_error(err)
        errlog.note('每日早报'+('提交前失败' if outcome=='失败' else '提交结果待核查'),
                    'circle='+str(circle),message=safe)
        why=('发布失败' if outcome=='失败' else '发布结果待核对')+'：'+type(err).__name__+('：'+safe if safe else '')
    detail={'action':'每日早报','actor_id':cfg['actor'],'result':outcome,'reason':why,'feed_id':feed,'content':day+' 每日早报'}
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle,'posting',int(time.time()),json.dumps(detail,ensure_ascii=False)))
    if outcome=='失败':
        con.execute('INSERT OR REPLACE INTO settings VALUES(?,?,?)',(circle,'morning_brief_retry',
            json.dumps({'day':day,'tries':_tries+1,'last':int(time.time())})))
    con.commit()

_previews={}
_preview_lock=threading.Lock()

def preview(con,circle,title,body):
    cfg=config(con,circle)
    qr=normalize_upload(body['qr']) if 'qr' in body else cfg['qr']
    city=str(body.get('city') or cfg['city'] or suggested_city(title)).strip()
    if not re.fullmatch(r'[㐀-鿿]{2,12}',city):
        raise ValueError('请先填写天气城市')
    day=datetime.now(ZONE).date().isoformat()
    key=hashlib.sha256(json.dumps([circle,day,title,city,qr],ensure_ascii=False).encode()).hexdigest()
    db_path=next((path for _,name,path in con.execute('PRAGMA database_list') if name=='main'), '')
    cache=Path(db_path).with_name('morning-brief-preview.json') if db_path else None
    with _preview_lock:
        for job_id, existing in list(_previews.items()):
            if not existing['busy'] and (existing['date']!=day or existing.get('error')):
                del _previews[job_id]
        for existing in _previews.values():
            if existing['key']==key:
                return {'id':existing['id'],'date':day,'image':existing.get('image')}
        if cache:
            try:
                saved=json.loads(cache.read_text())
                if saved.get('key')==key and isinstance(saved.get('image'),str):
                    return {'date':day,'image':saved['image']}
            except (OSError,ValueError):
                pass
        if any(existing['busy'] for existing in _previews.values()):
            raise ValueError('正在生成早报，请稍后再试')
        job={'id':secrets.token_hex(8),'key':key,'date':day,'busy':True}
        _previews.clear()
        _previews[job['id']]=job

    def work():
        try:
            image=render(title,qr,day,city)
            if cache:
                try:
                    with tempfile.NamedTemporaryFile(mode='w',dir=cache.parent,delete=False) as f:
                        tmp=Path(f.name)
                        try:
                            json.dump({'key':key,'image':image},f)
                            f.close()
                            tmp.replace(cache)
                        finally:
                            tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            job['image']=image
        except Exception as err:
            job['error']=str(err) if isinstance(err,ValueError) else '早报预览生成失败'
        finally:
            job['busy']=False
    threading.Thread(target=work,daemon=True).start()
    return {'id':job['id']}

def preview_status(body):
    job=_previews.get(body.get('id'))
    if not job:
        raise ValueError('预览已失效，请重新生成')
    if job.get('error'):
        raise ValueError(job['error'])
    return {'date':job['date'],'image':job.get('image')}

UI = '\n(() => {\n const token=__BRIEF_TOKEN__, title=__BRIEF_TITLE__;\n const api=async body=>{\n  const res=await fetch(\'/api/morning-brief\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\',\'X-Api-Key\':token},body:JSON.stringify(body)});\n  if(res.status===413)throw Error(\'小程序码图片过大，请选择 8 MB 以内的图片\');\n  let data;\n  try{data=await res.json();}catch{\n   throw Error(res.status===401||res.status===403?\'登录状态已失效，请刷新后台后重试\':\'服务器暂时无法处理早报请求，请稍后重试\');\n  }\n  if(!res.ok)throw Error(data.error||\'每日早报暂不可用\');\n  return data;\n };\n function qrData(file){\n  if(file.size>8*1024*1024)return Promise.reject(Error(\'图片超过 8 MB，请上传小程序码原图\'));\n  return new Promise((resolve,reject)=>{\n   const reader=new FileReader();\n   reader.onload=()=>resolve(reader.result);\n   reader.onerror=()=>reject(Error(\'浏览器未能上传这个文件，请重新选择\'));\n   reader.readAsDataURL(file);\n  });\n }\n function mount(){\n  const target=document.querySelector(\'main [data-brief-slot]\');\n  if(!target||target.querySelector(\'[data-morning-brief]\'))return;\n  const box=document.createElement(\'section\');\n  box.className=\'card posting-controls\';\n  box.setAttribute(\'data-morning-brief\',\'\');\n  box.innerHTML=\'<div class="posting-card-heading"><div class="posting-caption">每日早报</div><label class="switch-label"><input type="checkbox" data-brief-enabled disabled>启用</label></div><div class="brief-layout"><div class="brief-fields"><label>发帖时间<input type="time" min="05:00" max="11:59" value="08:30" data-brief-time></label><label>发帖账号<select data-brief-actor></select></label><label class="brief-city">天气城市<input type="text" maxlength="12" data-brief-city></label></div><div class="brief-qr-column"><button type="button" class="brief-qr-square" aria-label="查看入圈小程序码大图" data-brief-zoom disabled><img alt="入圈小程序码" data-brief-thumb hidden></button><button type="button" class="secondary" data-brief-upload>上传小程序码</button><input type="file" accept="image/*,.heic,.heif,.avif,.svg" data-brief-qr hidden></div></div><div class="brief-actions"><span role="status" data-brief-status style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px"></span><button type="button" data-brief-save>保存</button><button type="button" class="secondary" data-brief-preview>生成预览</button></div>\';\n  target.replaceWith(box);\n  const el=x=>box.querySelector(\'[data-brief-\'+x+\']\');\n  let hasQr=false,qr=null,loaded=false;\n  function dirty(){el(\'save\').textContent=\'保存\';el(\'save\').disabled=!loaded;}\n  function setThumb(src){\n   const img=el(\'thumb\');el(\'zoom\').disabled=!src;\n   if(src){img.src=src;img.hidden=false;}else{img.removeAttribute(\'src\');img.hidden=true;}\n  }\n  function show(data){\n   hasQr=data.hasQr;qr=null;loaded=true;\n   el(\'time\').value=data.time;el(\'city\').value=data.city||\'\';\n   el(\'enabled\').checked=data.enabled;\n   if(data.actor&&[...el(\'actor\').options].some(x=>x.value===data.actor))el(\'actor\').value=data.actor;\n   el(\'enabled\').disabled=!hasQr;\n   setThumb(data.qr);\n   el(\'save\').textContent=\'已保存\';el(\'save\').disabled=true;\n   el(\'status\').textContent=data.reason||\'\';\n  }\n  for(const key of [\'time\',\'city\',\'actor\',\'enabled\'])el(key).addEventListener(\'input\',dirty);\n  el(\'save\').disabled=el(\'preview\').disabled=el(\'upload\').disabled=true;\n  Promise.all([api({action:\'status\'}),api({action:\'accounts\'})]).then(([data,actors])=>{\n   for(const actor of actors.items){const opt=document.createElement(\'option\');opt.value=actor.id;opt.textContent=actor.name;el(\'actor\').append(opt);}\n   show(data);el(\'preview\').disabled=el(\'upload\').disabled=false;\n  }).catch(err=>el(\'status\').textContent=err.message);\n  el(\'upload\').onclick=()=>el(\'qr\').click();\n  function openImage(src,label,isQr=false){\n   const dlg=document.createElement(\'dialog\');\n   dlg.className=\'brief-preview-dialog\'+(isQr?\' brief-qr-dialog\':\'\');\n   dlg.innerHTML=\'<header><strong></strong><button type="button" class="secondary" aria-label="关闭">×</button></header><img>\';\n   dlg.querySelector(\'strong\').textContent=label;\n   const img=dlg.querySelector(\'img\');img.src=src;img.alt=label;\n   dlg.querySelector(\'button\').onclick=()=>dlg.close();\n   dlg.addEventListener(\'close\',()=>dlg.remove(),{once:true});\n   document.body.append(dlg);dlg.showModal();\n  }\n  el(\'zoom\').onclick=()=>{\n   const img=el(\'thumb\');\n   if(!img.hidden&&img.naturalWidth)openImage(img.src,\'入圈小程序码\',true);\n  };\n  el(\'qr\').addEventListener(\'change\',async()=>{\n   const input=el(\'qr\'),file=input.files[0];\n   if(!file)return;\n   el(\'upload\').disabled=el(\'save\').disabled=el(\'preview\').disabled=true;\n   try{\n    qr=await qrData(file);\n    setThumb(qr);dirty();\n    el(\'enabled\').disabled=false;\n    el(\'status\').textContent=\'\';\n   }catch(err){el(\'status\').textContent=err.message;dirty();}\n   finally{input.value=\'\';el(\'upload\').disabled=el(\'preview\').disabled=false;}\n  });\n  el(\'save\').onclick=async()=>{\n   el(\'save\').disabled=true;el(\'upload\').disabled=true;\n   try{\n    const data=await api({action:\'save\',time:el(\'time\').value,city:el(\'city\').value,\n      actor:el(\'actor\').value,enabled:el(\'enabled\').checked,...(qr?{qr}:{})});\n    show(data);\n   }catch(err){el(\'status\').textContent=err.message;dirty();}\n   finally{el(\'upload\').disabled=false;}\n  };\n  el(\'preview\').onclick=async()=>{\n   el(\'preview\').disabled=true;el(\'status\').textContent=\'正在生成今天的早报…\';\n   try{\n    const job=await api({action:\'preview\',city:el(\'city\').value,...(qr?{qr}:{})});\n    if(job.image){\n     if(box.isConnected)openImage(job.image,\'每日早报预览\');\n     el(\'status\').textContent=\'\';\n     return;\n    }\n    for(let i=0;i<30&&box.isConnected;i++){\n     await new Promise(r=>setTimeout(r,1000));\n     const data=await api({action:\'preview_status\',id:job.id});\n     if(data.image){\n      openImage(data.image,\'每日早报预览\');\n      el(\'status\').textContent=\'\';\n      return;\n     }\n    }\n    if(box.isConnected)throw Error(\'预览超时，请稍后再试\');\n   }catch(err){el(\'status\').textContent=err.message;}\n   finally{el(\'preview\').disabled=false;}\n  };\n }\n new MutationObserver(mount).observe(document.body,{childList:true,subtree:true});\n mount();\n})();\n'
