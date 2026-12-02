# 配置说明

配置分为两层：

1. **部署配置**：`.env` 中 `QQS_` 前缀的环境变量，启动时读取，修改后需重启；
2. **业务配置**：保存在 SQLite 的 `system_config`、群设置、Prompt、关注规则和邮件订阅中，可在管理面板实时修改，无需重启。

业务参数没有硬编码在代码里；管理面板的「系统设置」直接读写 `system_config`。

## 1. 部署配置（`.env`）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `QQS_APP_NAME` | `QQSummarizer` | 应用名称，仅用于展示 |
| `QQS_ENVIRONMENT` | `production` | 运行环境标识 |
| `QQS_HOST` | `127.0.0.1` | 管理面板监听地址；不要改为公网地址 |
| `QQS_PORT` | `8080` | 管理面板端口 |
| `QQS_DATA_DIR` | `storage` | 数据库、媒体、密钥、令牌缓存、浏览器配置的根目录 |
| `QQS_LOG_DIR` | `logs` | 日志目录 |
| `QQS_BOOTSTRAP_ADMIN_USERNAME` | `admin` | 初始管理员用户名，仅在 `users` 表为空时使用 |
| `QQS_BOOTSTRAP_ADMIN_PASSWORD` | 空 | 初始管理员密码；留空则随机生成并写入 `storage/bootstrap_admin_password.txt` |
| `QQS_SESSION_COOKIE_NAME` | `qqs_session` | 会话 Cookie 名称 |
| `QQS_SESSION_TTL_HOURS` | `12` | 会话有效期（小时） |
| `QQS_NAPCAT_WS_URL` | `ws://127.0.0.1:3001` | NapCat OneBot 11 WebSocket 地址 |
| `QQS_NAPCAT_API_BASE` | `http://127.0.0.1:3001` | NapCat HTTP API 地址 |
| `QQS_NAPCAT_ACCESS_TOKEN` | 空 | NapCat access token；项目内置 NapCat 已与 `.env` 同步，不要写入日志或提交到版本库 |
| `QQS_MICROSOFT_CLIENT_ID` | 空 | Azure 公共客户端 Application (client) ID；为空时邮件功能禁用 |
| `QQS_MICROSOFT_REDIRECT_URI` | `http://localhost:8765` | OAuth 回调地址，需与 Azure 应用注册一致 |
| `QQS_MICROSOFT_AUTHORITY` | `https://login.microsoftonline.com/consumers` | 个人 Microsoft 账号租户 |
| `QQS_MICROSOFT_SCOPES` | `Mail.Send offline_access User.Read` | 空格或逗号分隔 |
| `QQS_ENABLE_SCHEDULER` | `true` | 是否启动自动调度循环 |
| `QQS_ENABLE_NAPCAT` | `true` | 是否连接 NapCat；关闭时面板仍可启动 |
| `QQS_TIMEZONE` | `Asia/Shanghai` | 周期与显示使用的时区 |
| `QQS_LOG_LEVEL` | `INFO` | 日志级别 |

`.env` 不应包含数据库密码或 OAuth token；令牌缓存位于 `storage/microsoft/token_cache.dat`，会话签名密钥位于 `storage/secret.key`，两者均不会通过面板或 API 返回。

## 2. 业务配置（管理面板 → 系统设置）

`system_config` 的默认值与含义：

### 常规与调度

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `default_timezone` | `Asia/Shanghai` | 新建邮件账号的默认显示时区；已有账号在 Email 页面单独设置。周期计算固定使用 `QQS_TIMEZONE` |
| `default_summary_period` | `60` | 新建群默认周期（分钟）；周期起点对齐本地零点，例如 90 分钟为 00:00、01:30、03:00… |
| `summary_backfill_days` | `7` | 停机后最多补建多少天的已结束周期（0–365） |
| `scheduler_enabled` | `true` | 自动建任务/发送总开关 |

### 消息采集

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `message_backfill_enabled` | `true` | 自动补采开关；NapCat 在线时每轮调用 `get_group_msg_history` 补齐漏收消息 |
| `message_backfill_interval_minutes` | `5` | 补采间隔（分钟）；最小 1 分钟 |
| `message_backfill_lookback_hours` | `72` | 最多回溯小时数；首次补采空群或长时间停机时用于限制范围 |

补采只处理管理面板中已启用的群，并按 `(group_id, message_id)` 去重；已存在的消息、媒体记录不会被重复写入。补采不依赖 WebSocket，NapCat 已登录但 WS 断开时同样可以工作。每群的水位保存在 `groups.backfill_cursor_at`：首次运行（水位为空）按 `message_backfill_lookback_hours` 全量扫描一次，之后每轮从上次水位继续，重启不会重复全量扫描。

补采只恢复消息，不会自动重算已经成功生成的总结；如果某个周期此前被标记为 `empty`（无消息），补入消息后会自动重置为 `queued`。已经生成过总结的周期需要手动重新总结。

### 总结

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `summary_max_retries` | `2` | 总结任务额外重试次数 |
| `summary_short_target_chars` | `100` | 短总结目标字数 |
| `summary_long_max_chars` | `3000` | 长总结最大字数 |

