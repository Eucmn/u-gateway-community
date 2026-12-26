"""单校端的独立页面：登录、首次开通、首次登录引导、待开通。

全部为独立 HTML，**不依赖 index.html 的任何结构**，服务端自行拼装后返回。
"""
import brand
import html

SHELL = (
    '*{box-sizing:border-box}'
    'body{margin:0;min-height:100vh;background:#f6f7f1;font:15px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif;color:#292d28}'
    '.wrap{min-height:100vh;min-height:100dvh;display:flex;flex-direction:column;justify-content:center;align-items:center;padding:24px 16px;gap:16px}'
    '.card{background:#fff;border:1px solid #e4e7dc;border-radius:18px;padding:26px 26px 22px;width:420px;max-width:100%}'
    '.wide{width:560px}'
    'h1{font-size:20px;margin:0 0 6px;font-weight:600}'
    'h2{font-size:15px;margin:0 0 4px;font-weight:600}'
    '.muted{color:#87917e;font-size:13px;margin:0 0 18px}'
    'label{display:block;font-size:13px;color:#5d6657;margin:12px 0 0}'
    'input{width:100%;padding:10px 12px;border:1px solid #dce0d5;border-radius:10px;margin:6px 0 0;font:inherit;background:#fdfefb}'
    'input:focus{outline:none;border-color:#d8b32f;box-shadow:0 0 0 3px #fdf3cf}'
    'button{border:0;background:#ffdf59;padding:11px 16px;border-radius:10px;font:inherit;font-weight:600;cursor:pointer;color:#3a3208}'
    'button:hover{background:#fdd83a}'
    'button:disabled{opacity:.55;cursor:default}'
    'button.ghost{background:transparent;border:1px solid #dce0d5;color:#5d6657;font-weight:400}'
    '.primary{width:100%;margin-top:18px}'
    '.error{color:#b74d3b;font-size:13px;margin:12px 0 0;min-height:20px}'
    '.ok{color:#3f7a4e;font-size:13px;margin:12px 0 0}'
    '.tabs{display:flex;gap:6px;background:#f1f3ec;padding:4px;border-radius:11px;margin:0 0 6px}'
    '.tabs button{flex:1;background:transparent;font-weight:400;padding:8px;color:#6d7667;font-size:13.5px}'
    '.tabs button.on{background:#fff;color:#292d28;font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.06)}'
    '.hint{background:#fbf8ea;border-left:3px solid #ffdf59;border-radius:0 9px 9px 0;padding:11px 13px;'
    'font-size:12.5px;color:#6b6446;margin:0 0 14px;line-height:1.65}'
    '.steps{list-style:none;margin:0;padding:0;display:grid;gap:12px}'
    '.steps li{display:grid;grid-template-columns:26px 1fr;gap:12px;border:1px solid #e7e9e1;'
    'border-radius:13px;padding:15px 16px;background:#fcfdfa}'
    '.steps li.done{background:#f2f8f0;border-color:#d5e5cf}'
    '.steps li.current{background:#fffdf2;border-color:#f2dfa0}'
    '.steps li.todo{opacity:.6}'
    '.idx{width:26px;height:26px;border-radius:50%;background:#eceee7;color:#7c8576;'
    'display:grid;place-items:center;font-size:13px;font-weight:600}'
    '.done .idx{background:#3f7a4e;color:#fff}'
    '.current .idx{background:#e0b21c;color:#fff}'
    '.steps p{font-size:12.5px;color:#87917e;margin:2px 0 0}'
    '.row{display:flex;gap:10px;margin-top:14px}'
    '.row button{flex:1}'
    '.qr{width:172px;height:172px;border:1px solid #e7e9e1;border-radius:12px;margin-top:14px;background:#fff;object-fit:contain}'
    '.foot{margin-top:20px;border-top:1px solid #eff1ea;padding-top:14px;font-size:12.5px;color:#9aa392;'
    'display:flex;justify-content:space-between;align-items:center}'
    '.foot button{background:transparent;color:#87917e;font-weight:400;padding:4px 8px;font-size:12.5px}'
    '.foot a{color:#7a836f;text-decoration:none}'
    '.foot a:hover{color:#5d6657;text-decoration:underline}'
)

SHELL += '@media(max-width:600px){.wrap{padding:16px 12px}.card{padding:22px 20px;width:420px}input{font-size:16px;min-height:44px}button{min-height:42px}.foot a{display:inline-flex;align-items:center;min-height:40px}.foot{margin-top:14px;padding-top:8px}.primary{margin-top:12px}}'

