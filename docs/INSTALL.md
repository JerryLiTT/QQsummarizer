# 安装与升级

本文说明 Windows 上的真实安装、启动、升级和恢复流程。所有命令在项目根目录执行。

## 1. 前置条件

| 依赖 | 要求 |
| --- | --- |
| 操作系统 | Windows 10 / 11，PowerShell 5.1+ |
| Python | 3.11 或更高（安装时勾选 “Add python.exe to PATH”） |
| NapCat | 已登录 QQ 账号，并启用 OneBot 11 的 WebSocket 服务与 HTTP API |
| 浏览器 | Playwright Chromium（安装脚本默认下载） |
| 网络 | 能访问 DeepSeek / 豆包网页；使用邮件时需要访问 Microsoft Graph |

管理面板默认监听 `127.0.0.1:8080`，设计为通过 VPN 或本机访问，**不要直接暴露到公网**。

## 2. 一键安装

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
```

安装脚本会：

1. 检查 Python ≥ 3.11，创建或复用 `.venv`；
2. 安装 `requirements.txt` 中固定版本的依赖（pip 自升级失败时仅警告）；
3. 运行 `python -m playwright install chromium`；
4. 若 `.env` 不存在，从 `.env.example` 复制；
5. 创建 `storage/`、`logs/`、数据库目录、媒体目录、浏览器官网配置目录；
6. 执行 `alembic upgrade head`；
7. 检查关键依赖版本并打印后续步骤。

可用参数：

```powershell
# 同时安装测试依赖
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -WithDevDependencies

# 跳过 Chromium 下载（离线环境；之后可手动补装）
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -SkipPlaywright

# 复用已装好依赖的 .venv（离线/受限网络）
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -SkipDependencies
```

> `-SkipDependencies` 只跳过 pip 安装，仍会执行建目录与迁移。若依赖缺失，依赖检查会报错并停止。

### 手动安装（等价步骤）

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt   # 可选
.venv\Scripts\python.exe -m playwright install chromium
Copy-Item .env.example .env
.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
```

## 3. 配置 `.env`

安装后编辑 `.env`，完整键名与含义见 [配置说明](CONFIGURATION.md)。首次启动前至少确认：

- `QQS_HOST` / `QQS_PORT`：默认 `127.0.0.1:8080`；
- `QQS_BOOTSTRAP_ADMIN_USERNAME` / `QQS_BOOTSTRAP_ADMIN_PASSWORD`：仅当 `users` 表为空时用于创建初始管理员；留空会生成随机密码并写入 `storage/bootstrap_admin_password.txt`；
- `QQS_NAPCAT_WS_URL` / `QQS_NAPCAT_API_BASE`：默认 `ws://127.0.0.1:3001` 与 `http://127.0.0.1:3001`；
- `QQS_NAPCAT_ACCESS_TOKEN`：NapCat 配置了 access token 时必填；
- `QQS_MICROSOFT_CLIENT_ID`：使用邮件时填写 Azure 应用的 Application (client) ID；未填写时邮件功能保持禁用；
- `QQS_MICROSOFT_SCOPES`：空格或逗号分隔，默认 `Mail.Send offline_access User.Read`。

## 4. NapCat 安装与配置

### 4.1 项目内便携版（当前部署）

本项目已在 `napcat\` 安装 NapCat v4.18.41 便携版（内置 Node 22 与 QQ NT 外壳，不依赖系统已安装的 QQ，也不需要管理员权限）：

- 启动入口：`napcat\node.exe napcat\index.js`；
- NapCat 配置：`napcat\napcat\config\onebot11.json`；
- 登录二维码：运行时查看器 `http://127.0.0.1:8099/`（自动刷新），原始文件为 `napcat\napcat\cache\qrcode.png`；
- 运行日志与 PID：`napcat\logs\napcat.out.log`、`napcat.err.log`、`napcat.pid`；
- 访问令牌：已生成并同时写入 `.env` 的 `QQS_NAPCAT_ACCESS_TOKEN` 与 `onebot11.json`；不要把这两个文件提交到 Git 或发给他人。

OneBot 11 已预配置为：在 `127.0.0.1:3001` 上同时提供 HTTP API 与 WebSocket（同一端口），仅接受 Bearer token；NapCat WebUI 已关闭，避免额外管理入口暴露。

