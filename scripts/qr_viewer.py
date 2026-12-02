"""Local auto-refreshing QQ login QR viewer for NapCat.

The QR image is rewritten by NapCat roughly every two minutes. Opening the PNG
once guarantees it expires before it can be scanned, so this page polls the
file status and swaps the image whenever NapCat refreshes it.

Only the QR image and its freshness are exposed, on 127.0.0.1 by default.

Usage:
    .venv\\Scripts\\python.exe scripts\\qr_viewer.py [--port 8099]
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
QR_PATH = ROOT / "napcat" / "napcat" / "cache" / "qrcode.png"
ONEBOT_PORT = 3001
FRESH_SECONDS = 100

PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QQ 登录二维码</title>
<style>
  :root { color-scheme: dark; }
  body {
    margin: 0; min-height: 100vh; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 16px;
    background: #16181d; color: #e6e6e6;
    font-family: "Segoe UI", "Microsoft YaHei", sans-serif;
  }
  h1 { margin: 0; font-size: 22px; font-weight: 600; }
  #meta { margin: 0; font-size: 14px; min-height: 20px; }
  #meta.ok { color: #7fd18b; }
  #meta.warn { color: #ffb454; }
  #meta.wait { color: #8ab4f8; }
  .qr-wrap {
    background: #fff; padding: 16px; border-radius: 12px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, .45);
  }
  #qr { display: block; width: 360px; height: 360px; image-rendering: pixelated; }
  .hint { max-width: 460px; margin: 0; font-size: 13px; line-height: 1.7; color: #9aa0a6; text-align: center; }
  code { color: #c8ccd4; }
</style>
</head>
<body>
  <h1>QQ 扫码登录</h1>
  <p id="meta" class="wait">正在读取二维码…</p>
  <div class="qr-wrap"><img id="qr" alt="QQ 登录二维码"></div>
  <p class="hint">
    页面每 1.5 秒自动检查一次，NapCat 刷新二维码后会立即换图；
    请用手机 QQ 扫码并在手机上确认。二维码长时间不更新时脚本会提示重启 NapCat。
  </p>
  <p class="hint">仅监听 <code>127.0.0.1</code>，关闭页面后可用 <code>stop-napcat.ps1</code> 停止查看器。</p>
<script>
  let lastMtime = 0;
  const meta = document.getElementById('meta');
  const qr = document.getElementById('qr');
  async function poll() {
    try {
      const response = await fetch('/status', { cache: 'no-store' });
      const status = await response.json();
      meta.textContent = status.message;
      meta.className = status.state;
      if (status.mtime && status.mtime !== lastMtime) {
        lastMtime = status.mtime;
        qr.src = '/qr.png?t=' + encodeURIComponent(status.mtime);
      }
    } catch (error) {
      meta.textContent = '二维码查看器连接中断，请重新运行 scripts\\\\start-napcat.ps1';
      meta.className = 'warn';
    }
    setTimeout(poll, 1500);
  }
  poll();
</script>
</body>
</html>
"""


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _status() -> dict[str, object]:
    logged_in = _port_open(ONEBOT_PORT)
    if logged_in:
        return {
            "mtime": 0,
            "age_seconds": None,
            "fresh": True,
            "logged_in": True,
            "state": "ok",
            "message": "QQ 已登录，消息采集已恢复，可以关闭此页面。",
        }
    try:
        stat = QR_PATH.stat()
    except OSError:
        return {
            "mtime": 0,
            "age_seconds": None,
            "fresh": False,
            "logged_in": False,
            "state": "wait",
            "message": "等待 NapCat 生成二维码…",
        }
    age = max(0.0, time.time() - stat.st_mtime)
    mtime = stat.st_mtime_ns
    if age <= FRESH_SECONDS:
        return {
            "mtime": mtime,
            "age_seconds": int(age),
            "fresh": True,
            "logged_in": False,
            "state": "ok",
            "message": f"二维码生成于 {time.strftime('%H:%M:%S', time.localtime(stat.st_mtime))}（{int(age)} 秒前）",
        }
    return {
        "mtime": mtime,
        "age_seconds": int(age),
        "fresh": False,
        "logged_in": False,
        "state": "warn",
        "message": f"二维码已 {int(age)} 秒未更新，可能已过期；请重启 NapCat（scripts\\start-napcat.ps1）。",
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/status":
            body = json.dumps(_status(), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
            return
        if path == "/qr.png":
            try:
                body = QR_PATH.read_bytes()
            except OSError:
                self._send(404, b"QR not ready", "text/plain; charset=utf-8")
                return
            self._send(200, body, "image/png")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        self._send(404, b"Not found", "text/plain; charset=utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-refreshing NapCat login QR viewer")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"QR viewer failed to bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    print(f"QR viewer: http://{args.host}:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
