# 故障排查

排查顺序建议：先看 `logs/qqsummarizer.log` 与 `logs/console.err.log`，再看管理面板的仪表盘、任务页和 `/healthz`，最后直接查询 SQLite。

## 1. 启动失败

### 端口被占用

`start.ps1` 报 `Port 8080 ... is already in use`。先确认是否已有实例：

```powershell
Get-NetTCPConnection -LocalPort 8080
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
```

不要直接杀未知进程；`stop.ps1` 只会停止命令行包含本项目路径且带 `-m app` 的 Python 进程。

### 单实例锁

日志出现 `另一个 QQSummarizer 实例正在运行`。锁文件是 `storage/qqsummarizer.lock`，通过操作系统文件锁实现。确认没有运行中的实例后，再启动即可；不要手动删除仍被占用的锁文件。

### SQLite 检查失败

`start.ps1` 的 `PRAGMA quick_check` 不是 `ok`，或日志出现 `database disk image is malformed`：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
powershell -ExecutionPolicy Bypass -File scripts\backup.ps1   # 若还能打开
# 用最近一次备份恢复（见 docs/INSTALL.md）
```

恢复后删除 `storage/database/qqsummarizer.sqlite3-wal` 与 `-shm` 再启动。

### 依赖或迁移失败

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
.venv\Scripts\python.exe -m alembic -c alembic.ini current
```

迁移失败时不要反复重试覆盖数据库；先停止程序、恢复迁移前备份（`migrate.ps1` 会自动生成），再检查迁移脚本。

### `.env` 解析失败

`Settings()` 抛 `JSONDecodeError` 通常是列表型环境变量格式错误。`QQS_MICROSOFT_SCOPES` 支持空格或逗号分隔，例如：

```
QQS_MICROSOFT_SCOPES=Mail.Send offline_access User.Read
```

其他业务配置都是 JSON 值，请在管理面板修改，不要直接手写数据库。

## 2. NapCat 与消息收集

### WebSocket 一直重连

日志出现 `NapCat WebSocket 断开`：

1. 确认 NapCat 正在运行，且 OneBot 11 WebSocket 服务监听在 `QQS_NAPCAT_WS_URL`；
2. 确认端口、路径、协议（`ws://`）一致；
3. 若 NapCat 配置了 access token，检查 `QQS_NAPCAT_ACCESS_TOKEN`；
4. 用 `Test-NetConnection 127.0.0.1 -Port 3001` 验证 TCP。

重连是正常设计，退避上限 60 秒；恢复后无需重启程序。

### 收不到群消息

- 确认群在「群列表」中且 `enabled`；
- 确认机器人账号在群内且未被禁言/屏蔽；
- 只采集已启用群的消息；NapCat 在线时补采循环默认每 5 分钟回填最近 72 小时内的漏收消息（`message_backfill_*` 可调），超出回溯范围或 NapCat 未登录期间的消息无法补回；
- 「群列表」的「最近消息」列显示该群最后一次收到消息的时间，可与群内实际发言对照；
- 机器人账号自己发送的消息由 NapCat 以 `message_sent` 上报，程序会入库并标记为自身消息；默认不进入总结，可在群设置中开启「计入自身消息」；
- 在 `/messages` 查看是否有记录；没有记录说明事件未到达，问题在 NapCat 侧；
- 有记录但不总结，检查 `summary_enabled`、周期是否已结束、调度器开关与任务页。

### 二维码扫描提示已失效

1. 只扫 `http://127.0.0.1:8099/` 的自动刷新页面，不要打开 `napcat\logs\login-qr.png` 或 `qrcode.png` 静态快照；NapCat 每约 2 分钟重写二维码，静态文件很快就会过期；
2. 页面显示「二维码已 N 秒未更新」时，说明 NapCat 的二维码循环卡住，运行 `scripts\stop-napcat.ps1` 后重新 `scripts\start-napcat.ps1`；
3. 若手机 QQ 提示「二维码已失效」但页面显示二维码较新，先确认扫码时页面没有被旧图片遮挡；仍失败可重启 NapCat 后再扫；
4. 若日志出现 `serverErrorCode":168` 或「你的账号因违反《QQ号码规则》被限制使用部分产品功能」，这是 QQ 服务端对账号的限制，扫码无法绕过；请用手机 QQ 登录该账号，在账号安全/QQ安全中心查看详情并处理，解除后再扫码。

二维码查看器仅监听 `127.0.0.1:8099`，`stop-napcat.ps1` 会一并关闭。

### 消息重复或缺失

