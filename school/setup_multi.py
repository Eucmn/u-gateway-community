import html,json


def box(title,body):
 return '<section style="margin:20px 0;padding:18px;background:#f8f9f4;border-radius:12px"><h2>'+title+'</h2>'+body+'</section>'


def connection_guide(missing,bound):
 # The server passes an allowlist of field names, never configuration values.
 labels={'HUYOU_APP_ID':'应用 ID','HUYOU_CLIENT_ID':'客户端 ID','HUYOU_CLIENT_SECRET':'客户端密钥'}
 rows=''.join(f'<li><span>{labels[key]}</span><code>{key}</code></li>' for key in missing)
 intro=('已绑定的圈子会保留。补齐配置后即可继续使用。' if bound else
        '补齐应用配置后，就可以用狐友管理员账号扫码绑定圈子。')
 return f"""
<div class="guide" data-client-guide>
  <header><span class="brand">狐友单校管理</span><span class="badge">待配置</span></header>
  <h1>补全狐友应用配置</h1>
  <p>{intro}</p>
  <section class="fields"><h2>还缺 {len(missing)} 项</h2><ul>{rows}</ul></section>
  <p>请部署者使用同一套已获授权的应用参数。没有这些参数时，可以先进入后台查看。</p>
  <details><summary>用 Python 启动</summary>
    <p>在运行 <code>run.py</code> 的终端或服务环境中设置上面列出的环境变量，再用原来的命令和数据目录重启。直接运行 Python 不会读取 <code>.env</code> 文件。</p>
  </details>
  <details><summary>用 Docker Compose 部署</summary>
    <p>在 <code>compose.yaml</code> 同目录的 <code>.env</code> 文件中补齐缺项，每行写一项 <code>变量名=值</code>，保留其他设置。在该目录执行下面的命令重新创建容器。</p>
    <code class="command">docker compose up -d --force-recreate school</code>
  </details>
  <p class="note">无需填写狐友密码或 Cookie。请勿将密钥发送到聊天或提交到 GitHub。</p>
  <div class="guide-actions">
    <button id="recheck">重新检查配置</button>
    <button class="secondary" id="copy-guide">复制给部署助手</button>
  </div>
  <textarea id="manual-copy" readonly hidden rows="5" aria-label="可手动复制的部署说明"></textarea>
  <p class="note">重新检查只读取本机设置，不会请求二维码。</p>
</div>"""


def binding_steps(name,state,password):
 qr=('<p>已授权</p>' if state['qr'] else
     '<p>点击生成二维码，用自己的狐友管理员账号扫码，在手机上确认后再检查授权。</p>'
     '<button id="qr">生成二维码</button><div><img id="qrimg" style="width:min(100%,240px);height:auto;margin:18px 0 8px" hidden></div>'
     '<button id="confirm-scan" hidden>我已扫码，检查授权</button>')
 if state['circle']:
  circles='<p>已绑定</p>'
 else:
  circles=(('' if state['qr'] else '<p id="before-scan">先完成账号授权</p>')+
           ('<div id="choose">' if state['qr'] else '<div id="choose" hidden>')+
           '<select id="circles" aria-label="选择管理的圈子" style="width:100%;padding:10px" hidden></select>'
           '<button id="bind" hidden>绑定所选圈子</button><button id="refresh">刷新管理圈子</button></div>')
 switch='<button id="switch"'+('' if state['qr'] else ' hidden')+'>更换扫码账号</button>'
 return ('<h1>'+html.escape(name)+'</h1>'
       '<p>扫码后只能选择当前账号有管理权限的圈子。绑定后可进入后台，模型可稍后配置。</p>'+
       box('本地账号',password)+box('狐友管理员授权','<div id="auth-view">'+qr+'</div>')+
       box('选择管理的圈子',circles)+
       ('<button id="enter">进入后台</button>' if state['circle'] else '')+switch)


