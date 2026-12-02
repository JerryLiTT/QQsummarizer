# 从零安装 Linux 新版

跟着顺序做。命令块里一行一条命令。看到 `你的用户名`、`服务器地址`、`/实际路径` 时，先替换成自己的值。电脑上打开的终端和服务器上的终端可能是不同窗口。

## 1. 确认机器和账号

在用于运行 QQSummarizer 的机器上打开终端：

```bash
cat /etc/os-release
uname -m
ps -p 1 -o comm=
```

需要看到 Ubuntu `24.04`、`x86_64` 和 `systemd`。登录的 Linux 用户需要能用 `sudo`。服务器还需要能够获取 Ubuntu 软件包和 Python、npm 依赖。启用代理时也需要访问 Mihomo 的 GitHub 下载页和订阅地址。云机需要一个可以操作 QQ 登录窗口的图形会话。

模型 API Key 从你选择的模型供应商取得。如果是 OpenAI 官方 API，默认地址为 `https://api.openai.com/v1`，账号需要单独开通 API 额度。API Key 是一串机密字符，安装时填到终端的隐藏输入。使用其他供应商时，向它确认 HTTPS 基础地址、可用模型名称以及 `/responses` 流式接口支持情况。 [OpenAI API 平台](https://platform.openai.com/api-keys)

## 2. 准备本项目的源码

在安装主机上解压你取得的源码压缩包，或者克隆项目 Git 仓库的 `main` 分支。拿到本地 Git 仓库时，可以请提供方从 `main` 导出源码压缩包。进入解压或克隆出来的目录，确认里面有 `README.md` 和 `ops/install.sh`：

```bash
cd /实际路径/QQSummarizer
ls README.md ops/install.sh
```

如果只看到 `start-all.cmd`，你拿到的是 Windows 旧版。请切换到 `main`。两版区别见[版本说明](versions.md)。

## 3. 安装 Linux QQ 并扫码

打开腾讯下载页，选择 x86_64 的 **deb** 格式。移动到下载目录后，把下面命令的文件名替换成实际下载的名称：

```bash
sudo apt install ./实际下载的QQ文件名.deb
```

在系统应用列表中打开 QQ，或者在图形桌面的终端输入 `qq`。用手机 QQ 扫描客户端上的二维码。登录后应能在 QQ 客户端看到聊天列表。请让客户端继续运行。 [腾讯 Linux QQ 下载](https://im.qq.com/linuxqq/index.shtml)

### 只有 SSH 的云机

可先建立一个私有的 XFCE/VNC 图形会话。以下命令在服务器上以普通用户执行，`tigervncserver` 首次启动会让你设置连接密码：

```bash
sudo apt update
sudo apt install xfce4 tigervnc-standalone-server dbus-x11
tigervncserver -localhost yes -geometry 1280x800 :1 -- xfce
```

在自己的电脑另外打开终端，把下方用户名和地址换成服务器实际值。保持该窗口开启：

```bash
ssh -N -L 5901:127.0.0.1:5901 你的用户名@服务器地址
```

在 VNC 客户端连接 `127.0.0.1:5901`，输入刚才创建的 VNC 密码。进入 XFCE 后在远程桌面里打开 QQ。日常断开 VNC 客户端时，服务器上的桌面会话可以继续运行。服务器重启后重新开启图形会话和 QQ。若发行包对显卡或客户端版本有额外要求，以 SnowLuma 对应发行说明为准。 [SnowLuma 2.4.2 发行说明](https://github.com/XingYunStar/snowluma/releases/tag/v2.4.2)

## 4. 下载并运行 SnowLuma

从发行页的 Assets 下载 `SnowLuma-v2.4.2-linux-x64.tar.gz`。推荐完整版，带自身运行时。压缩包结构若自带顶层目录，解压后以下方含有 `launcher.sh` 的目录为准。让 QQ 和 SnowLuma 由同一个普通 Linux 用户在同一个图形会话内运行。

```bash
mkdir -p "$HOME/apps/snowluma"
tar -xzf /实际下载路径/SnowLuma-v2.4.2-linux-x64.tar.gz -C "$HOME/apps/snowluma"
find "$HOME/apps/snowluma" -name launcher.sh
```

进入 `find` 输出的 `launcher.sh` 所在目录并启动：

```bash
cd "$HOME/apps/snowluma"
chmod +x launcher.sh
./launcher.sh
```

保留启动窗口，查看日志里的 WebUI 地址和初始密码。默认访问地址通常为 `http://127.0.0.1:5099/`。在远程图形桌面里用浏览器打开，或者将 `5099` 用 SSH 转发到自己的电脑。登录后按 WebUI 引导接入刚才打开的 QQ 进程。等待账号显示已连接。 [SnowLuma 2.4.2 官方完整包](https://github.com/XingYunStar/snowluma/releases/tag/v2.4.2)

## 5. 配置 SnowLuma 的 OneBot 接口

在 SnowLuma WebUI 中选择正在用的 QQ 账号，找到 OneBot 网络配置。在已有的服务条目里改参数，缺少条目时点新增。每种服务各保留一条启用的对应端口：

| 项目 | HTTP 服务 | WebSocket 服务 |
| --- | --- | --- |
| 方向 | HTTP Server | WebSocket Server |
| 绑定地址 | `127.0.0.1` | `127.0.0.1` |
| 端口 | `3000` | `3001` |
| 路径 | 根路径 `/` | 根路径 `/` |
| 角色 | 保持默认 | `Universal` |
| 访问令牌 | 启用，并设为一串随机字符 | 启用，并设为一串随机字符 |

已有符合要求的随机令牌可以保留。想自行生成时，在终端运行两次 `openssl rand -hex 24`，分别填入两个服务。点保存并确认服务已启用。账号配置会写到 SnowLuma 根目录里的 `config/onebot_数字QQ号.json`，安装器会读取这份文件，无需再手动传令牌。字段对应关系见[示例](../config/snowluma-onebot.example.json)。

## 6. 运行一次安装命令

回到 QQSummarizer 源码目录。把 SnowLuma 路径改成实际含有 `launcher.sh` 和 `config/` 的目录：

```bash
cd /实际路径/QQSummarizer
sudo bash ops/install.sh --snowluma-dir "$HOME/apps/snowluma"
```

机器保留了多个 OneBot 账号配置时，在安装命令末尾加上 `--qq-uin 实际QQ号码`。安装器会先检查 SnowLuma 版本、QQ 在线状态和 OneBot 两个接口。校验通过后依次询问：

| 提示 | 怎么填 |
| --- | --- |
| 模型 API Key | 粘贴真实 Key，屏幕通常没有字符回显，按回车确认 |
| Responses API 基础地址 | OpenAI 官方 API 直接回车。其他供应商填它提供的 HTTPS 地址，通常以 `/v1` 结尾 |
| 模型名称 | 填供应商支持的准确模型名。直接回车会用安装器显示的默认值 |
| 代理订阅 | 填 Mihomo 可加载的 HTTPS `proxies:` 节点订阅。模型 API 能直连时直接回车 |

看到 `面板已启动，群列表已刷新，摘要定时器已启用` 后继续。若安装器在准备依赖时中断，修好网络后可以重试。如果它提示服务启动失败且文件已保留，按[故障排查](troubleshooting.md)处理。

## 7. 打开面板并登录

同一台 Ubuntu 电脑上直接访问 `https://localhost:7788/`。远程主机则先在你自己的电脑开启隧道：

```bash
ssh -N -L 7788:127.0.0.1:7788 你的用户名@服务器地址
```

终端保持打开，浏览器访问相同的 `https://localhost:7788/`。如果电脑上的 7788 已被占用，把转发命令第一个端口换成 17788，再打开 `https://localhost:17788/`。

安装器生成了本机证书。首次遇到浏览器证书提示时，先在服务器上查看证书的 SHA-256 指纹，与浏览器证书详细信息核对。日常访问可把这张公有证书导入你信任的浏览器或操作系统，具体入口依浏览器而异：

```bash
sudo openssl x509 -in /etc/qqsummarizer-dashboard/tls-cert -noout -fingerprint -sha256
sudo cat /etc/qqsummarizer-dashboard/console-password
```

浏览器里使用账号 `admin` 和第二条命令显示的密码。此密码也是面板与内部桥接服务之间的初始凭据。改网页账号密码与更换桥接密码的区别见[运维手册](operations.md)。

## 8. 确认首条消息和首篇摘要

1. 进入 **概览**，查看 QQ 显示在线、采集显示连接正常。
2. 打开 **群管理**，确认自己的测试群在列表里。必要时到 **QQ 与采集** 刷新群名单。
3. 在自己的测试群产生几条消息，打开 **采集记录 → 消息记录** 检查消息是否出现。
4. 在该群的 **手动总结** 选定包含这些消息的开始和结束时刻，点创建。到 **任务** 查看状态。默认自动摘要每 60 分钟结算一次，手动任务便于马上验证。
5. 任务归档后打开 **摘要**，点击该群检查短总结和长总结。已有的空周期通常不会生成摘要。
6. 若界面没有显示摘要，先看[没有首篇摘要](troubleshooting.md#没有首篇摘要)。
