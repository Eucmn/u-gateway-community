"""Official web multipart image upload; public-CDN downloads never carry login cookies."""
import urllib.request,urllib.parse,json,time,secrets,hashlib
import channel_images

class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):raise ValueError('图片地址发生跳转')

def upload_bytes(session,raw,width,height,mime='image/png',proxy=None):
 if not raw or len(raw)>8*1024*1024 or not 0<int(width)<=20000 or not 0<int(height)<=20000:raise ValueError('图片尺寸或大小无效')
 params={'file_type':'pic','file_metas':json.dumps([{'w':int(width),'h':int(height)}],separators=(',',':'))}
 stamp=str(int(time.time()*1000));nonce=(hex(int(stamp))[2:]+secrets.token_hex(16))[:32]
 params.update(flyer=stamp,appid=__import__('os').environ['HUYOU_APP_ID'],app_key_vs='6.24.0')
 parts=[f'{k}={v}' for k,v in params.items()]+['s-nonce='+nonce,'S-VS=6.24.0']
 params['sig']=hashlib.md5((''.join(sorted(parts))+__import__('os').environ['HUYOU_CLIENT_SECRET']).encode()).hexdigest()
 boundary='----huyou'+secrets.token_hex(16);chunks=[]
 for k,v in params.items():chunks.append(('--'+boundary+'\r\nContent-Disposition: form-data; name="'+k+'"\r\n\r\n'+str(v)+'\r\n').encode())
 chunks.extend([('--'+boundary+'\r\nContent-Disposition: form-data; name="file"; filename="image.png"\r\nContent-Type: '+mime+'\r\n\r\n').encode(),raw,('\r\n--'+boundary+'--\r\n').encode()])
 cv=session.cookies();headers={'Content-Type':'multipart/form-data; boundary='+boundary,'User-Agent':'Mozilla/5.0','Referer':'https://hy.sns.sohu.com/','Origin':'https://hy.sns.sohu.com','S-PID':session.uid,'S-PPID':cv.get('pchypp',''),'S-VS':'6.24.0','S-CID':cv.get('gidinf',''),'gid':cv.get('gidinf',''),'token':cv.get('pchytk',''),'P-APPID':__import__('os').environ['HUYOU_CLIENT_ID'],'appid':__import__('os').environ['HUYOU_APP_ID'],'s-nonce':nonce,'flyer':stamp}
 req=urllib.request.Request('https://cs-ol.sns.sohu.com/v5/upload/uploadFromFeed',data=b''.join(chunks),headers=headers)
 opener=session.opener
 if proxy:
  opener=urllib.request.build_opener(
   urllib.request.ProxyHandler({'http':proxy,'https':proxy}),
   urllib.request.HTTPCookieProcessor(session.jar))
 with opener.open(req,timeout=30) as response:result=json.loads(response.read(1000000))
 keys=(result.get('data') or {}).get('keys') or []
 if result.get('status')!=100000 or len(keys)!=1:raise ValueError('图片上传失败')
 key=str(keys[0]).rsplit('/',1)[-1]
 if not key or '/' in key or '\\' in key:raise ValueError('上传结果无效')
 return {'p':key,'w':int(width),'h':int(height),'f':'1'}

def upload_source(session,pic,proxy=None):
 # Channel images are already downloaded to Huyou-local media. Never depend on
 # the original Tencent URL at send time: it may have expired or need cookies.
 local=channel_images.read_local(pic)
 if local:
  width,height=channel_images.dimensions(pic)
  return upload_bytes(session,local,width,height,channel_images.mime_of(pic),proxy=proxy)
 from hot_topics import image_url
 url=image_url(pic.get('url'))
 if not url:raise ValueError('图片来源无效')
 with urllib.request.build_opener(NoRedirect()).open(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=20) as response:
  mime=response.headers.get_content_type();raw=response.read(8*1024*1024+1)
 if mime not in {'image/jpeg','image/png','image/webp','image/gif'}:raise ValueError('图片格式不支持')
 return upload_bytes(session,raw,pic.get('width'),pic.get('height'),mime,proxy=proxy)
