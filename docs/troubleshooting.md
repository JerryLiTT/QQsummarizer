# 故障排查

先区分是 QQ 没登录、网页打不开、消息没采进来，还是模型没生成。以下命令除 SSH 隧道外，都在服务器上执行。

## 网页打不开

```bash
sudo systemctl status qqsummarizer-dashboard.service snowluma-qr-viewer.service --no-pager
sudo journalctl -u qqsummarizer-dashboard.service -n 80 --no-pager
sudo curl --noproxy '*' --cacert /etc/qqsummarizer-dashboard/tls-cert https://localhost:7788/healthz
```

若最后能返回健康检查 JSON，服务器上的面板已可以响应。检查本机 SSH 隧道窗口是否还开着，浏览器用的是 `https://localhost:7788/` 以及转发端口是否一致。若浏览器报告证书问题，按[安装指南](install.md#7-打开面板并登录)核对指纹。若健康检查也失败，从上方服务日志找报错。修好配置后可重启面板：

```bash
sudo systemctl restart qqsummarizer-dashboard.service
```

安装器显示已保留文件时，确认面板健康后继续执行：

```bash
sudo systemctl start qqsummarizer-lite-refresh.service
sudo systemctl enable --now qqsummarizer-lite.timer
```

如果配置了代理且代理未启动，先处理代理一节。

## QQ 离线或群名单为空

逐项查看。QQ 图形客户端应显示聊天列表。SnowLuma WebUI 的账号应显示已连接。OneBot HTTP 和 WebSocket 应分别监听本机 3000 和 3001，并启用正确令牌。安装器仍提示没有账号配置时，检查传入目录下是否有 `config/onebot_数字QQ号.json`。保留多个账号配置时加 `--qq-uin`。

```bash
sudo ss -ltnp
sudo journalctl -u qqsummarizer-lite-refresh.service -n 50 --no-pager
```

在面板的 **QQ 与采集** 刷新一次。账号在 WebUI 显示连接而面板仍无法读取时，核对保存令牌后是否重启过面板。

## 消息记录没有新消息

先选择自己有权操作的测试群，在群管理中启用采集。随后用普通 QQ 账号发消息并刷新消息列表。确认筛选的群、日期、时区和关键字。消息列表主要反映面板的 WebSocket 采集和补采；摘要 worker 也会通过 OneBot HTTP 拉取摘要周期需要的历史。两边的连接都需要正常。

## 没有首篇摘要

```bash
systemctl list-timers qqsummarizer-lite.timer
sudo journalctl -u qqsummarizer-lite.service -n 100 --no-pager
```

- **没有任务**。先确认该群已启用摘要。手动创建一个包含数条有效消息的已结束时段。
- **任务在等待**。摘要定时器每分钟检查一次。模型超时或暂时限流会按任务状态重试。
- **模型拒绝访问**。核对 API Key、余额、模型名称、推理强度、HTTPS 基础地址以及供应商是否实现 Responses API。面板中的覆盖 Key 优先于安装时写入的 Key。
- **任务完成但面板暂未看到**。等面板同步一轮，并确认选中的群和日期。核对摘要桥接和面板日志。
- **任务显示空周期**。改用包含测试消息的时段后创建新任务。

## 代理问题

```bash
sudo systemctl status qqsummarizer-proxy.service --no-pager
sudo journalctl -u qqsummarizer-proxy.service -n 50 --no-pager
curl --noproxy '' --proxy http://127.0.0.1:17890 -I https://api.openai.com/
```

最后一个命令测试能否从这台机器经代理完成 HTTPS 连接。访问 API 根路径收到 HTTP 错误码也可说明 TLS 已连通。实际模型权限仍要用任务验证。日志可能出现订阅地址、节点或内部连接信息，分享前遮掉它们。

## 登录截图无画面

初次安装默认从 QQ 的图形会话扫码。面板可通过 OneBot HTTP 显示 QQ 在线，即使从未使用截图。想开启截图，需要能访问 QQ 所在的 X11 会话，并按[运维手册](operations.md#可选的登录截图和重启)配置。Wayland 的原生窗口和尺寸不同的 QQ 登录窗口可能无法截图。此时直接进入 QQ 图形会话扫码。