def page(token,name,state):
 password='<p>已设置</p>' if state['password'] else '<input id="old" type="password" autocomplete="current-password" placeholder="原密码"><input id="new" type="password" autocomplete="new-password" placeholder="新密码（至少8位）"><button id="pwd">保存新密码</button>'
 if state['missing']:
  steps=connection_guide(state['missing'],state['circle'])
  if not state['password']:
   steps=box('本地账号',password)+steps
 else:
  steps=binding_steps(name,state,password)
 body=('<main class="card wide" data-local-onboarding>'+steps+
       '<p id="error" class="error" role="status" aria-live="polite"></p>'+
       '<footer><a href="/">'+('先进入后台' if state['missing'] and not state['circle'] else '返回管理页')+
       '</a><button class="secondary" id="out">退出登录</button></footer></main>')
 script='const KEY='+json.dumps(token)+';'+"""
async function call(path,data){let r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Api-Key':KEY},body:JSON.stringify(data||{})});let v=await r.json();if(!r.ok||v.error)throw Error(v.error||'操作失败');return v}
const statusBox=document.getElementById('error');
function bind(id,fn){
 const x=document.getElementById(id);
 if(x)x.onclick=async()=>{
   if(x.disabled)return;
   x.disabled=true;
   statusBox.textContent='';
   try{await fn()}catch(e){statusBox.textContent=e.message}finally{x.disabled=false}
 }
}
bind('pwd',async()=>{await call('/api/school-password',{old:document.getElementById('old').value,new_password:document.getElementById('new').value});location.reload()});
bind('recheck',()=>location.reload());
bind('copy-guide',async()=>{
 const fields=Array.from(document.querySelectorAll('.fields li code'),el=>el.textContent).join('、');
 const text='请在我的狐友单校部署中协助补齐 '+fields+'。只使用我已获授权的同一套应用配置，保留已有配置和数据。Python 请检查服务进程环境变量，Docker Compose 请检查项目 .env 并在补齐后重新创建 school 容器。若缺少参数，请告诉我在哪里私下填写。不要读取或回显密钥内容到聊天，不要提交到 GitHub。完成后只检查本地绑定页，不请求狐友接口。';
 const area=document.getElementById('manual-copy');
 try{
   await navigator.clipboard.writeText(text);
   area.hidden=true;
   statusBox.textContent='已复制部署说明，不含任何配置值。';
 }catch{
   area.value=text;area.hidden=false;area.select();
   statusBox.textContent='浏览器未允许自动复制，请手动复制上面的说明。';
 }
});
const generate=document.getElementById('qr'),check=document.getElementById('confirm-scan'),image=document.getElementById('qrimg');
let deadline;
function resetQR(){
 clearTimeout(deadline);
 image.hidden=check.hidden=true;
 image.removeAttribute('src');
 generate.hidden=false;
}
bind('qr',async()=>{
 const r=await call('/api/auth',{action:'create'});
 if(r.state!=='waiting'||!r.image)throw Error('未生成二维码。');
 image.src=r.image;
 image.alt='使用狐友管理员账号扫码授权';
 image.hidden=check.hidden=false;
 generate.hidden=true;
 statusBox.textContent='请在手机上确认后点击检查授权。';
 deadline=setTimeout(()=>{resetQR();statusBox.textContent='二维码已过期，请手动重新生成。'},1000*r.remaining);
});
bind('confirm-scan',async()=>{
 generate.disabled=true;
 try{
   const result=await call('/api/auth',{action:'poll'});
   if(result.state==='authorized'){
     clearTimeout(deadline);
     if(!choose){location.replace('/');return}
     document.getElementById('auth-view').textContent='已授权';
     document.getElementById('switch').hidden=false;
     document.getElementById('before-scan').remove();
     choose.hidden=false;
     showCircles(result);
     if(!circles.hidden)circles.focus();
     return;
   }
   if(result.state!=='waiting')resetQR();
   statusBox.textContent=result.message||(result.state==='waiting'?'尚未确认，请在手机上确认。':'二维码已过期，请重新生成。');
 }catch(e){resetQR();throw e}finally{generate.disabled=false}
});
const choose=document.getElementById('choose'),circles=document.getElementById('circles'),button=document.getElementById('bind');
function showCircles(result){
 circles.replaceChildren();
 circles.hidden=button.hidden=true;
 for(const entry of result.items)circles.add(new Option(entry.name,entry.id));
 if(circles.length){
    circles.hidden=button.hidden=false;
    statusBox.textContent='请在 1 分钟内确认要绑定的圈子，超时可手动刷新。';
 }else statusBox.textContent=result.refresh_required?'请点击刷新管理圈子。':'当前账号没有可管理的圈子。';
}
async function loadCircles(refresh){
 circles.hidden=button.hidden=true;
 showCircles(await call('/api/circles',{refresh}));
}
if(choose&&!choose.hidden)loadCircles(false).catch(e=>statusBox.textContent=e.message);
bind('refresh',()=>loadCircles(true));
bind('bind',async()=>{
 if(!circles.value||!confirm('确定绑定所选圈子？绑定后无法在网页自行更换。'))return;
 await call('/api/bind-circle',{circle_id:circles.value});
 location.replace('/');
});
bind('switch',async()=>{await call('/api/auth',{action:'logout'});location.reload()});
bind('enter',async()=>{location.href='/'});bind('out',async()=>{await call('/api/school-logout',{});location.href='/'});
"""
 return """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>狐友 · 绑定管理圈子</title>
<style>
body{background:#f6f7f1;font:15px/1.6 system-ui,"Microsoft YaHei",sans-serif;color:#293126;margin:0;padding:clamp(14px,4vh,32px) 14px}
.card{max-width:596px;margin:auto;background:white;padding:clamp(18px,4vw,32px);border-radius:18px;border:1px solid #e1e6dc}
h1{font-size:22px}h2{font-size:16px;margin:0 0 12px}[hidden]{display:none!important}
button{font:inherit;font-size:14px;font-weight:600;color:#263227;background:#ffdf59;border:0;border-radius:9px;padding:10px 16px;margin:8px 8px 0 0;cursor:pointer}
button:hover{filter:brightness(.97)}button:disabled{opacity:.6;cursor:progress}button.secondary{background:#eff2e9}
input,textarea{box-sizing:border-box;display:block;width:100%;padding:12px;margin:8px 0;border:1px solid #d7ded0;border-radius:9px}
textarea{resize:vertical;font:inherit;font-size:14px}.error{color:#465739}.error:empty{display:none}
footer,.guide header,.fields li{display:flex;align-items:center;justify-content:space-between;gap:8px}
footer{border-top:1px solid #e7ebe1;padding-top:14px;margin-top:22px}footer button{margin:0;padding:7px 12px;font-weight:500}
a{color:#3a5a42;text-underline-offset:4px;font-size:14px}
.brand{font-weight:650;color:#456344}.badge{background:#fff4ca;color:#735612;font-size:13px;padding:3px 10px;border-radius:12px}
.guide h1{font-size:24px;line-height:1.3;margin:20px 0 10px}.guide p{margin:8px 0 14px;color:#4c5c4c}
.fields{background:#f5f7f1;border:1px solid #e3e9dc;border-radius:12px;padding:14px 18px 6px;margin:18px 0}
.fields h2{margin:0 0 5px}.fields ul{margin:0;padding:0}.fields li{padding:9px 0;flex-wrap:wrap;font-size:14px}
.fields li+li{border-top:1px solid #e0e7d9}.guide code{font:13px/1.6 ui-monospace,Consolas,monospace;overflow-wrap:anywhere;color:#405939}
.guide details{border-top:1px solid #e8ece4}.guide details:last-of-type{border-bottom:1px solid #e8ece4}
.guide summary{color:#345436;font-size:14px;font-weight:600;padding:12px 0;cursor:pointer}
.guide details p{margin:0 0 12px;font-size:14px}.guide p.note{color:#617060;font-size:13px;margin:12px 0 0}
.command{display:block;background:#f5f7f1;padding:10px 12px;border-radius:8px;margin-bottom:12px}
.guide-actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:20px}.guide-actions button{margin:0}
@media(max-width:480px){.fields{padding:12px 14px 5px}.fields li{align-items:flex-start;flex-direction:column;gap:1px}.guide-actions button{flex:1;padding:11px 5px}.guide h1{font-size:22px}}
</style>"""+body+'<script>'+script+'</script></html>'
