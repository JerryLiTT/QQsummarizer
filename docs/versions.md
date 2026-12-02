# 版本说明

| | `main` 新版 | `legacy-windows` 旧版 |
| --- | --- | --- |
| 使用场景 | Ubuntu 云主机或桌面长期运行 | Windows 原版工作目录 |
| QQ 接入 | SnowLuma 2.4.2 的 OneBot HTTP 和 WebSocket | Windows NapCat 接入 |
| 安装和运行 | `ops/install.sh` 和 systemd | `start-all.cmd`、`stop-all.cmd`，按原版 README 安装 |
| 摘要 | 独立定时任务、Codex、可选专用代理、面板同步 | 旧版面板调度和摘要实现 |
| 数据 | 面板 SQLite 和摘要 SQLite 分开 | 以 Windows 旧版配置及数据目录为准 |

新版沿用此前 Linux 云端面板与摘要程序的源码基线，新增从空白主机安装所需的配置示例、脚本和文档。安装器适用于独立的新环境。已有使用同名服务和数据目录的部署请先备份并按[运维手册](operations.md)迁移。

克隆时指定新版，使用 `git clone --branch main 仓库地址`。克隆后用 `git branch -a` 查看版本。仓库维护者可用 `git switch legacy-windows` 查看 Windows 代码，也可以用 Git 工作树同时打开两版。旧版源码保留了原来的运行方法，第三方依赖和运行数据需按旧版说明另行准备。
