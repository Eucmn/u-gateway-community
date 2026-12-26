'use strict';
const sample = [
  { id: 'library', title: '本周资料库更新完成', time: '05/12  16:30', body: '校园资料库新增了 3 条常见问题，涵盖自习室开放时间、图书借阅和场地预约。\n\n请在下次发布答疑前检查这些内容。', read: false },
  { id: 'club', title: '摄影社提交了活动预告', time: '05/12  12:10', body: '活动名称：校园里的第一场夏雨\n活动地点：湖畔长廊\n征集方式：每人提交一张校园摄影作品和一段简短的文字说明。', read: false },
  { id: 'feedback', title: '收到一条关于社团招新的反馈', time: '05/11  19:45', body: '有同学希望在招新汇总里标明各社团的报名截止日期，便于统一安排时间。', read: false },
  { id: 'digest', title: '上周运营周报已生成', time: '05/10  09:00', body: '上周共整理 12 条社团公告，回复了 8 条校园生活相关问题。大家最关心的话题是图书馆座位预约。', read: true }
];
const inbox = document.querySelector('#inbox');
const feed = document.querySelector('#feed');
const theme = document.querySelector('#theme');

function update() {
  const unread = inbox.unread;
  document.querySelector('#summary').textContent = unread
    ? '你有 ' + unread + ' 条未读消息。' : '消息已全部读完。';
  inbox.messages.forEach((item, index) => {
    const row = feed.children[index];
    row.classList.toggle('pending', !item.read);
    row.setAttribute('aria-label', (item.read ? '已读，' : '未读，') + item.title + '，' + item.time);
  });
}

for (const item of sample) {
  const row = document.createElement('button');
  row.type = 'button';
  const title = document.createElement('span');
  title.textContent = item.title;
  const time = document.createElement('span');
  time.textContent = item.time;
  row.append(title, time);
  row.addEventListener('click', () => inbox.open(item.id));
  feed.append(row);
}
function reset() { inbox.messages = sample; update(); }
inbox.addEventListener('inbox-read', update);
document.querySelector('#reset').addEventListener('click', reset);
document.querySelector('#open').addEventListener('click', () => inbox.open());
theme.addEventListener('click', () => {
  const root = document.documentElement;
  const dark = root.dataset.theme !== 'dark';
  root.dataset.theme = dark ? 'dark' : 'light';
  theme.title = dark ? '切换到日间模式' : '切换到夜间模式';
  theme.setAttribute('aria-label', theme.title);
});
reset();
