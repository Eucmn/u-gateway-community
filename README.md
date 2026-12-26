# U Gateway · 狐友圈子管理

给圈主自部署的单校后台。可以在自己的电脑或服务器上运行，管理圈内内容、资料库和通知。支持桌面和手机浏览器。独立部署不设软件有效期，使用本机网络出口，不接入共享代理池。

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
| [任务与排期](school/publication_queue.py) | 队列、排期、审核与回执。保留原有的暂停策略，填充号相关请求继续在本地拦截 |
| [转发和通知](school/notify.py) | QQ 通知和转发需自备机器人、授权与回调条件 |
| [总后台](admin/cloud_admin.py) · [账本](credit/credit.py) · [支付](pay/checkout.py) | 包含独立服务的源码。单校入口不启动多租户托管、商户支付或统一登录服务。这些模块需要另配域名、服务依赖及运营方凭据 |
| [可选集成](school/channel_source.py) | 频道导入依赖外部 CLI，文档提取可选 curl、pdftotext、antiword，早报另需浏览器和来源配置 |

- **自动任务默认关闭。** 核对所有规则、自动移帖、审核、通知和外发配置后，才考虑通过 `--background` 或 `HUYOU_BACKGROUND=1` 启动调度。开启后可能产生真实外部操作和费用。关闭调度不阻止手动操作。
- **网络费用**取决于实际部署环境。直连不扣快代理费，公网出口可能受 NAT、VPN 或网关影响，展示地区由平台决定。
- **模型充值**可通过 `HUYOU_MODEL_RECHARGE_URL` 提供一个可选的 HTTPS 外部链接。默认隐藏，不绑定商家或折扣。模型密钥由部署者自行配置。
- **备份**请在停机后备份整个数据目录，包括本地加密密钥。请勿将数据目录提交到仓库。详见 [安全说明](SECURITY.md)。

## 离线检查

在安装依赖的虚拟环境中运行 `python tests/smoke.py`。它使用临时目录和合成圈子，在回环地址测试注册、会话、权限、管理页、评论和资料库的增删查。测试会阻止真实外部请求，不验证在线扫码、发帖或支付。

## 许可证

Copyright (C) EumonCrato. 本项目采用 [GNU AGPL v3.0](LICENSE)（`AGPL-3.0-only`），按现状提供，无担保。修改后通过网络供用户使用时，请向这些用户显著提供该运行版本的对应源码获取方式。发布修改版时，请同步更新页面中的源码链接。
