#!/usr/bin/env python3
"""QQ 登录二维码查看器（HTTPS + Basic Auth）+ 远程操作面板。

页面上的按钮会直接在服务器上操作 QQ 客户端（xdotool 模拟点击）：
  · 勾选「自动登录」  → 点击登录卡片上的 ○自动登录 圆圈
  · 点击「登录」      → 点击登录卡片上的 登录 按钮
  · 重新生成二维码    → 重启 QQ 客户端（已有的 /refresh）

接口：
  /              网页（每 2 秒自动刷新二维码 + 按钮 + 实时状态）
  /screen.png    当前二维码图片（需认证）
  /status.json   状态（免认证，只含状态文本）
  /act/<action>  执行操作：auto-login | login（需认证）
  /refresh       重启 QQ 出新码（需认证）
"""
import base64
import hmac
import http.server
import json
import os
import re
import ssl
import subprocess
import threading
import time

# QQ_SUMMARIZER_PANEL
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, os.environ.get('QQ_LITE_MODULE_DIR', '/opt/qqsummarizer-lite'))
import summary_panel
import cloud_bridge

DISPLAY = os.environ.get("DISPLAY", ":99")
CAPTURE_ENABLED = os.environ.get("QQS_ENABLE_QR_CAPTURE") == "1"
RESTART_ENABLED = os.environ.get("QQS_ENABLE_QQ_RESTART") == "1"
HOST = os.environ.get("SNOWLUMA_QR_HOST", "127.0.0.1")
PORT = int(os.environ.get("SNOWLUMA_QR_PORT", "17789"))
OUT_DIR = "/run/snowluma-qr"
PNG = os.path.join(OUT_DIR, "screen.png")
WIN_PNG = os.path.join(OUT_DIR, "win.png")
STATUS_JSON = os.path.join(OUT_DIR, "status.json")
TLS_CERT = "/etc/qqsummarizer-dashboard/tls-cert"
TLS_KEY = "/etc/qqsummarizer-dashboard/tls-key"
AUTH_FILE = "/etc/qqsummarizer-dashboard/console-password"