### AI 浏览器

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `deepseek_url` | `https://chat.deepseek.com/` | DeepSeek 网页地址 |
| `doubao_url` | `https://www.doubao.com/chat/` | 豆包网页地址 |
| `deepseek_max_retries` | `2` | DeepSeek 单次调用额外重试次数 |
| `doubao_max_retries` | `2` | 豆包单次调用额外重试次数 |
| `deepseek_selectors` | `{}` | DeepSeek DOM 选择器覆盖（JSON 对象，页面改版时使用） |
| `doubao_selectors` | `{}` | 豆包 DOM 选择器覆盖 |
| `max_browser_pages` | `4` | AI 网页最大并发页面数 |
| `ai_page_timeout_seconds` | `60` | 页面加载超时 |
| `ai_reply_timeout_seconds` | `240` | 等待回复超时 |
| `ai_reply_stable_seconds` | `3` | 回复文本稳定多久视为完成 |

选择器覆盖可替换的键由各 Provider 定义，常见为 `input`、`send`、`reply`、`login`；填写错误会导致该 Provider 报错并回退到另一个 Provider。

### QQ 发送

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `qq_global_enabled` | `true` | 全局 QQ 发送开关 |
| `qq_default_recipient` | 空 | 默认接收人 QQ 号（纯数字） |
| `qq_message_max_length` | `1500` | 单条 QQ 消息上限；超出时按段落/行/字符切分并追加 `(n/N)` |
| `qq_max_retries` | `3` | QQ 发送额外重试次数 |
| `admin_qq` | 空 | 管理员通知 QQ 号 |
| `notify_failures` | `true` | 失败时通过 QQ 通知管理员 |

### Email

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `email_global_enabled` | `true` | 全局邮件发送开关 |
| `email_max_retries` | `3` | 邮件发送额外重试次数 |
| `email_digest_period_minutes` | `60` | 自动邮件汇总周期（独立于群总结周期） |
| `email_wait_for_summaries` | `true` | 有总结未完成时等待 |
| `email_pending_grace_minutes` | `30` | 最长等待时间；超时按失败状态发送 |
| `email_retry_uncertain` | `true` | Graph 结果不确定时是否重试（可能重复投递） |
| `email_backfill_periods` | `24` | 停机后最多补发多少个自动邮件周期 |
| `email_subject_template` | 见下 | 默认主题模板 |
| `email_body_config` | 见下 | 默认正文显示设置（JSON 对象） |

默认主题模板：

```
【QQ群总结】{total_messages}条消息｜{active_group_count}个有消息的群｜{period_start}-{period_end}
```

可用变量：`total_messages`、`active_group_count`、`period_start`、`period_end`、`period_range`、`date`、`time`、`subscription_name`。未知变量会渲染为空字符串。

正文配置键：`show_short_summary`、`show_long_summary`、`show_focus_points`、`show_media`、`show_senders`、`show_message_count`、`show_period`、`heading_size`、`font_size`、`divider`、`paragraph_spacing`。HTML 与纯文本使用同一份渲染上下文生成。

### 媒体与保留

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `media_quota_bytes` | `193273528320`（180 GB） | 媒体目录配额 |
| `media_cleanup_trigger_ratio` | `0.9` | 达到配额比例触发清理 |
| `media_cleanup_target_ratio` | `0.8` | 清理到该比例以下；必须小于触发比例 |
| `media_max_file_bytes` | `104857600`（100 MB） | 单文件下载上限；**大于等于该值不下载** |
| `media_retention_months` | `2` | 媒体保留月数 |
| `message_retention_months` | `2` | 普通消息保留月数 |
| `task_retention_months` | `6` | 总结/QQ/邮件任务保留月数 |
| `log_retention_months` | `6` | 日志过期提醒阈值（不会自动删除） |
| `disk_min_free_bytes` | `5368709120`（5 GB） | 系统盘最低剩余空间，低于时暂停下载 |

## 3. 群设置

在「群列表 → 群详情」中配置，写入 `groups` 表：

| 字段 | 说明 |
| --- | --- |
| `group_id` / `group_name` | QQ 群号与显示名 |
| `enabled` | 是否收集该群消息 |
| `summary_enabled` | 是否自动生成总结 |
| `summary_period_minutes` | 该群独立周期（分钟），必须 ≥ 1 |
| `priority` | 任务优先级，数值越大越先处理 |
| `include_self_messages` | 是否把自己的消息计入上下文 |
| `qq_send_enabled` | 自动总结成功后是否自动发 QQ |
| `allow_email` | 是否允许进入邮件订阅 |

每个群有独立的 Prompt 版本链（`prompts` / `prompt_versions`）。发布新版本不会修改历史总结；重新总结使用当前版本。关注分类、关键词和自然语言规则分别存储在 `focus_categories`、`focus_keywords`、`focus_rules`，参与上下文构建。

## 4. 邮件订阅

在「Email → 订阅」中配置：

- 订阅包含一个或多个群；每个订阅每个周期独立生成一封邮件，不与其他订阅合并；
- 收件人分 `To`、`CC`、`BCC` 三类；解析时按 `To > CC > BCC` 顺序去重，同一邮箱只出现在优先级最高的类别；
- 收件人可以是地址簿中的联系人，也可直接填写地址；停用地址簿联系人后，引用该联系人的地址会被跳过；
- 主题模板与正文显示可按订阅覆盖全局默认值；
- 每个订阅必须有至少一个 `To` 收件人；只有 CC/BCC 时任务会失败并通知管理员。

## 5. 配置变更生效方式

- `.env`：重启程序后生效；
- 系统设置/群设置/订阅：保存后下一轮调度即生效；例外是 `max_browser_pages`，浏览器池在启动时创建，修改后需重启程序；
- `qq_message_max_length` 只影响之后创建的 QQ 任务，已创建任务保留原分段；
- Prompt、关注规则：下一次总结任务生效；
- 邮件发件账号签名、Reply-To、时区：下一次渲染生效；已有账号的时区在 Email 页面单独设置，新建账号默认取 `default_timezone`。
