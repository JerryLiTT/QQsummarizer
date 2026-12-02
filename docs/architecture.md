# 架构与数据

## 各部分怎么配合

1. **腾讯 QQ** 登录账号，保持会话和群访问。
2. **SnowLuma** 提供本机 OneBot 接口。WebSocket 输出实时消息和事件，HTTP 提供群列表、近期历史、文件链接及 QQ 发送。
3. **管理面板** 使用 FastAPI、Jinja、CSS 和原生 JavaScript。它从 WebSocket 采集消息，按配置使用 HTTP 补采和下载元数据，把数据保存在面板 SQLite。
4. **摘要任务** 由 systemd 定时器启动。它通过 OneBot 读取相应时段的消息并调用 Codex。Codex 向模型服务请求短总结、长总结和特别关注。
5. **本机桥接** 从摘要 SQLite 读取任务和归档，接收面板管理请求。面板定期同步摘要并在浏览器里显示。通过桥接还能修改群摘要规则、刷新群名单和处理部分任务管理操作。

QQ 启停由它所在的图形会话管理。摘要、面板和代理均可独立检查。短时 QQ 离线时仍可在面板查看已经入库的内容。

## 默认网络接口

| 接口 | 用途 | 默认监听 |
| --- | --- | --- |
| 面板 HTTPS | 人员访问 | `127.0.0.1:7788` |
| 摘要与 QQ 控制桥接 HTTPS | 仅本机面板后端访问 | `127.0.0.1:17789` |
| SnowLuma OneBot HTTP | 历史、群列表、发送等 | `127.0.0.1:3000` |
| SnowLuma OneBot WebSocket | 实时事件 | `127.0.0.1:3001` |
| Mihomo 可选出口 | 供 Codex 访问模型 | `127.0.0.1:17890` |

远程用户通过 SSH 隧道打开 7788。系统凭据由 systemd 分别提供给服务。启用附件官方直链时，浏览器请求 QQ 发送的有效链接。只有启用了自动缓存的附件才会进入面板服务器的缓存流程。

## 文件放在哪里

| 路径 | 内容 |
| --- | --- |
| `/opt/qqsummarizer/dashboard` | 面板代码和 Python 虚拟环境 |
| `/opt/qqsummarizer/ops`、`/opt/qqsummarizer/codex` | 桥接、代理入口、Codex CLI |
| `/opt/qqsummarizer-lite` | 摘要程序 |
| `/etc/qqsummarizer-dashboard`、`/etc/qqsummarizer-lite` | 私有配置、证书及凭据 |
| `/var/lib/qqsummarizer-dashboard` | 面板 SQLite、日志、缓存、用户及界面设置 |
| `/var/lib/qqsummarizer-lite` | 摘要 SQLite、群列表、任务和归档 |
| `/var/lib/qqsummarizer-model` | 面板保存的模型、推理强度和 Key 覆盖值 |
| `/var/lib/qqsummarizer-proxy` | 可选代理的节点缓存 |

QQ 会话和 SnowLuma 的配置、数据库属于上游软件，请按对应软件保管。备份和恢复方法见[运维手册](operations.md)。