- 重复推送按 `(group_id, message_id)` 去重；
- 断线或重启造成的缺口由补采循环补齐：默认每 5 分钟调用一次 `get_group_msg_history`，从最新消息向前翻到该群的上次补采水位；首次运行（水位为空）按 `message_backfill_lookback_hours` 回溯，日志出现 `历史补采暂不可用` 时检查 NapCat 是否已登录；
- 超过 `message_backfill_lookback_hours`（默认 72 小时）的消息不会被补采，程序不会伪造缺失内容；
- 补采不会自动重算已经成功生成的总结；此前标记为 `empty` 的周期在补入消息后会自动重新排队，需要重算已完成周期时请在任务页手动重试；
- 撤回事件会标记原消息并写入 `recall_events`，原文不会从 `messages` 删除。

### 媒体下载失败

在 `/media` 查看 `download_status` 与 `download_error`：

| 状态/错误 | 处理 |
| --- | --- |
| `skipped`，文件不小于上限 | 预期行为；单文件 ≥ 100 MB 不下载 |
| `failed`，无法获取下载地址 | 检查 NapCat HTTP API 与媒体引用是否过期；可点「重试」 |
| `failed`，系统盘空间不足 | 清理磁盘或调整 `disk_min_free_bytes` |
| `failed`，路径校验失败 | 检查 `storage/media` 是否被替换为符号链接/越界路径 |
| `deleted` | 被保留期或配额清理，属预期 |

语音消息不会被下载，也不会出现在媒体统计中。

## 3. AI 总结

### 自动总结完全不动

按顺序检查：

1. `/healthz` 是否 200；
2. 系统设置中 `scheduler_enabled` 是否为真；
3. 仪表盘 AI 区域是否显示 `browser_available=false`；
4. 是否处于 `paused`（登录失效）；
5. `/tasks` 是否有 `queued` 任务；没有任务说明周期未结束或群未启用总结；
6. 任务是否卡在 `running`（重启后会自动恢复为 `queued`）。

### Chromium 不可用

日志出现 `Executable doesn't exist ... headless_shell.exe`：

```powershell
.venv\Scripts\python.exe -m playwright install chromium
```

安装后重启程序。若网络受限，先解决代理/镜像访问问题，再重试；程序不会在浏览器缺失时伪造总结成功。

日志出现 `TargetClosedError: ... browser has been closed`：通常是 Chromium 进程被外部关闭（任务管理器、杀毒软件、系统休眠恢复等）。程序会在下一次 AI 调用时自动丢弃失效上下文并重建浏览器，日志同时出现「浏览器上下文已关闭，将在下次 AI 调用时自动重建」。若反复出现，检查是否有软件在结束 `ms-playwright` 下的 chrome.exe，并确认系统没有在休眠时强制清理后台进程；任务重试或手动重跑即可，不会产生假总结。

### 需要重新登录

面板 AI 区域显示 `needs_login`，日志/QQ 收到「需要重新登录」：

1. 点对应 Provider 的「打开登录窗口」；
2. 在弹出的有头浏览器中完成登录（包括验证码/二次验证，程序不会绕过）；
3. 登录成功后程序会自动检测并关闭该窗口、恢复任务；也可手动点「检查登录」；
4. 若仍失败，检查 `deepseek_url` / `doubao_url` 是否可访问，以及浏览器配置目录是否被其他进程占用。

登录失败期间，任务保留在队列中，不会丢失；恢复后继续执行。若只有兜底 Provider（豆包）未登录，主 Provider（DeepSeek）可用时 AI 任务会继续运行，仅记录告警；两者都不可用时才会整体暂停。

### DeepSeek 显示已登录，程序仍报未登录

程序的网页自动化使用**独立浏览器配置目录** `storage/browser_profiles/deepseek`，与日常浏览器不共享登录状态：

1. 必须从面板「打开登录窗口」弹出的窗口登录，而不是在自己的 Edge/Chrome 里登录；
2. 部分站点会拒绝无头浏览器并把访问重定向到登录页。系统设置中 `ai_headless` 默认关闭（使用有头浏览器，自动化窗口位于屏幕外），保持关闭可避免该问题；打开后 DeepSeek 很可能一直显示未登录，需改回关闭并重启程序。

### 网页改版导致选择器失效

日志出现找不到输入框/发送按钮/回复区域。可在系统设置中覆盖 `deepseek_selectors` 或 `doubao_selectors`（JSON 对象）。Provider 的具体键以代码中的选择器定义为准；修改后先点「测试」验证，再恢复自动任务。

### 所有 Provider 都失败

