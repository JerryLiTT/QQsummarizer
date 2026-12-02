#!/usr/bin/env python3
"""Prepare private configuration files for a first Linux installation."""

import argparse
import base64
from contextlib import closing
import getpass
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import sys
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = {"2.4.2", "v2.4.2", "2.4.2-node", "v2.4.2-node"}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def credentials(directory, account=None):
    files = [directory / f"onebot_{account}.json"] if account else sorted(
        path for path in directory.glob("onebot_*.json") if path.stem.removeprefix("onebot_").isdigit()
    )
    if len(files) != 1:
        raise ValueError("需要一个已登录 QQ 账号的 OneBot 配置。请确认 SnowLuma 路径和活动账号。")
    config = read_json(files[0])
    result = []
    for kind, port in (("httpServers", 3000), ("wsServers", 3001)):
        adapters = [item for item in config.get("networks", {}).get(kind, [])
                    if item.get("enable", True) and item.get("port") == port]
        if len(adapters) != 1:
            raise ValueError(f"请在 SnowLuma WebUI 启用端口 {port} 的 OneBot 服务。")
        adapter = adapters[0]
        if adapter.get("host") != "127.0.0.1" or adapter.get("path", "/") not in ("", "/"):
            raise ValueError(f"OneBot {port} 的监听地址应为 127.0.0.1，路径应为 /。")
        if kind == "wsServers" and adapter.get("role", "Universal") != "Universal":
            raise ValueError("OneBot WebSocket 角色应为 Universal。")
        token = adapter.get("accessToken")
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ValueError(f"请为 OneBot {port} 设置非空访问令牌。")
        result.append(token)
    return result


def probe(token, action):
    request = Request("http://127.0.0.1:3000/" + action, data=b"{}", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
    })
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
            payload = json.load(response)
    except (URLError, OSError, ValueError):
        raise ValueError("无法连接本机 SnowLuma HTTP API，请核对 QQ 登录、端口和令牌。") from None
    if not isinstance(payload, dict) or payload.get("retcode") != 0 or not isinstance(payload.get("data"), dict):
        raise ValueError("SnowLuma HTTP API 没有返回有效状态。")
    return payload["data"]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_websocket(token):
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    expected = base64.b64encode(hashlib.sha1(
        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
    ).digest()).decode("ascii")
    try:
        with closing(HTTPConnection("127.0.0.1", 3001, timeout=8)) as connection:
            connection.request("GET", "/", headers={
                "Authorization": "Bearer " + token,
                "Connection": "Upgrade",
                "Upgrade": "websocket",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": key,
            })
            response = connection.getresponse()
            if response.status == 101 and response.getheader("Sec-WebSocket-Accept") == expected:
                return
    except OSError:
        pass
    raise ValueError("无法连接 SnowLuma WebSocket，请核对端口 3001、角色和令牌。")


def https_url(value, field):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.fragment or any(c.isspace() for c in value)):
        raise ValueError(f"{field}需要有效的 HTTPS 地址。")
    return value


def write_private(directory, name, value):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(value + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snowluma-dir", required=True, type=Path)
    parser.add_argument("--qq-uin", type=lambda value: value if value.isascii() and value.isdigit() else "")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    root = args.snowluma_dir.resolve()
    try:
        if args.qq_uin == "":
            raise ValueError("QQ 账号应为数字。")
        http_token, ws_token = credentials(root / "config", args.qq_uin)
        reported = probe(http_token, "get_version_info")
        version = str(reported.get("app_version", ""))
        if version not in VERSIONS:
            raise ValueError(f"当前安装脚本只验证过 SnowLuma 2.4.2，接口报告 {version or '未知'}。")
        if probe(http_token, "get_status").get("online") is not True:
            raise ValueError("请先在 QQ 完成扫码登录。")
        check_websocket(ws_token)
        print(f"SnowLuma {version} 的 HTTP 和 WebSocket 均已连通，QQ 在线。")
        api_key = getpass.getpass("模型 API Key（输入内容不会显示）: ")
        if not api_key or any(c.isspace() for c in api_key):
            raise ValueError("模型 API Key 不能为空或包含空白字符。")
        base_url = https_url(input("Responses API 基础地址 [https://api.openai.com/v1]: ").strip()
                             or "https://api.openai.com/v1", "API 基础地址")
        if "?" in base_url:
            raise ValueError("API 基础地址不能包含查询参数。")
        model = input("供应商支持的模型名称 [gpt-5.4-mini]: ").strip() or "gpt-5.4-mini"
        if len(model) > 128 or not all(c.isascii() and (c.isalnum() or c in "-_.:/") for c in model):
            raise ValueError("模型名称格式无效。")
        subscription = getpass.getpass("Clash/Mihomo HTTPS 订阅链接（直连可留空）: ").strip()
        if subscription:
            https_url(subscription, "代理订阅")
        password = secrets.token_urlsafe(21)
        dashboard = args.output / "qqsummarizer-dashboard"
        worker = args.output / "qqsummarizer-lite"
        write_private(dashboard, "console-password", password)
        write_private(dashboard, "onebot-ws-token", ws_token)
        write_private(worker, "onebot-token", http_token)
        write_private(worker, "ai-api-key", api_key)
        config = read_json(ROOT / "config/worker.example.json")
        config["model"]["name"] = model
        write_private(worker, "config.json", json.dumps(config, ensure_ascii=False, indent=2))
        write_private(worker, "codex-config",
                      f'model = {json.dumps(model)}\nmodel_provider = "qq_summary"\n'
                      '[model_providers.qq_summary]\nname = "QQ Summary"\n'
                      f'base_url = {json.dumps(base_url)}\nwire_api = "responses"')
        if subscription:
            yaml = (ROOT / "config/mihomo.example.yaml").read_text(encoding="utf-8")
            yaml = yaml.replace('"https://subscription.example.invalid/replace-me"', json.dumps(subscription))
            write_private(worker, "mihomo.yaml", yaml.rstrip())
        write_private(worker, "worker.env", "QQS_USE_PROXY=" + ("1" if subscription else "0"))
    except (ValueError, OSError, TypeError, EOFError) as error:
        print(f"配置失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
