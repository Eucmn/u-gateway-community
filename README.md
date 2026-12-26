# 狐友圈子管理 · 单校自部署版

一个实例管理一个狐友圈子。可以在自己的电脑或服务器上运行，管理圈内内容、资料库和通知。支持桌面和手机浏览器。独立部署不设软件有效期，使用本机网络出口，不接入共享代理池。

**安装后即可创建本地管理员并进入运行概况。** 实际操作狐友圈子还需要有效的客户端授权、管理员扫码及圈子管理权限。仓库提供客户端代码，不分发平台凭据。只有手机管理员账号且没有可用的客户端凭据时，扫码无法完成。此项目由社区维护，与狐友官方无隶属关系。

## 交给 AI 部署

复制以下一段给能操作本机的助手。

> 请将 https://github.com/EumonCrato/u-gateway-community 克隆到新建目录。阅读 README 和 SECURITY，使用 Python 3.12 独立虚拟环境或 Docker Compose 安装。使用全新数据目录，保留 127.0.0.1:8765 监听，保持自动任务关闭。运行 tests/smoke.py 或检查 /healthz，告诉我如何在本机查看一次性设置码和打开管理页。如果在远程服务器部署，请给我 SSH 隧道命令。不要将任何密码或设置码发到聊天里，不要接入第三方账号、调用狐友、付款或打开公网端口。

## 本机运行

推荐 Python 3.12。以下命令从项目根目录执行。

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py
```

**Linux 或 WSL**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run.py
```

