import html,json
import school_pages
def page(token,name,state):
 esc=html.escape
 def box(title,body):return '<section style="margin:20px 0;padding:18px;background:#f8f9f4;border-radius:12px"><h2>'+title+'</h2>'+body+'</section>'
 password='<p>已设置</p>' if state['password'] else '<input id="old" type="password" placeholder="原密码"><input id="new" type="password" placeholder="新密码（至少8位）"><button id="pwd">保存新密码</button>'
 qr='<p>已授权</p>' if state['qr'] else '<button id="qr">生成二维码</button><button id="confirm-scan" hidden>我已扫码，检查授权</button><div><img id="qrimg" style="max-width:240px" hidden></div>'
 circles='<p>已绑定</p>' if state['circle'] else ('<select id="circles" style="width:100%;padding:10px"></select><button id="bind">绑定所选圈子</button>' if state['qr'] else '<p>先完成账号授权</p>')
 body='<main class="card wide" data-local-onboarding><h1>'+esc(name)+'</h1><p>请先在部署端设置获授权的狐友客户端凭据。扫码后只能选择当前账号有管理权限的圈子。绑定后可进入后台，模型可稍后配置。</p>'+box('本地账号',password)+box('狐友管理员授权',qr)+box('选择管理的圈子',circles)+'<p id="error" class="error" role="status"></p>'+('<button id="enter">进入后台</button>' if state['circle'] else '')+('<button id="switch">更换扫码账号</button>' if state['qr'] else '')+'<a href="/" style="color:#315c42;margin-right:16px">返回管理页</a><button id="out">退出登录</button></main>'
 script='const KEY='+json.dumps(token)+';'+"""
async function call(path,data){let r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Api-Key':KEY},body:JSON.stringify(data||{})});let v=await r.json();if(!r.ok||v.error)throw Error(v.error||'操作失败');return v}
function bind(id,fn){let x=document.getElementById(id);if(x)x.onclick=async()=>{x.disabled=true;try{await fn()}catch(e){document.getElementById('error').textContent=e.message}finally{x.disabled=false}}}
bind('pwd',async()=>{await call('/api/school-password',{old:document.getElementById('old').value,new_password:document.getElementById('new').value});location.reload()});
bind('qr',async()=>{
  const r=await call('/api/auth',{action:'create'});
  if(r.state!=='waiting'||!r.image)throw Error(r.message||'生成二维码失败，请核对授权配置');
  let img=document.getElementById('qrimg');
  img.src=r.image;img.alt='使用狐友管理员账号扫码授权';img.hidden=false;
  const status=document.getElementById('error');
  status.textContent='在狐友客户端确认后，点击「我已扫码，检查授权」。';
  document.getElementById('confirm-scan').hidden=false;
});
bind('confirm-scan',async()=>{
  const result=await call('/api/auth',{action:'poll'});
  if(result.state==='authorized'){location.reload();return;}
  if(result.state==='expired'||result.state==='error'){
    document.getElementById('qrimg').hidden=true;
    document.getElementById('confirm-scan').hidden=true;
  }
  document.getElementById('error').textContent=result.message||
    (result.state==='expired'?'二维码已过期，请重新生成。':'暂未确认，请先在客户端完成授权。');
});
const circles=document.getElementById('circles');
if(circles){
  const button=document.getElementById('bind');
  button.disabled=true;
  call('/api/circles',{}).then(result=>{
    for(const entry of result.items){circles.add(new Option(entry.name,entry.id));}
    if(circles.length)button.disabled=false;
    else document.getElementById('error').textContent='未找到可管理的圈子，请更换扫码账号。';
  }).catch(e=>document.getElementById('error').textContent=e.message);
}
bind('bind',async()=>{
  if(!circles.value)return;
  if(!confirm('确定绑定所选圈子？绑定后无法在网页自行更换。'))return;
  await call('/api/bind-circle',{circle_id:circles.value});
  location.replace('/');
});
bind('switch',async()=>{await call('/api/auth',{action:'logout'});location.reload()});
bind('enter',async()=>{location.href='/'});bind('out',async()=>{await call('/api/school-logout',{});location.href='/'});
"""
 return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>学校初始化</title><style>body{background:#f6f7f1;font:15px/1.6 system-ui;color:#293126;margin:0;padding:30px 14px}.card{max-width:620px;margin:auto;background:white;padding:24px;border-radius:18px}h1{font-size:22px}h2{font-size:16px;margin:0 0 12px}button{background:#ffdf59;border:0;border-radius:9px;padding:10px 16px;margin:8px 8px 0 0;cursor:pointer}input{box-sizing:border-box;display:block;width:100%;padding:12px;margin:8px 0;border:1px solid #ddd;border-radius:9px}.error{color:#aa3027}</style>'+body+'<script>'+script+'</script></html>'
