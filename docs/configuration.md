# 配置手册

安装时填的参数会写到系统目录。先用网页处理日常设置，需要调整连接地址或代理时再登录服务器编辑配置。

## 改模型名、推理强度或 API Key

进入 **设置 → 系统管理 → AI 服务**。填供应商支持的模型名，选择推理强度，保存即可。API Key 留空会保留当前使用的 Key。填新 Key 会为后续任务替换旧 Key。已运行的任务会用启动时读到的设置。保存成功不代表供应商接受该模型，请用测试群跑一次手动摘要。

安装输入的初始 Key 位于 `/etc/qqsummarizer-lite/ai-api-key`。面板保存的覆盖值位于 `/var/lib/qqsummarizer-model/settings.json`，优先于初始 Key。两个位置都是敏感配置。账户余额、可用模型、支持的推理强度由供应商决定。

## 更换模型 API 地址

```bash
sudoedit /etc/qqsummarizer-lite/codex-config
```

修改 `base_url`，以供应商提供的 HTTPS 基础地址为准，不带 `/responses` 路径和查询参数。Codex 会追加接口路径。该地址必须支持 Responses API 的流式响应。默认模型配置示例见 [codex.example.toml](../config/codex.example.toml)。每轮任务启动时会读这份文件。切换供应商时也要更新模型名和 API Key。

Codex CLI 由安装器固定版本安装。摘要任务在独立临时目录启动 Codex，通过受限环境传入 Key，读取模型的完成事件后才归档摘要。群聊内容可能包含不可信的文字，摘要配置限制工具、联网搜索和额外工作目录读取。

## 代理订阅

代理仅用于 **Codex 模型请求**，SnowLuma、QQ 和面板与 OneBot 的本机连接走直连。仓库提供 [Mihomo YAML 示例](../config/mihomo.example.yaml)。

订阅应是一个 HTTPS URL，直接返回含 `proxies:` 节点清单的 YAML。完整 Clash 配置、Base64 节点列表、单个节点链接或只能在特定客户端打开的订阅页面，需要供应商返回适用于 Mihomo HTTP provider 的节点清单。订阅地址经常含账号令牌，请和 API Key 一样保管。

安装时填写了代理订阅，换订阅可执行：

```bash
sudoedit /etc/qqsummarizer-lite/mihomo.yaml
sudo systemctl restart qqsummarizer-proxy.service
sudo systemctl status qqsummarizer-proxy.service --no-pager
```

只改 `proxy-providers.subscription.url` 下面的网址，保留引号和缩进。用测试群再跑一次摘要验证出站。安装时未填订阅的系统默认直连，若以后需要代理，按[运维手册](operations.md#为已装好的直连模式加代理)加入可选组件。

将已装代理的系统临时改为直连，可用 `sudoedit /etc/qqsummarizer-lite/worker.env` 把 `QQS_USE_PROXY` 改为 `0`。下一次摘要任务生效。确认直连可用后，可运行 `sudo systemctl disable --now qqsummarizer-proxy.service`。

## 群和时间

群列表刷新、自动摘要开关、每群周期、关注事项和提示词尽量在网页上操作。底层默认策略在 `/etc/qqsummarizer-lite/config.json`。见 [worker.example.json](../config/worker.example.json)。

初次安装默认自动发现群并按 60 分钟归档。若只想让指定群参与自动摘要，先在配置的 `defaults` 中设 `"enabled": false`，再从面板逐群开启。已有的逐群配置会优先于默认值。暂停所有后台生成可先停止定时器，再按需停工作进程，保留面板采集和数据。

## 轮换 OneBot 令牌

先在 SnowLuma 相应的服务条目更新令牌。HTTP 令牌写入 `/etc/qqsummarizer-lite/onebot-token`，WebSocket 令牌写入 `/etc/qqsummarizer-dashboard/onebot-ws-token`。两个文件只各保存一行令牌，保持 root 所有和权限 `0600`。然后执行：

```bash
sudo systemctl restart qqsummarizer-dashboard.service
sudo systemctl start qqsummarizer-lite-refresh.service
```

## 投递

QQ 私信和邮件是可选项。先在测试群验证归档，再到 **设置 → 投递设置** 选择接收人并检查该群的投递权限。邮件需要额外准备 Microsoft 应用注册和账户授权。新版基本的采集、摘要与归档无需启用邮件。使用已有的 Outlook 部署时，请沿用其授权回调和凭据配置，并先在隔离账号确认；首次安装器只配置 QQ、摘要和代理连接。
