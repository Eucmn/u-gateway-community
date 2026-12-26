'use strict';
const host = document.querySelector('u-inbox');
const result = document.querySelector('#result');
const get = selector => host.querySelector(selector);
let checks = 0;
function check(ok, name) {
  if (!ok) throw new Error(name);
  checks++;
  const row = document.createElement('li');
  row.textContent = name;
  document.querySelector('ol').append(row);
}
try {
  const log = [];
  host.addEventListener('inbox-read', event => log.push(event.detail));
  host.messages = [];
  host.open();
  check(get('.ugi-empty') && get('.ugi-mark').disabled, '空列表没有可执行的已读操作');
  host.close();
  const example = [
    {id: 'a', title: '<b>原样展示</b>', body: '<img>演示\n' + '长文'.repeat(1200)},
    {id: 'b', title: '第二条'},
    {id: 'c', title: '已读示例', read: true}
  ];
  host.messages = example;
  check(!host.open('missing') && !get('dialog').open, '未知消息不会打开弹窗');
  host.open();
  check(host.unread === 2 && get('.ugi-bell').hasAttribute('data-unread'), '未读计数与圆点一致');
  const width = get('dialog').offsetWidth;
  get('.ugi-entry').click();
  check(!get('b,img') && get('.ugi-title').textContent === example[0].title, '消息内容按纯文本显示');
  check(width === get('dialog').offsetWidth && get('.ugi-content').scrollHeight > get('.ugi-content').clientHeight, '列表与详情同宽，长消息可以滚动');
  check(host.unread === 1 && !example[0].read && log[0].ids[0] === 'a', '只读当前一条，保留输入数据');
  get('.ugi-back').click();
  check(document.activeElement === get('.ugi-entry'), '返回后焦点回到原消息');
  get('.ugi-entry').click();
  check(log.length === 1, '重复查看不会重复报告已读');
  get('.ugi-back').click();
  get('.ugi-mark').click();
  check(log.length === 2 && log[1].ids.join() === 'b' && host.unread === 0 && !get('.ugi-bell').hasAttribute('data-unread'), '全部已读仅报告有变化的消息');
  get('.ugi-close').click();
  check(!get('dialog').open, '可以关闭弹窗');
  let rejected = false;
  try { host.messages = [example[0], example[0]]; } catch (error) { rejected = error instanceof TypeError; }
  check(rejected && host.messages.length === 3, '重复编号被拒绝，原有数据保持完整');
  result.textContent = checks + ' 项全部通过';
  result.dataset.result = 'pass';
} catch (error) {
  host.querySelector('dialog')?.close();
  result.textContent = '失败 · ' + error.message;
  result.dataset.result = 'fail';
  throw error;
}
