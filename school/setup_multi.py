import html,json
def page(token,name,state):
 esc=html.escape
 def box(title,body):return '<section style="margin:20px 0;padding:18px;background:#f8f9f4;border-radius:12px"><h2>'+title+'</h2>'+body+'</section>'
 password='<p>已设置</p>' if state['password'] else '<input id="old" type="password" placeholder="原密码"><input id="new" type="password" placeholder="新密码（至少8位）"><button id="pwd">保存新密码</button>'
 qr=('<p>已授权</p>' if state['qr'] else
     '<p role="status">本次部署还未接通狐友，暂时无法生成二维码。圈主无需另行申请或填写任何密钥。</p>' if not state['ready'] else
     '<p>点击生成二维码，用自己的狐友管理员账号扫码，在手机上确认后再检查授权。</p>'
     '<button id="qr">生成二维码</button><div><img id="qrimg" style="width:min(100%,240px);height:auto;margin:18px 0 8px" hidden></div>'
     '<button id="confirm-scan" hidden>我已扫码，检查授权</button>')
 circles=('<p>已绑定</p>' if state['circle'] else
          '<select id="circles" aria-label="选择管理的圈子" style="width:100%;padding:10px" hidden></select>'
          '<button id="bind" hidden>绑定所选圈子</button><button id="refresh">刷新管理圈子</button>'
          if state['qr'] else '<p>先完成账号授权</p>')
 body='<main class="card wide" data-local-onboarding><h1>'+esc(name)+'</h1><p>扫码后只能选择当前账号有管理权限的圈子。绑定后可进入后台，模型可稍后配置。</p>'+box('本地账号',password)+box('狐友管理员授权',qr)+box('选择管理的圈子',circles)+'<p id="error" class="error" role="status" aria-live="polite"></p>'+('<button id="enter">进入后台</button>' if state['circle'] else '')+('<button id="switch">更换扫码账号</button>' if state['qr'] else '')+'<a href="/" style="color:#315c42;margin-right:16px">返回管理页</a><button id="out">退出登录</button></main>'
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
 deadline=setTimeout(()=>{resetQR();statusBox.textContent='二维码已过期，请手动重新生成。'},1000*(r.remaining||180));
});
bind('confirm-scan',async()=>{
 try{
   const result=await call('/api/auth',{action:'poll'});
   if(result.state==='authorized'){clearTimeout(deadline);location.reload();return}
   if(result.state!=='waiting')resetQR();
   statusBox.textContent=result.message||(result.state==='waiting'?'尚未确认，请在手机上确认。':'二维码已过期，请重新生成。');
 }catch(e){resetQR();throw e}
});
const circles=document.getElementById('circles'),button=document.getElementById('bind');
async function loadCircles(refresh){
 circles.replaceChildren();
 circles.hidden=button.hidden=true;
 const result=await call('/api/circles',{refresh});
 for(const entry of result.items)circles.add(new Option(entry.name,entry.id));
 if(circles.length){
    circles.hidden=button.hidden=false;
    statusBox.textContent='请在 1 分钟内确认要绑定的圈子，超时可手动刷新。';
 }else statusBox.textContent=result.refresh_required?'请点击刷新管理圈子。':'当前账号没有可管理的圈子。';
}
if(circles)loadCircles(false).catch(e=>statusBox.textContent=e.message);
bind('refresh',()=>loadCircles(true));
bind('bind',async()=>{
 if(!circles.value||!confirm('确定绑定所选圈子？绑定后无法在网页自行更换。'))return;
 await call('/api/bind-circle',{circle_id:circles.value});
 location.replace('/');
});
bind('switch',async()=>{await call('/api/auth',{action:'logout'});location.reload()});
bind('enter',async()=>{location.href='/'});bind('out',async()=>{await call('/api/school-logout',{});location.href='/'});
"""
 return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>学校初始化</title><style>body{background:#f6f7f1;font:15px/1.6 system-ui;color:#293126;margin:0;padding:30px 14px}.card{max-width:620px;margin:auto;background:white;padding:24px;border-radius:18px}h1{font-size:22px}h2{font-size:16px;margin:0 0 12px}#qrimg[hidden],button[hidden],select[hidden]{display:none!important}button{background:#ffdf59;border:0;border-radius:9px;padding:10px 16px;margin:8px 8px 0 0;cursor:pointer}input{box-sizing:border-box;display:block;width:100%;padding:12px;margin:8px 0;border:1px solid #ddd;border-radius:9px}.error{color:#465739}</style>'+body+'<script>'+script+'</script></html>'
