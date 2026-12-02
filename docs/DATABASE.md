# 数据库与保留策略

## 1. 存储位置与连接

- 默认路径：`storage/database/qqsummarizer.sqlite3`（由 `QQS_DATA_DIR` 决定）；
- SQLite，通过 SQLAlchemy 2.x 同步 Session 访问；
- 启动时执行 `PRAGMA foreign_keys=ON`、`journal_mode=WAL`、`synchronous=NORMAL`、`busy_timeout=30000`；
- 时间统一以 **UTC 无时区的 datetime** 写入；展示、周期计算和邮件渲染转换为 `Asia/Shanghai`（或账户配置的时区）。

## 2. 表结构

| 表 | 作用 | 关键约束/索引 |
| --- | --- | --- |
| `groups` | 群配置 | `group_id` 唯一；周期、优先级、各发送开关 |
| `messages` | 群消息正文 | 唯一 `(group_id, message_id)`；`(group_id, message_time)`、`(is_recalled, message_time)`、`(sender_id, message_time)`、`message_time` 索引 |
| `media_files` | 图片/视频/文件元数据与下载状态 | `(group_id, message_id)`、类型、时间、状态索引；不保存语音 |
| `recall_events` | 撤回事件快照 | 永久保留；`recall_time` 索引；保存原文与原始事件 JSON |
| `summary_tasks` | 周期总结任务 | `(status, priority)`、`(group_id, period_start, period_end)`；自动任务有部分唯一索引 |
| `summary_chunks` | 分块中间摘要 | 归属 `summary_tasks`，记录块序号、消息范围、状态 |
| `summaries` | 最终结构化总结 | `(group_id, created_at)`、`(group_id, period_start, period_end)`、`version` 索引 |
| `prompts` / `prompt_versions` | 群 Prompt 及版本链 | 当前版本指针；历史版本不可变 |
| `focus_categories` / `focus_keywords` / `focus_rules` | 关注分类、关键词、规则 | 按群隔离，带启用开关 |
| `qq_send_tasks` | QQ 私聊发送任务 | `summary_id`、`status` 索引；`idempotency_key` |
| `email_accounts` | Outlook 账号状态 | 不保存 token；仅保存 `token_cache_path` 与授权状态 |
| `email_recipients` | 地址簿 | 启用/停用 |
| `email_subscriptions` | 邮件订阅 | 主题模板、正文覆盖、启用状态 |
| `email_subscription_addresses` | 订阅收件人 | `address_type ∈ {to, cc, bcc}` |
| `email_subscription_groups` | 订阅包含的群 | 按创建顺序渲染 |
| `email_send_tasks` | 邮件发送任务 | `status`、`(subscription_id, period_start)` 索引；`idempotency_key` |
| `users` | 管理面板账号 | 角色 `admin` / `readonly`；`session_version` 用于使旧会话失效 |
| `audit_events` | 审计事件 | 登录、配置、发送、清理等 |
| `system_config` | 业务配置键值 | JSON 值；面板与 API 的唯一配置来源 |

### 消息去重与撤回

- 入站消息以 `(group_id, message_id)` 去重；重复推送不会产生副本。
- 撤回事件写入 `recall_events` 后，原消息标记 `is_recalled=1`，原文仍保留在 `messages` 中；总结上下文会以 `[已撤回]` 标记。
- 撤回记录和总结不参与普通消息的保留期删除。

### 媒体状态

`media_files.download_status` 取值：`pending` → `downloaded` / `skipped` / `failed`；配额清理或保留期删除后为 `deleted`，同时清空 `local_path` 与 `stored_filename`。下载中的临时文件使用 `.part` 后缀，成功后原子替换。

单个文件 **大于等于** `media_max_file_bytes`（默认 100 MB）时标记 `skipped`，不会发起下载；语音段直接忽略。

### 任务状态

| 任务 | 状态 |
| --- | --- |
| `summary_tasks` | `queued` → `running` → `success` / `failed` / `empty` |
| `summary_chunks` | `pending` → `running` → `success` / `failed` |
| `qq_send_tasks` | `queued` → `sending` → `sent` / `retrying` / `failed` |
| `email_send_tasks` | `queued` → `sending` → `graph_accepted` / `retrying` / `failed` |

`graph_accepted` 只表示 Graph 返回 `202 Accepted`，**不代表邮件已投递**。QQ 任务使用 `(summary_id, recipient)` 幂等键；邮件自动任务使用订阅、周期与总结版本的组合幂等键。

## 3. 周期与任务生成

- 周期为左闭右开 `[start, end)`，起点按本地零点对齐：`floor((本地时间 - 零点) / 周期分钟)`；
- 当前未结束的周期不会建任务；空周期会生成一个 `empty` 任务，但不创建 `summaries` 记录，也不发送；
- 首个周期在群创建时间与 `now - summary_backfill_days` 之间取较晚者起步；
- 自动任务存在部分唯一索引（仅 `is_auto=1`），重复调度不会重复建任务；手动重新总结允许同一周期存在多个版本。

## 4. 迁移

Alembic 配置位于 `alembic.ini`，迁移脚本位于 `app/database/migrations/versions/`。

```powershell
# 推荐：先备份再迁移
powershell -ExecutionPolicy Bypass -File scripts\migrate.ps1

# 等价手工命令
.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
.venv\Scripts\python.exe -m alembic -c alembic.ini current
```

应用启动时也会自动执行 `upgrade head`。迁移使用 batch 模式以兼容 SQLite 的 ALTER 限制。降级：

```powershell
.venv\Scripts\python.exe -m alembic -c alembic.ini downgrade -1
```

降级前必须先停止程序并备份；跨多个版本降级可能丢失列数据。

## 5. 保留策略

保留清理在调度器中每 6 小时检查一次，但每个自然月只实际执行一次（按本地月份判断），也可在「系统设置」手动触发。

| 数据 | 默认保留 |
| --- | --- |
| 普通消息 | 2 个月（`message_retention_months`） |
| 媒体文件 | 2 个月（`media_retention_months`） |
| 总结任务 / QQ 发送任务 / 邮件发送任务 | 6 个月（`task_retention_months`） |
| 撤回事件 | 永久 |
| 总结 | 永久 |
| 审计事件 | 不自动删除 |
| 日志文件 | 不自动删除；超过 6 个月时通过 QQ 提醒管理员手动清理 |

媒体配额独立于时间保留：每小时检查一次，使用量达到 `media_quota_bytes × media_cleanup_trigger_ratio`（默认 90%）或系统盘剩余空间低于阈值时，按 `message_time` 从旧到新删除已下载文件，直到降到 `media_cleanup_target_ratio`（默认 80%）以下。

删除媒体时同步更新数据库状态，面板不会继续显示可访问的文件；原消息与总结中的媒体统计仍保留。

## 6. 备份

`scripts/backup.ps1` 使用 SQLite 在线备份 API，输出 `<data>/backups/qqsummarizer-时间戳.sqlite3` 并执行完整性检查。数据库使用 WAL 模式，直接复制 `.sqlite3` 文件可能丢失未 checkpoint 的事务，**不要用文件复制替代备份脚本**。

备份不包含：

- `.env`；
- `storage/secret.key`（会话签名密钥）；
- `storage/microsoft/token_cache.dat`（OAuth token 缓存）；
- `storage/media/`（如需完整恢复请单独备份）。

令牌缓存和密钥丢失不会破坏历史数据，但需要重新登录管理面板或重新授权 Outlook。
