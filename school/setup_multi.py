import html,json


def box(title,body):
 return '<section style="margin:20px 0;padding:18px;background:#f8f9f4;border-radius:12px"><h2>'+title+'</h2>'+body+'</section>'


CLIENT_LABELS={
 'HUYOU_APP_ID':('应用 ID','App ID'),
 'HUYOU_CLIENT_ID':('客户端 ID','Client ID'),
 'HUYOU_CLIENT_SECRET':('客户端密钥','Client Secret'),
}


def deployment_instructions(missing):
 # Use only names from the fixed schema. Never include page content or local values.
 fields='\n'.join(f'- {key} ← {CLIENT_LABELS[key][0]}（{CLIENT_LABELS[key][1]}）' for key in missing)
 return f"""请帮我补全 U Gateway 狐友单校版的应用配置。绑定页上次检查时缺少以下项目。
{fields}

1. 先确认当前项目目录和启动方式，仅复核上面列出的缺项。只用本实例原有的私有配置（原部署的 .env、服务环境），或我明确授权使用的同一应用接入资料、密钥管理器条目。不要扫描其他项目，不要覆盖已有值。
2. 如果缺少授权来源或字段对应不明确，请停下并告诉我还缺哪一项、应找哪位应用管理员确认、如何在部署机私下填写。若我只有圈主账号，可提示我在狐友 App 的「我 → 设置 → 意见反馈」确认是否支持自部署接入。不要自行联系任何人，不要猜值、生成占位符、提取网页或安装包中的参数，也不要索取密码、Cookie 或让我把密钥发到聊天里。
3. 若来源明确，请在部署机内完成配置。Python 直接启动时，把缺项注入运行 run.py 的进程环境，不会自动读取 .env。由服务管理器启动时，沿用原有私有配置。Docker Compose 使用 compose.yaml 旁的私有 .env，每行写一个变量名=值，注意同名环境变量的优先级。保留其他设置、数据目录、卷和任务开关。不要打印配置值、完整环境或日志，不要把密钥写进源码、命令历史、镜像或 Git。
4. 全部补齐、确认能短暂中断且自动任务已关闭后，按原方式重启。Compose 在原项目目录执行 docker compose up -d --force-recreate school。若不满足重启条件，保留现状并告诉我。只在本地绑定页点「重新检查配置」，报告仍缺哪些项或已填齐。不要调用狐友接口、生成二维码、扫码、发帖或启用自动任务。填齐不代表已通过狐友验证。"""


