"""Workspace menu bundled with the Python release."""

MENU_SCRIPT = r"""
(() => {
  const tenant = document.querySelector('#tenant');
  if (!tenant) return;
  const style = document.createElement('style');
  style.textContent = `
    .ws-menu { display:grid; gap:4px; }
    .ws-menu[hidden] { display:none; }
    #tenant .ws-current-name { display:block; width:100%; text-align:center; white-space:nowrap; }
    #tenant .ws-current-name > span { display:inline-block; }
    .ws-menu button { display:block; min-width:0; overflow:hidden; text-align:left; margin:0; font-size:12px; }
    .ws-menu-label { display:block; overflow:hidden; white-space:nowrap; }
    .ws-menu-label > span { display:inline-block; }
    .ws-menu-label[data-overflow] > span { animation:ws-name-scroll 6s ease-in-out infinite alternate; }
    @keyframes ws-name-scroll {
      0%, 15% { transform:translateX(0); }
      85%, 100% { transform:translateX(var(--ws-scroll)); }
    }
    @media (prefers-reduced-motion:reduce) {
      .ws-menu-label[data-overflow] { overflow-x:auto; scrollbar-width:thin; }
      .ws-menu-label[data-overflow] > span { animation:none; }
    }
    dialog.ws-dialog { box-sizing:border-box; width:min(460px,calc(100vw - 32px)); max-width:none; padding:24px; border:1px solid var(--line,#e0e2d9); border-radius:18px; background:Canvas; color:CanvasText; color-scheme:inherit; }
    .ws-header { display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:18px; }
    .ws-header h2 { margin:0; font-size:19px; }
    .ws-header button { width:36px; height:36px; padding:0; margin:0; font-size:21px; line-height:1; }
    .ws-panel { display:grid; gap:12px; }
    .ws-panel p { margin:0; line-height:1.6; }
    .ws-panel p:empty { display:none; }
    .ws-panel label { display:grid; gap:6px; margin:0; }
    .ws-panel input { box-sizing:border-box; width:100%; margin:0; }
    .ws-panel button { margin:0; }
    .ws-panel .ws-primary:enabled { background:#ffd84d; color:#292410; border-color:#edc544; }
    .ws-panel .ws-primary:disabled { background:#eceee8; color:#83877d; border-color:#e1e4db; cursor:not-allowed; }
    .ws-panel .ws-option { display:grid; gap:5px; width:100%; padding:14px 16px; text-align:left; }
    .ws-option small { font-weight:400; opacity:.75; }
    .ws-panel img { display:block; width:min(208px,100%); height:auto; margin:0 auto; border-radius:10px; }
    .ws-status { font-size:13px; }
  `;
  document.head.append(style);
  const menu = document.createElement('div');
  menu.className = 'ws-menu';
  menu.hidden = true;
  Object.assign(menu.style, {
    position: 'fixed', zIndex: '1000', padding: '8px', borderRadius: '12px',
    border: '1px solid #918d8033', background: 'Canvas', color: 'CanvasText',
    boxShadow: '0 8px 24px #0002', maxHeight: '60vh', overflowY: 'auto',
  });
  document.body.append(menu);
  tenant.setAttribute('role', 'button');
  tenant.setAttribute('aria-expanded', 'false');
  tenant.tabIndex = 0;
  tenant.style.cursor = 'pointer';
  const currentLabel = document.createElement('span');
  currentLabel.className = 'ws-current-name';
  const currentText = document.createElement('span');
  currentText.textContent = tenant.textContent.trim();
  currentLabel.append(currentText);
  tenant.replaceChildren(currentLabel);
  const fitCurrentName = () => {
    if (!currentLabel.clientWidth) return;
    currentText.style.fontSize = '16px';
    const width = currentText.getBoundingClientRect().width;
    if (width > currentLabel.clientWidth)
      currentText.style.fontSize = Math.floor(160 * currentLabel.clientWidth / width) / 10 + 'px';
  };
  new ResizeObserver(fitCurrentName).observe(currentLabel);
  // Navigation replaces the title text after the initial page loads.
  new MutationObserver(() => {
    if (currentLabel.parentNode === tenant) return;
    currentText.textContent = tenant.textContent.trim();
    tenant.replaceChildren(currentLabel);
    fitCurrentName();
  }).observe(tenant, {childList:true});

  document.fonts.ready.then(fitCurrentName);
  fitCurrentName();

  function fitMenuName(control) {
    const label = document.createElement('span');
    label.className = 'ws-menu-label';
    const text = document.createElement('span');
    text.textContent = control.textContent;
    control.title = text.textContent;
    label.append(text);
    control.replaceChildren(label);
    requestAnimationFrame(() => {
      const overflow = Math.ceil(text.getBoundingClientRect().width - label.clientWidth);
      if (overflow > 0) {
        label.style.setProperty('--ws-scroll', -overflow + 'px');
        label.setAttribute('data-overflow', '');
      }
    });
  }


  async function request(action, data = {}) {
    const response = await fetch('/api/workspaces', {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-Api-Key': '__WORKSPACE_TOKEN__'},
      body: JSON.stringify({action, ...data}),
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error || '操作失败，请重试');
    return result;
  }

  function closeMenu() {
    menu.hidden = true;
    tenant.setAttribute('aria-expanded', 'false');
  }

  function button(parent, label, run, canRun = () => true) {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = 'secondary';
    control.textContent = label;
    parent.append(control);
    control.disabled = !canRun();
    control.onclick = async () => {
      if (!canRun()) return;
      control.dataset.busy = '1';
      control.disabled = true;
      try { await run(); }
      catch (error) { (parent.querySelector('[role="status"]') || status).textContent = error.message; }
      finally { delete control.dataset.busy; control.disabled = !canRun(); }
    };
    return control;
  }

  const status = document.createElement('div');
  status.setAttribute('role', 'status');
  async function showMenu() {
    if (!menu.hidden) return closeMenu();
    const rect = tenant.getBoundingClientRect();
    Object.assign(menu.style, {left: `${rect.left}px`, top: `${rect.bottom + 6}px`, width: `${Math.max(170, rect.width)}px`});
    status.textContent = '正在读取…';
    menu.replaceChildren(status);
    menu.hidden = false;
    tenant.setAttribute('aria-expanded', 'true');
    try {
      const {items} = await request('list');
      status.textContent = '';
      for (const item of items.filter(item => !item.selected)) {
        const control = button(menu, item.name, async () => {
          await request('switch', {school: item.id});
          location.assign('/');
        });
        control.style.width = '100%';
        fitMenuName(control);
      }
      button(menu, '添加圈子', showAdd).style.width = '100%';
    } catch (error) { status.textContent = error.message; }
  }
  tenant.onclick = showMenu;
  tenant.onkeydown = event => {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); showMenu(); }
  };
  document.addEventListener('click', event => {
    if (!menu.contains(event.target) && !tenant.contains(event.target)) closeMenu();
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeMenu(); });

  function showAdd() {
    closeMenu();
    const dialog = document.createElement('dialog');
    dialog.className = 'ws-dialog';
    const header = document.createElement('div');
    header.className = 'ws-header';
    const title = document.createElement('h2');
    title.textContent = '添加圈子';
    const panel = document.createElement('div');
    panel.className = 'ws-panel';
    header.append(title);
    dialog.append(header, panel);
    document.body.append(dialog);
    dialog.addEventListener('close', () => dialog.remove(), {once: true});
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });

    const message = document.createElement('p');
    message.className = 'ws-status';
    message.setAttribute('role', 'status');
    message.textContent = '正在生成二维码…';
    panel.append(message);
    button(header, '×', () => dialog.close()).setAttribute('aria-label', '关闭');
    dialog.showModal();

    let started = false;
    async function begin() {
      started = false;
      panel.querySelectorAll('img,button.ws-choice').forEach(node => node.remove());
      message.textContent = '正在生成二维码…';
      let result;
      try { result = await request('enroll-start', {}); }
      catch (error) { message.textContent = error.message; return; }
      started = true;
      const qr = document.createElement('img');
      qr.alt = '狐友管理员授权二维码';
      qr.src = result.image;
      qr.style.cssText = 'width:220px;height:220px;display:block;margin:8px auto;border:1px solid #e6e9dd;border-radius:10px';
      panel.insertBefore(qr, message);
      message.textContent = '用狐友 APP 里要绑定的那个圈子的管理员账号扫码';
      while (dialog.open && started) {
        await new Promise(resolve => setTimeout(resolve, 2500));
        if (!dialog.open || !started) return;
        let polled;
        try { polled = await request('enroll-poll'); }
        catch (error) { message.textContent = error.message; return; }
        if (polled.state === 'waiting') continue;
        if (polled.state !== 'authorized') { message.textContent = polled.message || '二维码已失效，请重新扫码'; return; }
        if (!polled.items || !polled.items.length) {
          message.textContent = '这个账号没有可绑定的新圈子，请换一个管理员账号重扫';
          return;
        }
        message.textContent = '请选择要绑定的圈子';
        for (const item of polled.items) {
          const pick = button(panel, item.name, async () => {
            try {
              await request('enroll-finish', {circle: item.id});
              location.assign('/');
            } catch (error) {
              message.textContent = error.message;
              panel.querySelectorAll('button.ws-choice').forEach(node => node.remove());
              begin();
            }
          });
          pick.classList.add('ws-choice');
          pick.style.width = '100%';
        }
        return;
      }
    }
    begin();
  }
})();
"""
