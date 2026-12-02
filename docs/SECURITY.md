# 安全说明

## 1. 部署边界

- 管理面板默认监听 `127.0.0.1:8080`，定位为**本机或 VPN 内访问**。不要把端口映射到公网，也不要在没有反向代理认证/网络 ACL 的情况下改为 `0.0.0.0`。
- 程序是单实例应用：同一数据库只允许一个进程运行，避免调度器重复执行。
- 数据库、媒体、令牌缓存和会话密钥都在 `QQS_DATA_DIR` 下；操作系统账户权限是最后一道防线。

## 2. 凭据与敏感数据

| 数据 | 位置 | 保护 |
| --- | --- | --- |
| 管理员/用户密码 | `users.password_hash` | scrypt（N=16384, r=8, p=1），随机 salt，常量时间比较 |
| 会话 | Cookie `qqs_session` | HMAC 签名，`HttpOnly`、`SameSite=Lax`；密钥在 `storage/secret.key`（尽力设置 0600） |
| CSRF token | 会话载荷 | 每个会话随机生成；写操作常量时间校验 |
| NapCat access token | `.env` 与 `napcat\napcat\config\onebot11.json` | 仅本机使用；日志过滤器会脱敏；`napcat\` 已被 `.gitignore` 忽略 |
| NapCat 登录态 / 二维码 | `napcat\napcat\cache\`、`napcat\logs\` | 等同于 QQ 登录凭据；仅在项目目录内、不要上传或外发 |
| Microsoft OAuth token | `storage/microsoft/token_cache.dat` | 仅服务端文件，临时文件原子替换并尽力设置 0600；不通过面板/API/日志返回 |
| Microsoft Client ID | `.env` | 非机密，但不应提交到公开仓库 |
| 初始管理员密码 | `storage/bootstrap_admin_password.txt` | 首次成功登录后自动删除；未删除前请手动保护 |

约束：

- 二维码查看器（`scripts\qr_viewer.py`）仅绑定 `127.0.0.1:8099`，只暴露二维码图片和刷新状态；不要改为公网监听或做端口转发，`stop-napcat.ps1` 会一并关闭；
- 不把账号、密码、token、Cookie、会话密钥写入源码、Git、前端响应、普通日志或错误通知；
- 日志过滤器对 `Authorization: Bearer`、`access_token`、`refresh_token`、`password`、`cookie`、`napcat_access_token` 做正则脱敏；这是**兜底**，代码仍不得主动记录敏感值；
- 备份脚本不备份 `.env`、`secret.key`、token 缓存；这些文件丢失后需要重新登录/授权，但不会泄露到备份目录。

## 3. 认证与授权

- 登录失败按 `客户端 IP + 用户名` 计数，5 分钟内 5 次后锁定；限流状态在内存中，进程重启后清空。
- 用户角色只有 `admin` 和 `readonly`：
  - 所有页面读取对已登录用户开放；
  - 配置、群管理、发送、重试、取消、用户管理、日志删除等写操作要求 `admin`；
  - 服务端依赖注入强制校验，不能通过隐藏按钮绕过。
- 修改角色、停用账号或重置密码会递增 `session_version`，使旧会话立即失效。
- 必须至少保留一个启用的管理员；不能停用当前登录账号。
- 会话有效期默认 12 小时；登出会删除 Cookie，但服务端无会话表，已泄露的签名 Cookie 在过期前仍可能有效。发现泄露应立即修改 `secret.key` 并重启，使所有会话失效。

## 4. Web 安全

- 所有状态变更使用 POST，并校验 CSRF（表单 `csrf_token` 或 `X-CSRF-Token`）；`POST /login` 例外。
- 响应头：
  - `Content-Security-Policy`：默认仅允许同源脚本/样式/框架，`object-src 'none'`、`base-uri 'none'`、`frame-ancestors 'self'`；
  - `X-Content-Type-Options: nosniff`；
  - `X-Frame-Options: SAMEORIGIN`；
  - `Referrer-Policy: no-referrer`；
  - `Permissions-Policy` 禁用摄像头、麦克风、定位；
  - 非静态资源 `Cache-Control: no-store`。
- 请求体上限 6 MB。
- 日志下载文件名使用白名单正则并校验路径，防止目录穿越；媒体文件路径在写入/读取前校验必须位于媒体根目录内。
- 模板输出默认转义；邮件正文另行做 HTML 转义。
- 错误页不返回堆栈或内部细节；未处理异常只写入日志。

当前限制：

- 本地部署使用 HTTP，Cookie 未设置 `Secure`；若通过反向代理提供 HTTPS，应在代理层强制 HTTPS，并考虑在代码中启用 `Secure`。
- 没有多因素认证、密码找回、登录验证码；请使用强密码并限制网络访问。
- 登录限流是进程内内存实现，重启后重置，且不跨多实例共享。

## 5. 外部系统安全

### NapCat / OneBot

- 项目内 NapCat 仅监听 `127.0.0.1:3001`，HTTP API 与 WebSocket 共用该端口，并要求 Bearer token；不要改绑 `0.0.0.0` 或暴露到公网。
- NapCat WebUI 默认关闭；如需启用，必须保持 `127.0.0.1` 绑定并设置强 token，不要使用默认端口对外提供服务。
- 配置 access token 时通过 `.env` 提供，不在面板显示明文。
- 机器人能读取群消息并私聊发送；请遵守群成员知情与当地隐私法规。

### AI 网页自动化

- 使用 Playwright 持久化浏览器配置，登录态保存在 `storage/browser_profiles/<provider>`；该目录等同于账号凭据，需限制访问。
- 自动化**不会绕过验证码、风控或登录限制**；需要人工在可见窗口中完成登录。
- 登录失效时暂停自动任务并通知管理员，不会伪造 AI 成功或使用缓存文本冒充新总结。
- 媒体内容不会提交给 AI；Prompt 只包含文本化消息与媒体占位符/统计。

### Microsoft Graph

- 使用 MSAL 公共客户端 + 委派权限 `Mail.Send`，发件地址必须与 OAuth 账号一致；不能伪造 From。
- Token 缓存仅服务端可读；面板只显示授权状态，不返回 token。
- Graph 返回 `202` 仅表示接受请求，**不代表已投递**；程序不会把它展示为“已送达”。
- 401 会暂停邮件发送并要求重新授权；429 遵循 `Retry-After`；结果不确定时按配置决定是否重试，可能产生重复邮件。

## 6. 数据保护与保留

- 普通消息/媒体默认 2 个月，任务默认 6 个月；撤回事件与总结永久保留。这是产品要求，不是可随意缩短的安全默认。
- 日志不会自动删除，超过 6 个月仅提醒管理员手动清理。
- 删除媒体会同步清空数据库中的本地路径；数据库记录保留用于统计与审计。
- SQLite 未加密；如设备可能丢失，应使用 BitLocker 等全盘加密，并限制 `storage/` 的 NTFS ACL。

## 7. 依赖与供应链

- 运行时依赖在 `requirements.txt` 中固定版本；测试依赖在 `requirements-dev.txt` 中固定版本。
- Playwright Chromium 由官方 `playwright install chromium` 下载；离线环境请从可信镜像获取并校验。
- 升级依赖后应运行完整测试，并在管理面板验证 AI 登录、QQ 发送和邮件授权链路。

## 8. 事件响应建议

1. 立即停止程序（`scripts\stop.ps1`），断开管理面板网络访问；
2. 保留 `logs/` 与数据库备份用于调查，不要直接删除；
3. 轮换 NapCat token、Microsoft 客户端密钥/应用、管理员密码；
4. 删除 `storage/secret.key` 使所有会话失效；删除 `storage/microsoft/token_cache.dat` 并重新授权 Outlook；
5. 检查 `audit_events` 中的登录、配置修改和发送记录；
6. 若数据库或媒体包含敏感群聊内容，按组织的数据泄露流程处理。