日志会列出两个 Provider 的错误。常见原因：网络不可达、页面需要登录、回复超时、选择器失效。任务按 `summary_max_retries` 重试；仍失败则标记 `failed` 并通知管理员。失败的周期可在任务页重试，不会生成假总结。

### 分块任务中断

`summary_chunks` 会持久化每块中间摘要。程序重启后，`running` 的块恢复为 `pending`，已成功的块不会重复调用 AI。若某块持续失败，检查该块消息是否过大或包含触发页面限制的内容。

## 4. QQ 发送

### 没有自动发送

- 群设置 `qq_send_enabled` 是否开启；
- 系统设置 `qq_global_enabled` 是否开启；
- 是否配置了 `qq_default_recipient` 或发送时指定了接收人；
- 手动重新总结（`is_auto=false`）按设计不会自动发送，需要在总结详情点「发送 QQ」。

### 发送失败/重试

`/qq` 查看 `last_error`。任务按指数退避重试；达到上限后为 `failed` 并通知管理员。QQ 发送失败不会重跑 AI，也不会删除总结；修复 NapCat 后可点「重试」。

### 消息被拆成多条

这是预期行为：超过 `qq_message_max_length` 时按段落/行/字符切分，并追加 `(n/N)`。已成功发送的分段会记录在任务 payload 中，重启后从下一段继续。

### 重启时显示发送状态未知

若进程在 `sending` 状态退出，启动恢复会把它标记为 `failed` 并提示「可能已经发送，请人工确认」。这是为了避免重复发送；确认后可手动重试。

## 5. Email

### 未配置或授权失败

- 检查 `QQS_MICROSOFT_CLIENT_ID` 与 `QQS_MICROSOFT_REDIRECT_URI`；
- Azure 应用需允许个人 Microsoft 账号、公共客户端流，并配置 `Mail.Send` 委派权限；
- 点「连接 Outlook」完成交互式授权；回调监听在 `http://localhost:8765`，需与 Azure 配置完全一致；
- 授权失败不会写入源码或日志中的 token。

### 授权过期

任务保持 `queued`，账号状态 `needs_reauth`，管理员收到一次通知（30 分钟冷却）。重新授权后任务自动继续，积压周期按 `email_backfill_periods` 补发。程序不会把过期授权当作发送成功。

### Graph 429 / 5xx

任务进入 `retrying`，`retry_after_at` 按 `Retry-After` 或退避策略设置；到期前不会重复请求。不要手动连续点重试，以免加重限流。

### 结果不确定

连接超时等场景可能已经到达 Graph。`email_retry_uncertain=true` 时会重试，**可能产生重复邮件**；设为 false 则直接失败并提示人工确认。`graph_accepted` 只代表 Graph 返回 202，不代表对方已收到。

### 收件人去重

按 `To > CC > BCC` 顺序去重，同一地址只保留优先级最高的类别。若某收件人消失，检查地址簿联系人是否被停用，或地址大小写/空格是否规范（系统会转小写并去空格）。

### 订阅没有发送

- 订阅与 `email_global_enabled` 是否启用；
- 是否至少有一个 `To`；
- 群是否 `allow_email`，且属于该订阅；
- 有总结未完成时会等待（`email_wait_for_summaries` + `email_pending_grace_minutes`）；
- 每个订阅每周期独立一封，不会因其他订阅失败而合并或跳过。

## 6. 保留、配额与日志

### 配额清理过于激进

检查 `media_quota_bytes`、`media_cleanup_trigger_ratio`、`media_cleanup_target_ratio`。触发比例必须大于目标比例。清理按消息时间从旧到新删除，删除后媒体状态为 `deleted`，数据库记录仍在。

### 日志没有自动删除

这是设计行为。超过 `log_retention_months` 只会通过 QQ 提醒管理员；可在 `/logs` 手动删除。删除前确认不再需要审计。

### 审计与保留时间不符

所有“月”按本地日历月计算，不是固定 30 天；保留清理每个自然月最多自动执行一次，也可在系统设置手动触发。

## 7. 健康检查与诊断命令

```powershell
# 健康检查
Invoke-WebRequest http://127.0.0.1:8080/healthz -UseBasicParsing

# 查看任务状态（只读）
.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect(r'storage/database/qqsummarizer.sqlite3'); print(c.execute('select status,count(*) from summary_tasks group by status').fetchall())"

# 查看数据库 revision
.venv\Scripts\python.exe -m alembic -c alembic.ini current

# 运行测试
.venv\Scripts\python.exe -m pytest -q
```

不要在生产数据库上执行手工 `UPDATE/DELETE`；如需修复数据，先停止程序并备份，再在副本上验证。