1. 打开 [本机管理页](http://127.0.0.1:8765/)，从运行目录的 `data/setup-code.txt` 读取一次性设置码。创建本地账号后，设置码文件会自动删除。
2. 进入「运行概况」。初次安装显示「待绑定」，本地登录和狐友授权相互独立。
3. 有权使用兼容客户端时，在启动进程的环境中设置 `HUYOU_APP_ID`、`HUYOU_CLIENT_ID` 和 `HUYOU_CLIENT_SECRET`，重启后点「绑定管理圈子」。使用管理员账号扫码，再点「我已扫码，检查授权」。系统不会自动循环查询扫码状态。只选择有权管理的圈子。确认后不能在网页上随意切换。
4. 需要模型时进入「文字模型」或「图像模型」配置自己的密钥。保存会发送测试请求，计费遵循你选用的模型服务。仅做不依赖模型的管理操作无需配置模型。

## 服务器与容器

```sh
docker compose up -d --build
docker compose exec school cat /data/setup-code.txt
```

容器使用 `school-data` 数据卷。设置码只在首次配置前存在。可从自己的电脑建立隧道，再访问同一个本机管理页。

```sh
ssh -N -L 8765:127.0.0.1:8765 user@your-server
```

如使用独立域名，请设置 `HUYOU_PUBLIC_ORIGIN` 为完整 HTTPS 来源（不含路径），反向代理需保留原始 Host。配置后请通过该域名访问。命令行启动直接读取环境变量。Compose 可以从导出的环境变量读取配置，示例见 [.env.example](.env.example)。应用本身不解析 .env 文件。

## 功能与运行范围

| 模块 | 功能及条件 |
| --- | --- |
| [单校管理](school/server.py) | 运行概况、改密、站内信、学校资料、素材库、发帖和评论记录 |
| [登录与授权](huyou-login/bridge.py) | 扫码、管理员授权、会话保存。平台可要求重新登录或拒绝请求 |
| [内容治理](school/move_policy.py) | 移帖规则、治理记录、人工处理。具体动作受管理员权限及规则保护 |
| [知识与问答](school/knowledge.py) | 资料库、关键词、AI 问答。模型能力需配置相应服务 |
| [素材库](school/material_importer.py) | 新装为空。粘贴文字或导入 UTF-8 TXT，可按空行拆分，每次最多 50 条。导入不会发帖或调用模型 |
| [管理员匿名发帖](school/publication_queue.py) | 排期、审核与回执。仅限本圈授权管理员。旧普通稿件保留记录，不会自动改成匿名稿或继续发布 |
| [转发至 QQ 群](school/qq_post_share.py) | 选择可公开访问的原帖进行转发，需自行配置机器人和接收群 |
| [投稿到 QQ 频道](school/channel_submission.py) | 选择已保存的本圈帖子，复制稿件或交给已配置的接稿端。只向外投稿 |
| [机器人通知](school/notify.py) | 机器人在 QQ 开放平台注册。自部署端提供本圈绑定入口和专属回调地址 |

- **自动任务默认关闭。** 核对所有规则、自动移帖、审核、通知和外发配置后，才考虑通过 `--background` 或 `HUYOU_BACKGROUND=1` 启动调度。开启后可能产生真实外部操作和费用。关闭调度不阻止手动操作。
- **网络费用**取决于实际部署环境。直连不扣快代理费，公网出口可能受 NAT、VPN 或网关影响，展示地区由平台决定。
- **模型充值**可通过 `HUYOU_MODEL_RECHARGE_URL` 提供一个可选的 HTTPS 外部链接。默认隐藏，不绑定商家或折扣。模型密钥由部署者自行配置。
- **备份**请在停机后备份整个数据目录，包括本地加密密钥。请勿将数据目录提交到仓库。详见 [安全说明](SECURITY.md)。

## 配置自己的 QQ 机器人回调

1. 在 [QQ 开放平台](https://q.qq.com/) 创建你自己的机器人。狐友账号由用户在狐友官方注册。网页首次创建的账号只管理本地实例。
2. 将自己的公网 HTTPS 域名反向代理到本机监听地址，保留原始 Host、请求路径、签名头和原始请求体。不要将回调路径写进公开访问日志。只有本机地址或 SSH 隧道时，可以管理本地后台，QQ 无法通过这些地址回调。
3. 例如部署在 `https://school.example.org`，就将环境变量 `HUYOU_PUBLIC_ORIGIN` 设为该来源，替换为真实域名。也可使用 `python run.py --public-origin https://school.example.org`。更改后重启服务，Compose 部署请重新创建容器并保留数据卷。
4. 登录自己的后台，绑定管理圈子，在「运行概况 → 通知设置 → 配置机器人」填入机器人的 AppID 和 AppSecret。添加后选择机器人，复制完整回调地址，填入 QQ 开放平台对应机器人的 Webhook 回调配置。只订阅所需事件。不要只填首页域名，也不要把 AppSecret 拼进地址。
5. 每个机器人的地址都不同。更换公网域名后重新复制并在 QQ 开放平台保存，确认校验状态更新。撤销旧授权或删除机器人前，先检查仍在使用的通知。

## 从狐友向 QQ 频道投稿

在「转发到Q群 → 投稿到 QQ 频道」预览本圈已经保存的帖子。此处使用本圈资料采集已有的本地记录，不会为投稿额外请求狐友，不会从频道抓取素材。请先确认有权转载，检查正文、图片和原帖链接中是否含个人信息。导入的待发素材不会自动成为投稿。

- 默认可复制稿件，再到自己的 QQ 频道手动投稿。无需配置任何频道服务。
- 如有自己的接稿端，在部署环境配置专用的随机 `HUYOU_SUBMISSION_TOKEN`，只交给该接稿端。可由 `python -c "import secrets; print(secrets.token_urlsafe(36))"` 在部署机本地生成。密钥仅用于接稿授权，不能替代机器人凭据。不要复制到聊天或仓库。
- 确认投稿后，接稿端可按下方协议取稿。单校版不含频道运营程序，不会代频道审核或发布。撤回会停止后续读取，已取走的副本由接稿方处理。最近 100 条本地记录之外或在本地更新过的稿件不再提供。这里记录的是本地快照，无法自动感知原平台后续删除。
- 接稿服务通过 HTTPS 向 `/api/channel-submission` 发送 POST，使用 `Authorization: Bearer <专用密钥>` 和 `Content-Type: application/json`，不上传浏览器 Cookie、Origin 或管理员登录凭据。正文 `{"action":"list","limit":30}` 返回已选稿件，`{"action":"images","feed_ids":["123456"]}` 只读取这些稿件的已缓存图片信息。接稿端按圈子和帖子 ID 去重。原接稿端如只使用旧内网请求头，需增加上述授权头。
- 此出口不给出作者账号、管理员列表、机器人配置和账务数据。留空密钥即关闭接稿接口。

## 离线检查

在已安装依赖的虚拟环境中，从项目根目录分别执行以下命令。请在独立进程中运行每个文件。

```sh
python tests/smoke.py
python tests/test_anonymous_only.py
python tests/test_material_import.py
python tests/test_qq_callback.py
python tests/test_submission.py
```

测试使用临时数据库及本地样本。回调验证在回环地址模拟域名、签名与事件，投稿验证覆盖选稿和接收端读取。这些测试不代表真实平台已接受登录、发帖、投稿或公网回调。

## 许可证

Copyright (C) EumonCrato. 本项目采用 [GNU AGPL v3.0](LICENSE)（`AGPL-3.0-only`），按现状提供，无担保。修改后通过网络供用户使用时，请向这些用户显著提供该运行版本的对应源码获取方式。发布修改版时，请同步更新页面中的源码链接。
