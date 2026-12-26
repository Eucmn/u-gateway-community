SCRIPT = r"""
(() => {
  async function request(action, values = {}) {
    const response = await fetch('/api/move', {
      method:'POST', headers:{'Content-Type':'application/json','X-Api-Key':'__RISK_TOKEN__'},
      body:JSON.stringify({action,...values}),
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error || '操作失败');
    return result;
  }

  function button(label, run, parent, status) {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = 'secondary';
    control.textContent = label;
    parent.append(control);
    control.onclick = async () => {
      control.disabled = true;
      try { await run(); }
      catch (error) { status.textContent = error.message; }
      finally { control.disabled = false; }
    };
  }

  async function open() {
    const dialog = document.querySelector('#dialog');
    dialog.innerHTML = `<div class="dialog-body"><h2>风险判断与移出规则</h2>
      <label class="check"><input type="checkbox" data-risk-enabled>启用关键词规则</label>
      <label>提醒词<textarea data-risk-notify placeholder="每行一个关键词"></textarea></label>
      <label>移出词<textarea data-risk-remove placeholder="每行一个关键词，转发确认后移出"></textarea></label>
      <h3>通知接收人</h3><label>狐友昵称<input data-risk-name maxlength="60"></label>
      <div class="actions" data-risk-add></div><div data-risk-recipients></div>
      <p role="status"></p><div class="actions" data-risk-actions><button type="button" data-close>关闭</button></div></div>`;
    const find = selector => dialog.querySelector(selector);
    const status = find('[role="status"]');
    dialog.showModal();
    const load = async (withRules = false) => {
      const result = await request('risk_get');
      if (withRules) {
        find('[data-risk-enabled]').checked = result.enabled;
        find('[data-risk-notify]').value = result.notify.join('\n');
        find('[data-risk-remove]').value = result.remove.join('\n');
      }
      const list = find('[data-risk-recipients]');
      list.replaceChildren();
      for (const recipient of result.recipients) {
        const row = document.createElement('div');
        row.className = 'row';
        const label = document.createElement('span');
        label.textContent = `${recipient.name} · ${recipient.verified ? '已验证' : '待验证'}`;
        const actions = document.createElement('div');
        row.append(label,actions);
        list.append(row);
        if (!recipient.verified) button('检查回复',async () => {
          const check = await request('risk_verify',{id:recipient.id});
          status.textContent = check.verified ? '接收人已验证' : '还未收到确认回复';
          await load();
        },actions,status);
        button('移除接收人',async () => {
          await request('risk_remove_recipient',{id:recipient.id});
          await load();
          status.textContent = '已移除接收人';
        },actions,status);
      }
    };
    try { await load(true); }
    catch (error) { status.textContent = error.message; return; }
    button('发送测试消息',async () => {
      await request('risk_test',{name:find('[data-risk-name]').value});
      status.textContent = '请用接收账号回复测试消息，再点「检查回复」。';
      await load();
    },find('[data-risk-add]'),status);
    button('保存风险规则',async () => {
      await request('risk_save',{
        enabled:find('[data-risk-enabled]').checked,
        notify:find('[data-risk-notify]').value,
        remove:find('[data-risk-remove]').value,
      });
      status.textContent = '风险规则已保存';
    },find('[data-risk-actions]'),status);
  }

  document.addEventListener('click', event => {
    if (event.target.closest('[data-risk-open]')) open();
  });
})();
"""
