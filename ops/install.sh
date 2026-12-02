#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

usage() {
    printf '%s\n' '用法：sudo bash ops/install.sh --snowluma-dir /实际路径/SnowLuma [--qq-uin QQ号]'
}

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
snowluma_dir=
account=()
while (( $# )); do
    case "$1" in
        --snowluma-dir) (( $# >= 2 )) || fail '缺少 SnowLuma 路径'; snowluma_dir=$2; shift 2 ;;
        --qq-uin) (( $# >= 2 )) || fail '缺少 QQ 号'; account=(--qq-uin "$2"); shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; fail "未知参数：$1" ;;
    esac
done
[[ -n "$snowluma_dir" ]] || { usage >&2; exit 1; }
[[ $EUID -eq 0 && -t 0 ]] || fail '请在 Linux 终端使用 sudo 运行，以便交互输入配置。'
# shellcheck source=/dev/null
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(uname -m)" == x86_64 ]] ||
    fail '此安装脚本支持 Ubuntu 24.04 x86_64。'
[[ "$(cat /proc/1/comm)" == systemd ]] || fail '系统需要以 systemd 启动。'

exec 9>/run/lock/qqsummarizer-install.lock
flock -n 9 || fail '另一个 QQSummarizer 安装正在运行。'

app=/opt/qqsummarizer
worker=/opt/qqsummarizer-lite
dashboard_conf=/etc/qqsummarizer-dashboard
worker_conf=/etc/qqsummarizer-lite
model=/var/lib/qqsummarizer-model
unit_dir=/etc/systemd/system
for path in "$app" "$worker" /opt/qqsummarizer-dashboard "$dashboard_conf" "$worker_conf" "$model" \
    /var/lib/qqsummarizer-dashboard /var/lib/qqsummarizer-lite /var/lib/qqsummarizer-proxy; do
    [[ ! -e "$path" && ! -L "$path" ]] || fail "已存在 $path。请在新系统安装，或先备份再按运维指南迁移。"
done
for source in "$repo"/ops/systemd/*; do
    unit=${source##*/}
    [[ "$(systemctl show "$unit" -p LoadState --value 2>/dev/null || true)" == not-found ||
        "$unit" == *@.service ]] || fail "已存在 systemd 单元：$unit"
    for path in "$unit_dir" "/usr/lib/systemd/system" "/run/systemd/system"; do
        [[ ! -e "$path/$unit" && ! -L "$path/$unit" ]] || fail "已存在 $path/$unit"
    done
done
for identity in qqsummarizer-dashboard qqsummarizer-lite qqsummarizer-model; do
    if getent passwd "$identity" >/dev/null || getent group "$identity" >/dev/null; then
        fail "已存在账号或组：$identity"
    fi
done
if ss -Hlt '( sport = :7788 or sport = :17789 or sport = :17890 )' | grep -q .; then
    fail '端口 7788、17789 或 17890 已被占用，请查明用途后再安装。'
fi

scratch=$(mktemp -d)
created=()
identities=()
group_created=0
starting=0
cleanup() {
    local status=$?
    trap - EXIT
    if (( status && ! starting )); then
        for path in "${created[@]}"; do
            rm -rf -- "$path"
        done
        for identity in "${identities[@]}"; do
            userdel -- "$identity" 2>/dev/null || true
        done
        if (( group_created )); then
            groupdel qqsummarizer-model 2>/dev/null || true
        fi
        printf '%s\n' '安装准备失败，已移除本次创建的应用文件。已安装的软件包可用于重试。' >&2
    elif (( status )); then
        printf '%s\n' '服务启动或检查失败。安装文件、配置及数据已保留，请按 docs/troubleshooting.md 排查。' >&2
    fi
    rm -rf -- "$scratch"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

python3 "$repo/ops/configure.py" --snowluma-dir "$snowluma_dir" --output "$scratch" "${account[@]}"

apt-get update
apt-get install -y --no-install-recommends ca-certificates curl gzip npm openssl python3-venv

proxy=0
if [[ -f "$scratch/qqsummarizer-lite/mihomo.yaml" ]]; then
    proxy=1
    asset=mihomo-linux-amd64-compatible-v1.19.20.gz
    curl --fail --location --silent --show-error --retry 2 \
        "https://github.com/MetaCubeX/mihomo/releases/download/v1.19.20/$asset" -o "$scratch/$asset"
    (
        cd "$scratch"
        printf '%s  %s\n' 5e255e9eafd34077d177fc9c22b49c398c6a464b10b7bf3818f61e7179938de1 "$asset" |
            sha256sum --check
    )
    gzip -dc "$scratch/$asset" > "$scratch/mihomo"
    chmod 0755 "$scratch/mihomo"
    "$scratch/mihomo" -t -d "$scratch" -f "$scratch/qqsummarizer-lite/mihomo.yaml"
fi

openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 365 \
    -subj '/CN=QQSummarizer Local' -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' \
    -keyout "$scratch/qqsummarizer-dashboard/tls-key" \
    -out "$scratch/qqsummarizer-dashboard/tls-cert" > /dev/null 2>&1

# Install of application files begins only after the private configuration is ready.
for path in "$app" "$worker"; do
    mkdir -m 0755 -- "$path"
    created+=("$path")
done
install -d -m 0755 "$app/dashboard" "$app/ops"
cp -R -- "$repo/dashboard/app" "$repo/dashboard/alembic.ini" "$repo/dashboard/requirements.txt" "$app/dashboard/"
find "$app/dashboard" -type d -name __pycache__ -prune -exec rm -rf -- {} +
find "$app/dashboard" -type d -exec chmod 0755 {} +
find "$app/dashboard" -type f -exec chmod 0644 {} +
for source in "$repo"/worker/*.py "$repo"/worker/summary_panel.html; do
    [[ "${source##*/}" == test_* ]] || install -m 0644 "$source" "$worker/"
done
install -m 0644 "$repo/ops/qq-viewer.py" "$app/ops/"
install -m 0755 "$repo/ops/with-proxy" "$app/ops/"
if (( proxy )); then
    install -m 0755 "$scratch/mihomo" "$app/ops/"
fi

# Create the virtual environment at its final path so entry-point shebangs stay valid.
(
    umask 022
    python3 -m venv "$app/dashboard/venv"
    "$app/dashboard/venv/bin/python" -m pip --disable-pip-version-check install -r "$app/dashboard/requirements.txt"
    npm install --prefix "$app/codex" --no-audit --no-fund --ignore-scripts --save-exact @openai/codex@0.172.0
    install -d -m 0755 "$app/codex/bin"
    ln -s ../node_modules/.bin/codex "$app/codex/bin/codex"
    "$app/codex/bin/codex" --version
)

for path in "$dashboard_conf" "$worker_conf"; do
    mkdir -m 0700 -- "$path"
    created+=("$path")
    for source in "$scratch/${path##*/}"/*; do
        install -m 0600 "$source" "$path/"
    done
done
groupadd --system qqsummarizer-model
group_created=1
for identity in qqsummarizer-dashboard qqsummarizer-lite; do
    useradd --system --user-group --no-create-home --home-dir "/var/lib/$identity" \
        --shell /usr/sbin/nologin "$identity"
    identities+=("$identity")
done
mkdir -m 0750 -- "$model"
created+=("$model")
chown qqsummarizer-dashboard:qqsummarizer-model "$model"
chmod 2750 "$model"
for source in "$repo"/ops/systemd/*; do
    unit=${source##*/}
    if [[ "$unit" == qqsummarizer-proxy.service ]] && (( ! proxy )); then
        continue
    fi
    install -m 0644 "$source" "$unit_dir/$unit"
    created+=("$unit_dir/$unit")
done

starting=1
systemctl daemon-reload
if (( proxy )); then
    systemctl enable --now qqsummarizer-proxy.service
fi
systemctl enable --now qqsummarizer-dashboard.service
curl --fail --silent --show-error --retry 15 --retry-all-errors --retry-delay 1 --max-time 4 \
    --noproxy '*' --cacert "$dashboard_conf/tls-cert" https://localhost:7788/healthz
printf '\n'
systemctl start qqsummarizer-lite-refresh.service
systemctl enable --now qqsummarizer-lite.timer
printf '%s\n' '面板已启动，群列表已刷新，摘要定时器已启用。' \
    '浏览器地址：https://localhost:7788/ （远程主机请先按安装指南建立 SSH 隧道）' \
    '用户名：admin。用 sudo cat /etc/qqsummarizer-dashboard/console-password 查看初始密码。'