首次启动并扫码登录：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-napcat.ps1
```

首次运行时脚本会启动本地二维码查看器并打开 `http://127.0.0.1:8099/`，用手机 QQ 扫码并在手机上确认登录。页面会自动切换到 NapCat 最新生成的二维码，不会因为扫到过期快照而失败；若页面提示二维码长时间未更新，再重启 NapCat。登录成功后 OneBot 11 监听 3001。

停止：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop-napcat.ps1
```

升级 NapCat：先执行 `stop-napcat.ps1`，备份 `napcat\napcat\config\`、`napcat\napcat\cache\` 与 `.env`，再用新版 `NapCat.Shell.Windows.Node.zip` 覆盖解压到 `napcat\`，保留配置和登录缓存后重新启动。升级后确认 `onebot11.json` 仍包含 3001 端口的 HTTP/WS 配置及原 token。

> NapCat 的日志和登录缓存位于 `napcat\`，可能包含临时登录二维码链接，且已被 `.gitignore` 忽略；不要上传或外发这些文件。
>
> NapCat 使用独立的 QQ 登录，建议使用专用机器人账号。若与桌面 QQ 使用同一账号，两个客户端可能互相挤下线。

### 4.2 使用已有 NapCat

1. 在 NapCat 中登录 QQ 账号。
2. 启用 OneBot 11 **WebSocket 服务端**（默认端口 3001），并将地址填入 `QQS_NAPCAT_WS_URL`。
3. 启用 HTTP API（同一端口即可），填入 `QQS_NAPCAT_API_BASE`；程序用它调用 `send_private_msg`、获取媒体下载地址等。
4. 将 NapCat 的 access token 写入 `QQS_NAPCAT_ACCESS_TOKEN`。
5. 在 QQ 中把需要收集的群保持可接收消息状态；机器人账号需在群内。

程序使用 WebSocket 主动连接 NapCat，默认在断开后按 1s → 60s 指数退避重连。

## 5. 启动与停止

先启动 NapCat，再启动主程序；停止时顺序相反：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-napcat.ps1
powershell -ExecutionPolicy Bypass -File scripts\start.ps1

powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
powershell -ExecutionPolicy Bypass -File scripts\stop-napcat.ps1
```

`start.ps1` 会依次检查：PID 文件、SQLite `PRAGMA quick_check`、监听地址、Microsoft Client ID、调度开关、NapCat TCP 可达性、Chromium 可用性与端口占用。检查失败但可继续的情况只警告；端口被占用会拒绝启动。

启动成功后：

- 健康检查：`GET http://127.0.0.1:8080/healthz` 返回 `200`；
- 控制台输出：`logs/console.out.log`、`logs/console.err.log`；
- 应用日志：`logs/qqsummarizer.log`（UTF-8，10 MB × 10 轮转）；
- PID 文件：`storage/qqsummarizer.pid`。

`stop.ps1` 只会终止命令行中包含项目路径且带 `-m app` 的 Python 进程，避免误杀其他程序。

## 6. 升级

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
powershell -ExecutionPolicy Bypass -File scripts\migrate.ps1
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

`migrate.ps1` 在升级前会先调用 `backup.ps1` 备份数据库（数据库存在时），然后执行 `alembic upgrade head`，最后打印当前 revision。迁移失败时脚本会输出恢复步骤。

应用启动时也会自动执行迁移，但生产升级建议先显式运行 `migrate.ps1`，以便先拿到备份。

## 7. 备份与恢复

```powershell
# 默认备份到 storage\backups\qqsummarizer-yyyyMMdd-HHmmss-fff.sqlite3
powershell -ExecutionPolicy Bypass -File scripts\backup.ps1

# 自定义目录
powershell -ExecutionPolicy Bypass -File scripts\backup.ps1 -OutputDirectory D:\backups
```

备份使用 SQLite 在线备份 API，并在完成后执行 `PRAGMA integrity_check`。备份**不包含** `.env`、`storage\secret.key` 和 `storage\microsoft\token_cache.dat`；这些文件需要单独妥善保管，泄露会导致会话/授权被冒用。

恢复步骤：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
Copy-Item <备份文件> storage\database\qqsummarizer.sqlite3 -Force
Remove-Item storage\database\qqsummarizer.sqlite3-wal, storage\database\qqsummarizer.sqlite3-shm -ErrorAction SilentlyContinue
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

媒体文件不包含在数据库备份中；如需完整恢复，请同时备份 `storage\media\`。

## 8. 卸载

停止程序后删除项目目录即可。数据库、媒体、令牌缓存与密钥都在 `storage\` 下；如需保留数据，先备份再删除。
