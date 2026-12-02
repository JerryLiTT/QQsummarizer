# 运维手册

运维命令在 Ubuntu 主机上执行。平时用面板管理业务配置，只有安装、排查和备份需要 SSH。

## 查看、暂停和恢复

```bash
systemctl status qqsummarizer-dashboard.service snowluma-qr-viewer.service
systemctl list-timers qqsummarizer-lite.timer
sudo journalctl -u qqsummarizer-lite.service -n 80 --no-pager
```

暂停自动摘要及正在运行的一轮任务：

```bash
sudo systemctl stop qqsummarizer-lite.timer
sudo systemctl stop qqsummarizer-lite.service
```

恢复执行：

```bash
sudo systemctl start qqsummarizer-lite.timer
```

要跨重启保持暂停，用 `disable --now` 代替 `stop` 操作定时器。要恢复开机启动，用 `enable --now`。手动任务也可从面板触发摘要服务。服务器重启后的 QQ 和 SnowLuma 跟随各自的启动方式，请先恢复客户端及 OneBot，再检查面板。

## 备份与恢复

备份至少包含 `/etc/qqsummarizer-dashboard`、`/etc/qqsummarizer-lite` 和 `/var/lib/` 下对应的面板、摘要及模型配置目录。先用上节命令暂停定时器和任务，并停止面板与桥接，避免保存到写入中的 SQLite。记下代码版本和哪些服务原本正在运行。

```bash
sudo systemctl stop qqsummarizer-lite.timer qqsummarizer-lite.service
sudo systemctl stop qqsummarizer-dashboard.service snowluma-qr-viewer.service
sudo install -d -m 0700 /root/qqsummarizer-backups
sudo tar -C / -czf /root/qqsummarizer-backups/qqsummarizer-$(date +%F-%H%M).tar.gz \
  etc/qqsummarizer-dashboard etc/qqsummarizer-lite \
  var/lib/qqsummarizer-dashboard var/lib/qqsummarizer-lite var/lib/qqsummarizer-model
sudo systemctl start qqsummarizer-dashboard.service
sudo systemctl start qqsummarizer-lite.timer
```

如果原来暂停了某个服务，继续保持暂停。备份含聊天记录、令牌、API Key、订阅及 TLS 私钥，请加密并限制访问。备份 SnowLuma 配置和 QQ 会话需另按上游说明操作。

恢复前先在相同版本的隔离实例试一次。停机后把压缩档解压到临时目录检查，确认归属和权限，再用选定的备份替换目标环境对应目录。跨机器的系统 UID/GID 可能不同，恢复后需修正目录归属。摘要与面板的历史数据宜从同一个时间点的备份配对恢复。恢复后检查健康接口、主页、历史摘要、群名单和测试任务。

## 已有部署与升级

首装脚本遇到已有同名服务、目录或系统账号会退出。Windows 旧版的数据结构与 Linux 新版不同。先在独立 Ubuntu 主机安装、用测试群核验，再决定是否需要迁移。已有线上部署也先备份，并按自己的发布方式更换应用文件，保留数据库、配置、证书及服务名称。不要在运行中的线上实例直接执行首装脚本。

## 管理员密码和证书

面板账号可在 **设置 → 系统管理 → 用户管理** 修改密码。安装器保存的 `console-password` 同时用于两个内部服务之间的认证。网页密码改完后，系统内部仍用已有桥接凭据。轮换桥接凭据时只修改这一个 root 专用文件，重启桥接和面板让两边一起更新。

默认 TLS 证书有效期一年。续期时保留 `localhost` 和 `127.0.0.1` 的 SAN，将新证书和密钥分别写入 `tls-cert`、`tls-key`，权限保持为 root 专用。重启桥接和面板，再重新核对并导入公有证书。若使用前置反向代理或自有域名，还需独立配置相应域名、外部 TLS 和访问控制。

## 为已装好的直连模式加代理

在新版源码目录运行以下命令。需要能访问下载地址，第一次先运行 `sudo -v` 认证。下载的版本和校验值与安装器一致：

```bash
asset=mihomo-linux-amd64-compatible-v1.19.20.gz
curl -fL "https://github.com/MetaCubeX/mihomo/releases/download/v1.19.20/$asset" -o "$asset"
printf '%s  %s\n' 5e255e9eafd34077d177fc9c22b49c398c6a464b10b7bf3818f61e7179938de1 "$asset" | sha256sum -c
```

看到校验通过后再安装：

```bash
gzip -d "$asset"
sudo install -m 0755 "${asset%.gz}" /opt/qqsummarizer/ops/mihomo
sudo install -m 0600 config/mihomo.example.yaml /etc/qqsummarizer-lite/mihomo.yaml
sudoedit /etc/qqsummarizer-lite/mihomo.yaml
sudo install -m 0644 ops/systemd/qqsummarizer-proxy.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now qqsummarizer-proxy.service
sudoedit /etc/qqsummarizer-lite/worker.env
```

修改 YAML 中的订阅，再在最后打开的文件中将 `QQS_USE_PROXY` 改为 `1`。确认代理运行后发起一项测试摘要。

## 可选的登录截图和重启

首次安装在 QQ 所在图形会话内扫码，即可使用采集和摘要。想从面板查看二维码，需要 QQ 运行在可访问的 **X11** 会话。安装 `xdotool` 与 `imagemagick` 后，从 QQ 同一图形会话的终端执行 `echo "$DISPLAY"` 和 `echo "${XAUTHORITY:-$HOME/.Xauthority}"`，记下显示号及授权文件路径。

```bash
sudo apt install xdotool imagemagick
sudoedit /etc/qqsummarizer-dashboard/qq-viewer.env
```

写入与你环境对应的值。下面是格式示例：

```ini
QQS_ENABLE_QR_CAPTURE=1
DISPLAY=:1
XAUTHORITY=/home/your-user/.Xauthority
```

保存后运行 `sudo systemctl restart snowluma-qr-viewer.service`，在 **QQ 与采集** 里打开截图传输。程序按已知的 QQ 登录窗口布局识别和操作，换 QQ 版本后应在 QQ 图形界面先确认。

只有你已经独立部署并验证了名为 `qq.service` 的 QQ systemd 服务时，才在上述环境文件增加 `QQS_ENABLE_QQ_RESTART=1`。默认安装从图形会话手动启动 QQ，需回到该会话重启。