def connection_guide(missing,bound):
 rows=''.join(f'<li><span>{CLIENT_LABELS[key][0]} <small>{CLIENT_LABELS[key][1]}</small></span><code>{key}</code></li>' for key in missing)
 env_lines='\n'.join(f'{key}=' for key in missing)
 ps_lines='\n'.join(f"$env:{key} = Read-Host -MaskInput '{CLIENT_LABELS[key][0]}'" for key in missing)
 bash_lines='\n'.join(f"IFS= read -rs -p '{CLIENT_LABELS[key][0]} ' {key} && export {key}" for key in missing)
 intro=('已绑定的圈子会保留。请使用原应用的接入资料补齐缺项。' if bound else
        '先配置应用，再由圈主用自己的狐友管理员账号扫码。')
 return f"""
<div class="guide" data-client-guide>
  <header><span class="brand">狐友单校管理</span><span class="badge">待配置</span></header>
  <h1>补全狐友应用配置</h1>
  <p>{intro}</p>
  <section class="fields"><h2>还缺 {len(missing)} 项</h2><ul>{rows}</ul></section>
  <h2>参数从哪里来？</h2>
  <p>首次部署，请向提供应用接入权限的管理员确认以上字段。迁移或重装时，请从原实例的私有 <code>.env</code>、服务环境或密钥管理器恢复。仅凭圈主账号无法自动获取这些参数。</p>
  <details><summary>只有狐友管理员账号怎么办？</summary>
    <p>目前没有查到公开的自助领取入口。可在狐友 App 的「我 → 设置 → 意见反馈」询问是否支持自部署工具扫码并查询本人管理的圈子。反馈不保证获得授权。</p>
    <p>没有接入资料也能先浏览后台，暂时无法扫码绑定。<a href="https://apps.apple.com/cn/app/id1354304906" target="_blank" rel="noopener noreferrer">查看狐友公布的联系方式</a></p>
  </details>
  <details><summary>Python 启动时怎么填？</summary>
    <p>在部署机器上打开原来的启动终端。按系统选择一组命令，逐行执行，每次按提示私下输入对应值。输入内容不会显示。</p>
    <strong>Windows · PowerShell 7.1 及以上</strong>
    <pre class="command"><code>{html.escape(ps_lines,quote=False)}</code></pre>
    <strong>Linux 或 macOS · Bash</strong>
    <pre class="command"><code>{html.escape(bash_lines,quote=False)}</code></pre>
    <p>在同一终端用原命令和数据目录重新启动 <code>run.py</code>。以上设置只在当前终端及其启动的进程生效。若由系统服务启动，请填在该服务的私有环境配置中。直接启动 Python 不会加载 <code>.env</code>。</p>
  </details>
  <details><summary>Docker Compose 部署时怎么填？</summary>
    <p>在 <code>compose.yaml</code> 同目录打开或新建私有 <code>.env</code> 文件。将对应值填在等号右侧，已有同名空行就原地补齐。保留其他设置，不要修改 <code>.env.example</code>。</p>
    <pre class="command"><code>{env_lines}</code></pre>
    <p>若值含 <code>$</code> 等特殊字符，请按 <a href="https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/#env-file-syntax" target="_blank" rel="noopener noreferrer">Compose 文件语法</a>填写。先确认终端没有同名变量覆盖这些值。保存后在原目录重新创建容器，保留数据卷。</p>
    <code class="command">docker compose up -d --force-recreate school</code>
  </details>
  <p class="note">复制的指令包含缺项名称和填写步骤，不含配置值。请勿把密钥发给 AI 或提交到 GitHub。</p>
  <div class="guide-actions">
    <button id="copy-guide">复制给智能体 AI</button>
    <button class="secondary" id="recheck">重新检查配置</button>
  </div>
  <textarea id="manual-copy" readonly hidden rows="8" aria-label="可手动复制的部署说明">{html.escape(deployment_instructions(missing))}</textarea>
  <p class="note">重启后点「重新检查配置」。只检查本机是否填齐，不会请求二维码。</p>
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
 const area=document.getElementById('manual-copy');
 try{
   await navigator.clipboard.writeText(area.defaultValue);
   area.hidden=true;
   statusBox.textContent='已复制。请粘贴给能操作这台部署机器的智能体。';
 }catch{
   area.value=area.defaultValue;area.hidden=false;area.select();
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
.fields small{font-size:12px;color:#687861;margin-left:4px}
.fields li+li{border-top:1px solid #e0e7d9}.guide code{font:13px/1.6 ui-monospace,Consolas,monospace;overflow-wrap:anywhere;color:#405939}
.guide details{border-top:1px solid #e8ece4}.guide details:last-of-type{border-bottom:1px solid #e8ece4}
.guide summary{color:#345436;font-size:14px;font-weight:600;padding:12px 0;cursor:pointer}
.guide details p{margin:0 0 12px;font-size:14px}.guide p.note{color:#617060;font-size:13px;margin:12px 0 0}
.guide details strong{font-size:13px}.command{display:block;background:#f5f7f1;padding:10px 12px;border-radius:8px;margin:5px 0 12px;white-space:pre-wrap;overflow-wrap:anywhere}
.guide-actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:20px}.guide-actions button{margin:0}
@media(max-width:480px){.fields{padding:12px 14px 5px}.fields li{align-items:flex-start;flex-direction:column;gap:1px}.guide-actions button{flex:1;padding:11px 5px}.guide h1{font-size:22px}}
</style>"""+body+'<script>'+script+'</script></html>'