COMMON_JS = (
    "async function post(path,body,key){\n"
    "  const headers={'Content-Type':'application/json'};\n"
    "  if(key)headers['X-Api-Key']=key;\n"
    "  const r=await fetch(path,{method:'POST',headers:headers,body:JSON.stringify(body||{})});\n"
    "  let data={};\n"
    "  try{data=await r.json()}catch(e){data={error:'返回格式异常，请重试'}}\n"
    "  if(!r.ok&&!data.error)data.error='请求失败（'+r.status+'）';\n"
    "  return data;\n"
    "}\n"
    "function bind(id,fn){const el=document.getElementById(id);if(el)el.addEventListener('click',fn);}\n"
)


def _page(title, body, script=''):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">'
            + brand.FAVICON +
            '<title>' + brand.NAME + '</title><style>' + SHELL + '</style>'
            + body
            + ('<script>' + COMMON_JS + script + '</script>' if script else '')
            + '</html>')


def login_page(error='', tab='login'):
    """登录页：只有一个登录表单，「注册试用」在右下角，点开是弹窗填手机号。"""
    body = (
        '<div class="wrap"><form class="card" id="form" autocomplete="on">'
        '<h1>管理后台登录</h1>'
        '<label>账号<input id="lu" maxlength="20" autocomplete="username" placeholder="请输入账号"></label>'
        '<label>密码<input id="lp" type="password" maxlength="64" autocomplete="current-password" placeholder="请输入密码"></label>'
        '<p class="error" id="msg">' + html.escape(error) + '</p>'
        '<button type="button" class="primary" id="loginBtn">登录</button>'
        '<div class="foot"><span></span>'
        '<button type="button" id="applyBtn" style="border:0;background:none;color:#8b9480;'
        'font-size:13px;cursor:pointer;padding:0;font-family:inherit">注册试用</button>'
        '</div>'
        '</form></div>'
        '<div id="applyMask" style="display:none;position:fixed;inset:0;background:rgba(34,40,30,.35);'
        'align-items:center;justify-content:center;z-index:50;padding:16px">'
        '<div style="background:#fff;border-radius:16px;width:min(380px,100%);padding:24px 22px;'
        'box-shadow:0 18px 50px rgba(30,36,26,.18)">'
        '<h2 style="margin:0 0 6px;font-size:18px;color:#242824">注册试用</h2>'
        '<p style="margin:0 0 16px;font-size:13px;color:#8b9480;line-height:1.6">填手机号和密码，开通后直接进后台</p>'
        '<label>手机号<input id="rp" maxlength="11" inputmode="numeric" autocomplete="tel" '
        'placeholder="11 位手机号" spellcheck="false"></label>'
        '<label>登录密码<input id="rpass" type="password" maxlength="64" '
        'autocomplete="new-password" placeholder="至少 8 位"></label>'
        '<label>再输一次<input id="rpass2" type="password" maxlength="64" autocomplete="new-password"></label>'
        '<p class="error" id="msg2"></p>'
        '<button type="button" class="primary" id="signupBtn">开通并进入后台</button>'
        '<button type="button" id="applyClose" style="width:100%;margin-top:10px;border:0;background:none;'
        'color:#8b9480;font-size:13px;cursor:pointer;font-family:inherit">取消</button>'
        '</div></div>'
    )
    script = (
        "const mask=document.getElementById('applyMask');\n"
        "function openApply(){mask.style.display='flex';setTimeout(function(){document.getElementById('rp').focus();},50);}\n"
        "function closeApply(){mask.style.display='none';}\n"
        "document.getElementById('applyBtn').addEventListener('click',openApply);\n"
        "document.getElementById('applyClose').addEventListener('click',closeApply);\n"
        "mask.addEventListener('click',function(e){if(e.target===mask)closeApply();});\n"
        "document.addEventListener('keydown',function(e){if(e.key==='Escape')closeApply();});\n"
        "bind('loginBtn',async function(){\n"
        "  const u=document.getElementById('lu').value.trim(),p=document.getElementById('lp').value;\n"
        "  const m=document.getElementById('msg');m.textContent='';\n"
        "  if(!u||!p){m.textContent='请填写账号和密码';return;}\n"
        "  const btn=document.getElementById('loginBtn');btn.disabled=true;\n"
        "  const d=await post('/api/school-login',{username:u,password:p});\n"
        "  if(d.ok){try{const r=await fetch('/api/u-enter',{credentials:'same-origin'});const j=await r.json();if(j&&j.url){location.href=j.url;return;}}catch(e){}\n"
        "    location.href=d.go||'/';return;}\n"
        "  m.textContent=d.error||'登录失败';btn.disabled=false;\n"
        "});\n"
        "bind('signupBtn',async function(){\n"
        "  const p=document.getElementById('rp').value.trim();\n"
        "  const w=document.getElementById('rpass').value,w2=document.getElementById('rpass2').value;\n"
        "  const m=document.getElementById('msg2');m.textContent='';\n"
        "  if(!/^1\\d{10}$/.test(p)){m.textContent='请填 11 位手机号';return;}\n"
        "  if(!w||w.length<8){m.textContent='密码至少 8 位';return;}\n"
        "  if(w!==w2){m.textContent='两次输入的密码不一致';return;}\n"
        "  const btn=document.getElementById('signupBtn');btn.disabled=true;\n"
        "  const d=await post('/api/school-signup',{phone:p,password:w});\n"
        "  if(d.ok){try{const r=await fetch('/api/u-enter',{credentials:'same-origin'});const j=await r.json();if(j&&j.url){location.href=j.url;return;}}catch(e){}\n"
        "    location.href=d.go||'/';return;}\n"
        "  m.textContent=d.error||'开通失败';btn.disabled=false;\n"
        "});\n"
        "document.getElementById('form').addEventListener('submit',function(e){e.preventDefault()});\n"
    )
    return _page('圈主后台登录', body, script)


