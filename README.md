# QQSummarizer V1

Windows 常驻的 QQ 群聊收集、AI 总结与多通道投递系统。

- 通过 **NapCat / OneBot 11** 实时接收群消息并写入 SQLite；图片、视频、文件在 **严格小于 100 MB** 时异步下载，语音永远不下载；撤回事件永久保留原文。断线或重启期间漏掉的消息每 5 分钟自动通过 OneBot 历史接口补采。
- 按 **北京时间（Asia/Shanghai）** 的群独立对齐周期生成总结（默认 1 小时，可配置为任意固定分钟数，起点对齐本地零点）。
- 所有任务持久化在 SQLite 中；重启后自动恢复，停机期间可回填，空周期不会生成假总结。
- AI 通过 **Playwright 持久化浏览器配置**调用 **DeepSeek 网页版**，失败后回退 **豆包网页版**；登录失效时暂停 AI 并通过 QQ 通知管理员，绝不伪造 AI 成功。
- 总结以统一结构化对象（短总结 / 长总结 / 关注事项）保存，**先保存再发送**；QQ 私聊与 Microsoft Graph 邮件共用同一份总结，发送失败不会重跑 AI，也不会丢总结。
- 管理面板使用 FastAPI + Jinja2 服务端渲染，提供管理员 / 只读两种角色，带 CSRF、会话签名、登录限流与审计日志。

## 快速开始

前置条件：Windows 10/11、Python 3.11+、可访问 DeepSeek / 豆包网页的桌面环境。NapCat 便携版已安装在项目 `napcat\` 目录，首次运行需用手机 QQ 扫码登录。

```powershell
# 1. 安装依赖、创建 .venv、初始化数据库、安装 Chromium
powershell -ExecutionPolicy Bypass -File scripts\install.ps1

# 2. 编辑 .env（至少检查管理员密码与 Microsoft Client ID）

# 3. 一键启动：NapCat（含 QQ 登录）+ 主程序
powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1

# 也可以直接双击项目根目录的 start-all.cmd

# 停止：一键关闭 NapCat 与主程序
powershell -ExecutionPolicy Bypass -File scripts\stop-all.ps1

# 也可以直接双击项目根目录的 stop-all.cmd；单独停止仍可用 stop.ps1 / stop-napcat.ps1
```

`start-all.ps1` 会复用已在运行的 NapCat 和主程序；如果 QQ 未登录，会打开自动刷新的本地二维码页 `http://127.0.0.1:8099/`（由 `scripts/qr_viewer.py` 提供，每 1.5 秒检查 NapCat 最新二维码并自动换图），扫码后消息采集自动恢复。NapCat 单独启动/停止仍可使用 `scripts\start-napcat.ps1` 和 `scripts\stop-napcat.ps1`；停止时会一并关闭二维码查看器。

安装脚本不会覆盖已存在的 `.env`。
登录页提供「记住我」选项：勾选后会话有效期从 12 小时延长到 30 天（`QQS_REMEMBER_ME_TTL_DAYS` 可调），之后无需重复输入账号密码。
首次启动若未设置 `QQS_BOOTSTRAP_ADMIN_PASSWORD`，会生成随机管理员密码并写入 `storage/bootstrap_admin_password.txt`（首次登录成功后自动删除，密码不会进入日志）。

## 目录

```
app/
  ai/              Playwright 浏览器池、DeepSeek/豆包 Provider、登录检测与重试
  core/            配置、时区、安全、日志、健康检查、单实例锁
  database/        SQLAlchemy 模型、仓库、Alembic 迁移
  media/           媒体下载、配额清理、存储路径安全校验
  messages/        事件采集、历史补采与消息归一化
  napcat/          OneBot 11 WebSocket / HTTP 客户端
  scheduler/       周期计算、持久任务队列、启动恢复
  senders/qq/      QQ 私聊发送、分段与重试
  senders/email/   MSAL 授权、Graph sendMail、订阅与摘要渲染
  services/        业务配置、通知、保留策略、仪表盘
  summarization/   上下文构建、分块总结、Prompt 与结果解析
  web/             管理面板路由、模板与静态资源
docs/              安装、配置、数据库、API、排障、安全与待确认问题
napcat/            便携版 NapCat v4.18.41（内置 Node 与 QQ 外壳，运行数据不纳入 Git）
scripts/           install / start / start-all / stop / stop-all / start-napcat / stop-napcat / qr_viewer / migrate / backup 脚本
tests/             单元、集成与 20 个端到端场景（离线确定性替身）
```

## 运行机制

1. NapCat WebSocket 推送群消息；采集器按 `(group_id, message_id)` 去重写入 `messages`，媒体写入 `media_files` 并排队下载。补采循环默认每 5 分钟调用 `get_group_msg_history`，从最新消息向前翻到数据库最后一条，补齐断线、重启或扫码登录瞬间丢失的消息。
2. 调度器每 30 秒为「已经结束且尚未建过任务」的对齐周期创建 `summary_tasks`；任务按群优先级排序。
3. 总结任务按时间顺序读取周期内消息：超过 1000 条时每 1000 条生成一次中间摘要（持久化、可断点续跑），最后合并为一份 `GroupSummary`。
4. 自动总结成功后，若该群开启 QQ 发送且全局开关开启，则创建 QQ 发送任务；手动重新总结不会自动发送。
5. 邮件按订阅独立生成，每个订阅每个周期一封；收件人按 `To > CC > BCC` 去重，不做自动合并。
6. 所有发送任务独立重试；Graph 返回 `202` 仅表示已接受，不等于已投递。

## 文档

- [安装与升级](docs/INSTALL.md)
- [配置说明](docs/CONFIGURATION.md)
- [数据库与保留策略](docs/DATABASE.md)
- [管理面板路由与 API](docs/API.md)
- [故障排查](docs/TROUBLESHOOTING.md)
- [安全说明](docs/SECURITY.md)
- [待确认问题](docs/OPEN_QUESTIONS.md)

## 测试与验证状态

```powershell
.venv\Scripts\python.exe -m pytest -q
```

当前共 226 个自动化测试，使用离线确定性替身（Fake AI / Fake NapCat / Fake Graph / Fake OAuth），覆盖 18 个单元主题、13 个集成主题和规范列出的 20 个端到端场景。**这些测试不能证明真实 DeepSeek/豆包网页、真实 Outlook 邮箱或真实 NapCat 账号可用**；首次部署仍需按 [故障排查](docs/TROUBLESHOOTING.md) 在管理面板逐一联调。

当前环境已完成：依赖安装、数据库迁移、备份、启动/停止、健康检查、全量测试。未完成真实外部账号联调；本机未下载 Playwright Chromium 时，AI 自动总结会保持暂停并在面板提示，安装 `python -m playwright install chromium` 后即可使用。