# QQ 登录窗口两种布局下的控件位置（窗口内相对坐标，实测标定）
POS_RADIO_CARD = (313, 311)   # 账号卡片态 680x440 的 ○自动登录
POS_LOGIN_CARD = (340, 350)   # 账号卡片态的「登录」按钮
POS_RADIO_QR = (110, 367)     # 扫码态 320x460 的 ○自动登录

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>SnowLuma - QQ 登录控制台</title>
<style>
 body{background:#111;color:#ddd;font:14px/1.7 system-ui,sans-serif;margin:0;padding:18px;text-align:center}
 img{width:380px;border-radius:10px;background:#000;border:1px solid #333}
 h3{margin:6px 0}
 .bar{margin:12px 0}
 button{background:#2563eb;color:#fff;border:0;border-radius:6px;padding:9px 16px;font-size:14px;cursor:pointer;margin:5px}
 button.g{background:#0f766e} button.r{background:#b45309}
 #st{color:#93c5fd;font-family:ui-monospace,Consolas,monospace}
 .tip{color:#9ca3af;font-size:13px}
</style></head><body>
<h3>QQ 登录控制台</h3>
<p><img id="q" src="/screen.png?t=0" width="380"></p>
<p id="st">状态读取中…</p>
<div class="bar">
  <button onclick="act('auto-login')">勾选「自动登录」</button>
  <button class="g" onclick="act('login')">点击「登录」</button>
  <button class="r" onclick="refreshQr()">重新生成二维码（重启 QQ）</button>
</div>
<p class="tip">「勾选自动登录」后，QQ 重启会自己登录，不再需要扫码。<br>
新二维码点「重新生成二维码」约 40 秒；扫完若仍停在卡片上，点一次「点击登录」。</p>
<script>
let t=Date.now();
setInterval(()=>{document.getElementById("q").src="/screen.png?t="+(t+=2000);},2000);
setInterval(async()=>{
  try{
    const r=await fetch("/status.json",{cache:"no-store"});
    const s=await r.json();
    document.getElementById("st").textContent=
      "状态: "+s.state+(s.ratio!==undefined?"  二维码对比度:"+s.ratio:"")+(s.pid?"  QQ进程:"+s.pid:"");
  }catch(e){document.getElementById("st").textContent="状态读取失败";}
},2000);
async function act(a){
  const btn=document.querySelector("button[onclick*="+a+"]");
  try{
    const r=await fetch("/act/"+a,{cache:"no-store"});
    const s=await r.json();
    if(btn){btn.textContent = s.ok ? "已执行 ✓" : "未找到登录窗口";}
  }catch(e){ if(btn) btn.textContent="执行失败"; }
}
function refreshQr(){
  const btn=document.querySelector("button.r");
  btn.textContent="正在重启 QQ…";
  fetch("/refresh",{cache:"no-store"}).then(()=>setTimeout(()=>location.reload(),2000));
}
</script></body></html>
"""


def sh(args, timeout=30):
    env = {**os.environ, "DISPLAY": DISPLAY}
    try:
        return subprocess.run(args, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def find_login_window():
    """找 QQ 登录窗口，返回 (id, x, y, w, h, layout)。

    账号卡片态 680x440、扫码态 320x460；登录成功后是聊天主窗口，不匹配。
    """
    out = sh(["xdotool", "search", "--name", "^QQ$"], timeout=10)
    if not out:
        return None
    for wid in out.stdout.decode().split():
        geom = sh(["xdotool", "getwindowgeometry", "--shell", wid], timeout=8)
        if not geom:
            continue
        vals = dict(re.findall(r"(\w+)=([^\n]+)", geom.stdout.decode()))
        try:
            w, h = int(vals.get("WIDTH", 0)), int(vals.get("HEIGHT", 0))
        except ValueError:
            continue
        card = 560 <= w <= 800 and 380 <= h <= 520
        qr = 290 <= w <= 360 and 420 <= h <= 500
        if card or qr:
            return wid, int(vals.get("X", 0)), int(vals.get("Y", 0)), w, h, ("card" if card else "qr")
    return None


def click_at(x, y):
    sh(["xdotool", "mousemove", str(x), str(y)], timeout=10)
    time.sleep(0.4)
    sh(["xdotool", "mousedown", "1"], timeout=10)
    time.sleep(0.15)
    sh(["xdotool", "mouseup", "1"], timeout=10)


def act_auto_login():
    if not CAPTURE_ENABLED:
        return False
    win = find_login_window()
    if not win:
        return False
    wid, x, y, w, h, layout = win
    sh(["xdotool", "windowactivate", str(wid)], timeout=8)
    time.sleep(0.6)
    if layout == "card":
        click_at(x + POS_RADIO_CARD[0], y + POS_RADIO_CARD[1])
    else:
        click_at(x + POS_RADIO_QR[0], y + POS_RADIO_QR[1])
    return True


def act_login():
    if not CAPTURE_ENABLED:
        return False
    win = find_login_window()
    if not win:
        return False
    wid, x, y, w, h, layout = win
    sh(["xdotool", "windowactivate", str(wid)], timeout=8)
    time.sleep(0.6)
    if layout == "card":
        click_at(x + POS_LOGIN_CARD[0], y + POS_LOGIN_CARD[1])
    else:
        # 扫码态没有独立「登录」按钮，只能勾自动登录
        click_at(x + POS_RADIO_QR[0], y + POS_RADIO_QR[1])
    return True


def refresh_qr():
    if not RESTART_ENABLED:
        return False
    try:
        subprocess.run(["systemctl", "restart", "qq.service"], timeout=90,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except Exception:
        return False


def capture_loop():
    os.makedirs(OUT_DIR, exist_ok=True)
    while True:
        try:
            win = find_login_window()
            state = {"state": "live_qr" if win and win[-1] == "qr" else "no_window"}
            with open(STATUS_JSON + ".tmp", "w", encoding="utf-8") as stream:
                json.dump(state, stream)
            os.replace(STATUS_JSON + ".tmp", STATUS_JSON)
            if win:
                path = PNG + ".tmp.png"
                result = sh(["import", "-display", DISPLAY, "-window", win[0], path], timeout=15)
                if result is not None and result.returncode == 0:
                    os.replace(path, PNG)
            else:
                if os.path.exists(PNG):
                    os.unlink(PNG)
        except Exception:
            pass
        time.sleep(2)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "SnowLumaQR/1.2"

    def _authorized(self, *, required_password=False):
        try:
            with open(AUTH_FILE, "rb") as fh:
                secret = fh.read().strip()
        except OSError:
            return False
        if not secret:
            return False
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:]).decode("utf-8", "replace")
        except Exception:
            return False
        user, _, pwd = raw.partition(":")
        return user == "admin" and hmac.compare_digest(pwd.encode(), secret)

    def _unauthorized(self):
        body = b"Unauthorized"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="SnowLuma QR", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        path = self.path.split("?")[0]
        if cloud_bridge.handle_get(self, path):
            return
        if summary_panel.handle_get(self, path):
            return
        if path == "/status.json":
            try:
                with open(STATUS_JSON, "rb") as fh:
                    self._send(fh.read(), "application/json; charset=utf-8")
            except OSError:
                self._json({"state": "unknown"})
            return
        if not self._authorized():
            self._unauthorized()
            return
        if path == "/":
            page = summary_panel.attach(PAGE) if self._authorized(required_password=True) else PAGE
            self._send(page.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/refresh":
            self._json({"ok": refresh_qr()})
            return
        if path.startswith("/act/"):
            action = path.rsplit("/", 1)[-1]
            if action == "auto-login":
                self._json({"ok": act_auto_login(), "action": action})
                return
            if action == "login":
                self._json({"ok": act_login(), "action": action})
                return
            self._json({"ok": False, "error": "unknown action"})
            return
        if path != "/screen.png":
            self.send_error(404)
            return
        try:
            with open(PNG, "rb") as fh:
                data = fh.read()
        except OSError:
            data = b""
        self._send(data, "image/png")

    def do_POST(self):
        path = self.path.split("?")[0]
        if cloud_bridge.handle_post(self, path):
            return
        if not summary_panel.handle_post(self, path):
            self.send_error(404)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    os.makedirs(OUT_DIR, exist_ok=True)
    if CAPTURE_ENABLED:
        threading.Thread(target=capture_loop, daemon=True).start()
    server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(TLS_CERT, TLS_KEY)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
