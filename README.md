# U Gateway 社区版

给社区运营者使用的界面组件。当前首个独立模块是 **站内信**。点击铃铛查看消息、打开详情或全部标记为已读。示例只使用虚构的校园消息，无需登录、构建工具或外部服务。

![站内信桌面示例，含未读计数、近期消息和重置按钮](docs/preview.png)

## 本地试用

下载并解压整个目录，用现代浏览器打开 [index.html](index.html)。保留 `src` 与 `demo` 的相对位置。

1. 点击右上角铃铛，打开任意未读消息。
2. 点击“返回”，观察已读状态和焦点位置。按 Esc 关闭。
3. 试用右上角的深浅色切换，用“重置示例”还原演示消息。
4. 打开 [tests/index.html](tests/index.html) 执行组件自检。预计显示 11 项通过。

## 在现有页面中使用

引入 [样式](src/inbox.css) 和 [脚本](src/inbox.js) 即可。组件使用浏览器原生 `dialog` 和自定义元素。

```html
<link rel="stylesheet" href="src/inbox.css">
<u-inbox id="inbox"></u-inbox>
<script src="src/inbox.js"></script>
<script>
  const inbox = document.querySelector('#inbox')
  inbox.messages = [
    { id: 'welcome', title: '欢迎加入', time: '周一 09:00', body: '请查看本周活动安排。', read: false }
  ]
  inbox.addEventListener('inbox-read', event => {
    console.log('未读消息数', event.detail.unread)
  })
</script>
```

| 接口 | 作用 |
| --- | --- |
| `messages` | 整体设置消息，或取回一份副本。每条消息需要唯一的非空字符串 `id`。 |
| `unread` | 读取未读条数。 |
| `open()` / `open(id)` | 打开列表或详情。找不到对应消息时返回 `false`。 |
| `close()` | 关闭并尝试将焦点交回入口。 |
| `inbox-read` | 仅在已读状态改变时触发，`detail.ids` 是本次变化的编号，`detail.unread` 是剩余未读数。 |

给组件或上层容器设置 `data-theme="dark"` 可启用夜间模式。示例中可查看 [数据和事件绑定](demo/example.js)。

## 范围与状态

这是供评审的前端预览。状态只保存在当前页面内，刷新即重置。当前没有跨设备同步、账号系统或后台服务。接入真实数据前请阅读[安全说明](SECURITY.md)。

许可证待维护者选定。当前版本尚未授予开放源码许可。
