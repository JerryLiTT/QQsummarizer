# 管理面板路由与 API

管理面板是服务端渲染的 HTML 应用，业务操作通过表单 POST 完成，没有对公网开放的 JSON 业务 API。所有响应默认禁用缓存并带 CSP、`X-Content-Type-Options`、`X-Frame-Options` 等安全头。

## 1. 认证与权限

| 项目 | 行为 |
| --- | --- |
| 会话 | HMAC 签名的无状态 Cookie（默认名 `qqs_session`，默认 12 小时） |
| 密码 | scrypt 哈希；初始管理员由启动引导创建 |
| 角色 | `admin`：全部操作；`readonly`：只读页面，写操作返回 403 |
| CSRF | 除 `POST /login` 外，所有 POST 需表单字段 `csrf_token` 或请求头 `X-CSRF-Token`，与会话内 token 做常量时间比较 |
| 登录限流 | 同一 `IP + 用户名` 在 5 分钟内失败 5 次后锁定，返回 429 |
| 未登录 | 页面请求 303 跳转 `/login?next=...`；`/api/*` 返回 401 JSON |
| 审计 | 登录成功/失败、配置修改、发送、重试、取消、清理等写入 `audit_events` |

Cookie 属性：`HttpOnly`、`SameSite=Lax`、`Path=/`。当前部署默认 HTTP + 本地回环，因此未设置 `Secure`；如通过 HTTPS 反向代理访问，应在代理层强制 HTTPS。

## 2. 公共端点

| 方法 | 路径 | 认证 | 说明 |
| --- | --- | --- | --- |
| GET | `/healthz` | 无 | 启动中返回 503；数据库可用时返回 `{"status":"ok","time":...}`；数据库异常返回 503 且不暴露细节 |
| GET | `/favicon.ico` | 无 | 307 跳转静态图标 |
| GET | `/login` | 无 | 登录页 |
| POST | `/login` | 无 | 表单 `username`、`password`、`next`；登录成功写入会话 Cookie |
| POST | `/logout` | 登录 | 需要 CSRF，清除 Cookie |

## 3. 页面与操作

以下 GET 页面需要登录；表中标「管理员」的写操作额外要求 `admin` 角色。所有写操作均需要 CSRF，成功时通常返回 303 重定向并在查询串带 `msg` 或 `err`。

### 仪表盘与状态

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/` | 任意 | 仪表盘：消息/总结/任务统计、NapCat、AI、调度器、配额、OAuth 状态 |
| GET | `/api/status` | 管理员 | 仪表盘快照 + NapCat 连接 + 调度器 + Provider + 配额 + OAuth 状态的 JSON |

`/api/status` 是本项目唯一的 JSON 状态接口，返回中**不包含** token、密钥、密码或消息正文。

### 群与 Prompt

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/groups` | 任意 | 群列表 |
| POST | `/groups` | 管理员 | 新增群（`group_id` 必须为数字） |
| GET | `/groups/{group_pk}` | 任意 | 群详情、周期、关注规则、Prompt 版本、近期总结 |
| POST | `/groups/{group_pk}` | 管理员 | 更新群名称、周期、优先级、各类开关 |
| POST | `/groups/{group_pk}/prompt` | 管理员 | 发布新 Prompt 版本并设为当前 |
| POST | `/groups/{group_pk}/prompt/default` | 管理员 | 用默认模板创建新版本 |
| POST | `/groups/{group_pk}/prompt/{version_id}/current` | 管理员 | 切换当前版本 |
| POST | `/groups/{group_pk}/focus/category` | 管理员 | 新增关注分类 |
| POST | `/groups/{group_pk}/focus/category/{id}/toggle` | 管理员 | 启用/停用分类 |
| POST | `/groups/{group_pk}/focus/category/{id}/delete` | 管理员 | 删除分类 |
| POST | `/groups/{group_pk}/focus/keyword` | 管理员 | 新增关键词 |
| POST | `/groups/{group_pk}/focus/keyword/{id}/toggle` | 管理员 | 启用/停用关键词 |
| POST | `/groups/{group_pk}/focus/keyword/{id}/delete` | 管理员 | 删除关键词 |
| POST | `/groups/{group_pk}/focus/rule` | 管理员 | 新增自然语言规则 |
| POST | `/groups/{group_pk}/focus/rule/{id}/toggle` | 管理员 | 启用/停用规则 |
| POST | `/groups/{group_pk}/focus/rule/{id}/delete` | 管理员 | 删除规则 |
| POST | `/groups/{group_pk}/focus/quick` | 管理员 | 批量快速添加关注项 |
| POST | `/groups/{group_pk}/summarize` | 管理员 | 手动创建总结任务（不自动发送 QQ） |

