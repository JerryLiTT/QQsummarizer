# QQSummarizer

把 QQ 群里的消息按时间整理成摘要。打开网页就能了解 QQ 是否在线、消息有没有采到、哪些群有新摘要，以及任务有没有失败。

新版面向 **Ubuntu 24.04 x86_64**。它包含网页面板、定时摘要任务、SnowLuma 配置示例和安装脚本。Windows 原版保存在同一个仓库的 `legacy-windows` 分支。

## 从哪里开始

- 第一次装，从[安装指南](docs/install.md)开始。它从下载 QQ、扫码登录讲到打开面板和看到第一篇摘要。
- 已装好，打开[功能与操作](docs/features.md)。
- 要改代理、API Key、模型或群设置，打开[配置手册](docs/configuration.md)。
- 页面打不开、没有摘要或显示离线，打开[故障排查](docs/troubleshooting.md)。
- 要理解数据流，打开[架构与数据](docs/architecture.md)。
- 要备份、迁移或恢复，打开[运维手册](docs/operations.md)。
- 想知道新版和旧版有什么区别，打开[版本说明](docs/versions.md)。
- 想修改代码或运行测试，打开[开发指南](docs/development.md)。

## 你需要准备什么

1. 一台支持图形会话的 Ubuntu 24.04 x86_64 电脑或云主机。云主机没有桌面时，安装指南附有远程图形会话的步骤。
2. [腾讯官方 Linux QQ](https://im.qq.com/linuxqq/index.shtml)、一个能扫码登录的 QQ 账号，以及 [SnowLuma 2.4.2 Linux 完整版](https://github.com/XingYunStar/snowluma/releases/tag/v2.4.2)。
3. 一个支持 **Responses API** 的模型 API Key。直连不了模型服务时，再准备一个 Mihomo 可用的 HTTPS 节点订阅。

安装脚本会准备系统依赖、Python 环境、Codex CLI、管理面板、定时任务和本机 HTTPS 证书。填了订阅时，脚本也会安装并配置 Mihomo。

## 安装以后

打开 `https://localhost:7788/`，用 `admin` 和安装时生成的密码登录。远程访问时先建立 SSH 隧道。新版默认自动发现群并将摘要归档到面板。群聊内容会发给你配置的模型服务用于生成摘要，默认的云端归档规则不会把摘要发到 QQ 群。

仓库里的地址、账号和密钥字段都是示例。运行产生的消息、数据库、会话、订阅和凭据保存于安装主机。兼容基线为 SnowLuma 2.4.2、Codex CLI 0.172.0，以及可选的 Mihomo 1.19.20。