def pending_page(school_name, account, expires, reason=''):
    """其他学校：账号已生效，但独立后台尚未开通（多租户还没做）。"""
    body = (
        '<div class="wrap"><div class="card wide">'
        '<h1>' + html.escape(school_name) + '</h1>'
        '<p class="muted">账号 <b>' + html.escape(account or '') + '</b> · 有效期至 '
        + html.escape(expires or '—') + '</p>'
        '<div class="hint">'
        + (html.escape(reason) if reason else
           '你的账号已经开通，但独立后台还没有部署完成。<br>'
           '在完成之前，这里不会显示任何其他学校的内容。')
        + '</div>'
        '<p class="muted" style="margin:0">部署完成后刷新本页即可进入。遇到问题请直接联系超级管理员。</p>'
        '<div class="foot"><span></span>'
        '<button type="button" id="out">退出登录</button></div>'
        '</div></div>'
    )
    script = (
        "bind('out',async function(){await post('/api/school-logout',{});location.href='/'});\n"
    )
    return _page(school_name + ' · 后台开通中', body, script)


def setup_page(token, school_name, state):
    """首次登录三步引导。状态每次都从真实数据算，不存进度。"""
    pwd_done = state.get('password')
    qr_done = state.get('qr')
    model_done = state.get('model')
    all_done = pwd_done and qr_done and model_done

    order = [('pwd', pwd_done), ('qr', qr_done), ('model', model_done)]
    first_open = next((name for name, done in order if not done), '')

    def cls(name, done):
        if done:
            return 'done'
        return 'current' if name == first_open else 'todo'

    def btn(name):  # 只有当前这一步用主色按钮，其余退成次要样式
        return '' if name == first_open else ' class="ghost"'

    step1 = (
        '<li class="' + cls('pwd', pwd_done) + '">'
        '<div class="idx">' + ('✓' if pwd_done else '1') + '</div>'
        '<div><h2>修改密码</h2>'
        + ('<p>密码已设置，可以随时再改。</p>' if pwd_done else
           '<p>' + ('请使用重置后生成的临时密码，必须先改成自己的密码。' if state.get('must_change')
                    else '确认一下密码，之后用这个账号登录。') + '</p>')
        + '<div id="pwdBox"' + (' hidden' if pwd_done else '') + '>'
        '<input id="po" type="password" placeholder="原密码" maxlength="64" style="margin-top:10px">'
        '<input id="pn" type="password" placeholder="新密码（至少 8 位）" maxlength="64" style="margin-top:8px">'
        '<input id="pn2" type="password" placeholder="再输一次新密码" maxlength="64" style="margin-top:8px">'
        '<p class="error" id="pmsg"></p>'
        '<button type="button" id="pwdBtn" style="width:100%">'
        + ('保存新密码' if not state.get('must_change') else '保存并继续') + '</button>'
        '</div>'
        + ('<div class="row"><button type="button" class="ghost" id="pwdEdit">改密码</button></div>'
           if pwd_done else '')
        + '</div></li>'
    )

    step2 = (
        '<li class="' + cls('qr', qr_done) + '">'
        '<div class="idx">' + ('✓' if qr_done else '2') + '</div>'
        '<div><h2>扫码登录管理员账号</h2>'
        + ('<p>已授权，管理员身份可用。</p>' if qr_done else
           '<p>用圈子管理员本人的狐友 App 扫码。这个人会成为答疑和移帖的执行账号。</p>')
        + ('' if qr_done else
           '<div class="row"><button type="button" id="qrBtn"' + btn('qr') + '>生成二维码</button></div>'
           '<div id="qrBox" hidden><img class="qr" id="qrimg" alt="登录二维码">'
           '<p class="muted" style="margin:8px 0 0">用狐友 App 扫码并在手机上确认。</p></div>'
           '<p class="error" id="qmsg"></p>')
        + '</div></li>'
    )

    step3 = (
        '<li class="' + cls('model', model_done) + '">'
        '<div class="idx">' + ('✓' if model_done else '3') + '</div>'
        '<div><h2>配置 DeepSeek API Key</h2>'
        + ('<p>已保存，写文案和整理资料都用它。</p>' if model_done else
           '<p>去 DeepSeek 开放平台复制一个 Key 填进来。密钥只存在你这台电脑上，不上传。</p>')
        + ('' if model_done else
           '<input id="mk" type="password" placeholder="sk-..." maxlength="512" spellcheck="false" style="margin-top:10px">'
           '<p class="error" id="mmsg"></p>'
           '<button type="button" id="modelBtn" style="width:100%"' + btn('model') + '>保存并继续</button>')
        + '</div></li>'
    )

    body = (
        '<div class="wrap"><div class="card wide">'
        '<h1>先完成三步，再开始用</h1>'
        '<p class="muted">' + html.escape(school_name) + ' · 登录账号已生效，下面三项做完就能进后台。</p>'
        '<ol class="steps">' + step1 + step2 + step3 + '</ol>'
        '<button type="button" class="primary" id="go"' + ('' if all_done else ' disabled') + '>'
        + ('进入后台' if all_done else '三步做完就能进入')
        + '</button>'
        '<div class="foot"><span>换账号登录</span><button type="button" id="out">退出登录</button></div>'
        '</div></div>'
    )
    script = (
        "const KEY=" + _js(token) + ";\n"
        "let pollTimer=null;\n"
        "bind('pwdBtn',async function(){\n"
        "  const o=document.getElementById('po').value,n=document.getElementById('pn').value;\n"
        "  const n2=document.getElementById('pn2').value,m=document.getElementById('pmsg');\n"
        "  m.textContent='';\n"
        "  if(!o||!n){m.textContent='请填写原密码和新密码';return;}\n"
        "  if(n!==n2){m.textContent='两次输入的新密码不一致';return;}\n"
        "  const b=document.getElementById('pwdBtn');b.disabled=true;\n"
        "  const d=await post('/api/school-password',{old:o,new_password:n},KEY);\n"
        "  if(d.ok){location.reload();return;}\n"
        "  m.textContent=d.error||'保存失败';b.disabled=false;\n"
        "});\n"
        "bind('pwdEdit',function(){document.getElementById('pwdBox').hidden=false;"
        "document.getElementById('pwdEdit').parentNode.hidden=true;});\n"
        "bind('qrBtn',async function(){\n"
        "  const m=document.getElementById('qmsg');m.textContent='';\n"
        "  const b=document.getElementById('qrBtn');b.disabled=true;b.textContent='生成中…';\n"
        "  const d=await post('/api/auth',{action:'create'},KEY);\n"
        "  if(!d.image){m.textContent=d.message||d.error||'生成失败，请重试';"
        "b.disabled=false;b.textContent='生成二维码';return;}\n"
        "  document.getElementById('qrBox').hidden=false;\n"
        "  document.getElementById('qrimg').src=d.image;\n"
        "  b.textContent='重新生成';b.disabled=false;\n"
        "  if(pollTimer)clearInterval(pollTimer);\n"
        "  pollTimer=setInterval(async function(){\n"
        "    const r=await post('/api/auth',{action:'poll'},KEY);\n"
        "    if(r.state==='authorized'){clearInterval(pollTimer);location.reload();}\n"
        "    else if(r.state==='incomplete'){clearInterval(pollTimer);"
        "m.textContent=r.message||'扫码账号没有当前圈子的管理权限';}\n"
        "    else if(r.state==='expired'){clearInterval(pollTimer);"
        "m.textContent='二维码已过期，请重新生成';}\n"
        "  },2500);\n"
        "});\n"
        "bind('modelBtn',async function(){\n"
        "  const k=document.getElementById('mk').value.trim(),m=document.getElementById('mmsg');\n"
        "  m.textContent='';\n"
        "  if(!k){m.textContent='请粘贴 API Key';return;}\n"
        "  const b=document.getElementById('modelBtn');b.disabled=true;\n"
        "  const d=await post('/api/model-key',{api_key:k},KEY);\n"
        "  if(d.saved){location.reload();return;}\n"
        "  m.textContent=d.error||'保存失败';b.disabled=false;\n"
        "});\n"
        "bind('go',function(){location.href='/'});\n"
        "bind('out',async function(){await post('/api/school-logout',{});location.href='/'});\n"
    )
    return _page('首次登录设置', body, script)


def _js(value):
    import json
    return json.dumps(value or '', ensure_ascii=False)