### 消息、撤回与媒体

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/messages` | 任意 | 消息列表/筛选 |
| GET | `/messages/{message_pk}` | 任意 | 消息详情与原始事件 |
| GET | `/recalls` | 任意 | 撤回记录（永久） |
| GET | `/media` | 任意 | 媒体列表、下载状态、配额 |
| GET | `/media/{media_pk}/file` | 任意 | 下载已保存的媒体文件 |
| POST | `/media/{media_pk}/delete` | 管理员 | 删除媒体文件并更新状态 |
| POST | `/media/{media_pk}/retry` | 管理员 | 重新排队下载失败的媒体 |

### 总结

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/summaries` | 任意 | 总结历史 |
| GET | `/summaries/{summary_pk}` | 任意 | 结构化总结详情、来源消息、版本 |
| POST | `/summaries/{summary_pk}/send-qq` | 管理员 | 手动发送 QQ（可指定接收人） |
| POST | `/summaries/{summary_pk}/regenerate` | 管理员 | 基于当前 Prompt 重新总结，生成新版本；不自动发送 |

### 总结任务

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/tasks` | 任意 | 任务队列与分块状态 |
| POST | `/tasks/{task_id}/retry` | 管理员 | 重新排队 |
| POST | `/tasks/{task_id}/cancel` | 管理员 | 取消未完成任务 |
| POST | `/tasks/enqueue` | 管理员 | 立即扫描并创建到期周期任务 |

### AI

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/ai` | 任意 | Provider 状态、浏览器状态、暂停原因、测试入口 |
| POST | `/ai/{provider}/open-login` | 管理员 | 打开有头浏览器供人工登录（`deepseek` / `doubao`） |
| POST | `/ai/{provider}/check-login` | 管理员 | 检查登录状态；成功后自动恢复暂停 |
| POST | `/ai/resume` | 管理员 | 手动恢复 AI 自动任务 |
| POST | `/ai/browser/start` | 管理员 | 重新启动浏览器池 |
| POST | `/ai/test` | 管理员 | 发送测试 Prompt，验证网页自动化链路 |

### QQ 发送

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/qq` | 任意 | QQ 发送历史与状态 |
| POST | `/qq/send` | 管理员 | 对指定总结手动发送（`summary_id`、`recipient`） |
| POST | `/qq/{task_id}/retry` | 管理员 | 重试 |
| POST | `/qq/{task_id}/cancel` | 管理员 | 取消未发送任务 |

### Email

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/email` | 任意 | 账号、订阅、任务概览 |
| POST | `/email/account` | 管理员 | 保存显示名、Reply-To、签名、时区 |
| POST | `/email/oauth/connect` | 管理员 | 启动 MSAL 交互式授权（本地回调） |
| POST | `/email/oauth/disconnect` | 管理员 | 清除 token 缓存与授权状态 |
| POST | `/email/oauth/verify` | 管理员 | 静默刷新并调用 `/me` 验证 |
| POST | `/email/test` | 管理员 | 发送测试邮件 |
| POST | `/email/recipients` | 管理员 | 新增地址簿联系人 |
| POST | `/email/recipients/{id}` | 管理员 | 修改联系人 |
| POST | `/email/recipients/{id}/toggle` | 管理员 | 启用/停用 |
| POST | `/email/recipients/{id}/delete` | 管理员 | 删除 |
| POST | `/email/subscriptions` | 管理员 | 新建订阅 |
| GET | `/email/subscriptions/{id}` | 任意 | 订阅详情 |
| POST | `/email/subscriptions/{id}` | 管理员 | 更新订阅（群、收件人、模板、正文覆盖） |
| POST | `/email/subscriptions/{id}/toggle` | 管理员 | 启用/停用 |
| GET | `/email/preview` | 任意 | 按订阅与周期预览 |
| GET | `/email/preview-content` | 任意 | 预览 HTML 内容 |
| POST | `/email/send-manual` | 管理员 | 手动发送指定周期 |
| GET | `/email/tasks` | 任意 | 邮件任务列表 |
| GET | `/email/tasks/{id}` | 任意 | 任务详情 |
| GET | `/email/tasks/{id}/content` | 任意 | 已保存的 HTML/纯文本正文 |
| POST | `/email/tasks/{id}/retry` | 管理员 | 重试（不会重跑 AI） |
| POST | `/email/tasks/{id}/cancel` | 管理员 | 取消（`graph_accepted` 不可取消） |

### 系统、用户与日志

| 方法 | 路径 | 角色 | 说明 |
| --- | --- | --- | --- |
| GET | `/settings` | 任意 | 业务配置、部署信息、配额、保留状态 |
| POST | `/settings` | 管理员 | 保存业务配置（未知键拒绝） |
| POST | `/settings/quota/enforce` | 管理员 | 立即执行媒体配额清理 |
| POST | `/settings/retention/run` | 管理员 | 立即执行数据保留清理 |
| GET | `/users` | 管理员 | 用户列表 |
| POST | `/users` | 管理员 | 创建用户（密码 ≥ 10 位） |
| POST | `/users/{id}` | 管理员 | 修改角色/启用状态 |
| POST | `/users/{id}/password` | 管理员 | 重置密码 |
| POST | `/users/{id}/toggle` | 管理员 | 启用/停用 |
| GET | `/logs` | 任意 | 审计事件与日志文件列表 |
| POST | `/logs/delete` | 管理员 | 手动删除过期日志文件 |
| GET | `/logs/download/{name}` | 任意 | 下载日志文件（文件名白名单校验） |

## 4. 错误响应

| 场景 | 页面请求 | `/api/*` 请求 |
| --- | --- | --- |
| 未登录 | 303 → `/login?next=...` | 401 `{"error":"unauthorized"}` |
| 非管理员 | 403 错误页 | 403 JSON |
| CSRF 失败 | 403 错误页 | 403 JSON |
| 参数/配置错误 | 400 错误页或带回 `err` 的 303 | 400 JSON |
| 请求体超过 6 MB | 413 | 413 JSON |
| 未处理异常 | 500 错误页（详情只写日志） | 500 JSON |

页面错误使用统一模板；JSON 错误结构为 `{"error": "...", "detail": "..."}`。

## 5. 与外部系统的接口

| 方向 | 接口 | 说明 |
| --- | --- | --- |
| 入站 | NapCat OneBot 11 WebSocket（`QQS_NAPCAT_WS_URL`） | 消息、撤回事件推送 |
| 出站 | NapCat HTTP API（`QQS_NAPCAT_API_BASE`） | `send_private_msg`、登录信息、媒体下载地址 |
| 出站 | Microsoft Graph `POST /me/sendMail` | 返回 202 视为已接受，不等于已投递 |
| 出站 | Microsoft Graph `GET /me` | 获取发件账号地址与验证授权 |
| 出站 | DeepSeek / 豆包网页 | Playwright 持久化浏览器配置驱动，无官方 API |

外部接口的失败会进入各自任务的重试/暂停状态；不会伪造成功，也不会因发送失败重跑 AI。
