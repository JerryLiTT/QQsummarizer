from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from qq_summary import ConfigurationFailure, read_json, roster_refresh_settings


CONFIG_PATH = Path("/etc/qqsummarizer-lite/config.json")
STATE_DB = Path("/var/lib/qqsummarizer-lite/summary.sqlite3")
TEMPLATE = Path(__file__).with_suffix(".html")
ROSTER_PATH = "/summary/roster"
SETTINGS_PATH = ROSTER_PATH + "/settings"
REFRESH_PATH = ROSTER_PATH + "/refresh"
SETTINGS_LOCK = Lock()


def attach(page: str) -> str:
    styles, end_styles, content = TEMPLATE.read_text(encoding="utf-8").partition("</style>")
    head = '<meta name="viewport" content="width=device-width, initial-scale=1">' + styles + end_styles
    return page.replace("</head>", head + "\n</head>", 1).replace("</body>", content + "\n</body>", 1)


def saved_roster() -> dict:
    if not STATE_DB.exists():
        return {}
    with closing(sqlite3.connect(STATE_DB.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        return {
            key: json.loads(value)
            for key, value in db.execute(
                "SELECT key, value FROM settings WHERE key IN ('roster', 'roster_refresh_status')"
            )
        }


def send_json(request, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request.send_response(status)
    request.send_header("Content-Type", "application/json; charset=utf-8")
    request.send_header("Content-Length", str(len(body)))
    request.send_header("Cache-Control", "no-store")
    request.send_header("X-Content-Type-Options", "nosniff")
    if status == 401:
        request.send_header("WWW-Authenticate", 'Basic realm="QQ Dashboard"')
    request.end_headers()
    request.wfile.write(body)


def handle_get(request, path: str) -> bool:
    if path != ROSTER_PATH:
        return False
    if not request._authorized(required_password=True):
        request._unauthorized()
        return True
    try:
        settings = roster_refresh_settings(read_json(CONFIG_PATH))
        saved = saved_roster()
        roster = saved.get("roster", {})
        data = {
            "settings": settings,
            "groups": [
                {"group_id": group["group_id"], "title": group.get("title") or group["group_id"]}
                for group in roster.get("groups", [])
            ],
            "last_success_at": roster.get("at"),
            "last_attempt": saved.get("roster_refresh_status"),
        }
    except (ConfigurationFailure, sqlite3.Error, OSError, ValueError):
        send_json(request, 503, {"error": "暂时读不到群列表或刷新设置"})
    else:
        send_json(request, 200, data)
    return True


def write_atomic(path: Path, data: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    file = NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save_settings(value: dict) -> dict:
    if set(value) != {"enabled", "interval_minutes"}:
        raise ConfigurationFailure("需要提供自动刷新开关和刷新间隔")
    settings = roster_refresh_settings({"roster_refresh": value})
    with SETTINGS_LOCK:
        config = read_json(CONFIG_PATH)
        config["roster_refresh"] = settings
        write_atomic(CONFIG_PATH, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return settings


def refresh_now(request) -> None:
    previous = saved_roster().get("roster_refresh_status") or {}
    try:
        subprocess.run(
            ["/usr/bin/systemctl", "start", "qqsummarizer-lite-refresh.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=48,
        )
    except subprocess.CalledProcessError:
        attempt = saved_roster().get("roster_refresh_status") or {}
        error = "刷新服务执行失败"
        if attempt.get("trigger") == "manual" and attempt.get("id") != previous.get("id") and not attempt.get("ok"):
            error = attempt.get("error", error)
        send_json(request, 503, {"error": error})
        return
    send_json(request, 200, {"ok": True})


def handle_post(request, path: str) -> bool:
    if path not in (SETTINGS_PATH, REFRESH_PATH):
        return False
    if not request._authorized(required_password=True):
        request._unauthorized()
        return True
    host = request.headers.get("Host")
    if not host or request.headers.get("Origin") != "https://" + host:
        send_json(request, 403, {"error": "请从当前 HTTPS 控制台提交"})
        return True
    if request.headers.get_content_type() != "application/json":
        send_json(request, 415, {"error": "需要提交 JSON"})
        return True
    try:
        size = int(request.headers.get("Content-Length", "0"))
        if not 0 < size <= 1024:
            raise ValueError
        request.connection.settimeout(5)
        value = json.loads(request.rfile.read(size))
        if not isinstance(value, dict):
            raise ValueError
    except (ValueError, OSError):
        send_json(request, 400, {"error": "请求格式有误"})
        return True

    try:
        if path == SETTINGS_PATH:
            send_json(request, 200, {"settings": save_settings(value)})
        elif value:
            send_json(request, 400, {"error": "立即刷新无需额外参数"})
        else:
            refresh_now(request)
    except ConfigurationFailure as error:
        send_json(request, 400, {"error": str(error)})
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError):
        send_json(request, 503, {"error": "暂时无法完成操作，请稍后重试"})
    return True


VIEWER_PATCHES = (
    (
        "import threading\nimport time\n",
        "import threading\nimport time\n\n"
        "# QQ_SUMMARIZER_PANEL\n"
        "import sys\n"
        "sys.dont_write_bytecode = True\n"
        "sys.path.insert(0, '/opt/qqsummarizer-lite')\n"
        "import summary_panel\n",
    ),
    (
        '    def _authorized(self):\n'
        '        try:\n'
        '            with open(AUTH_FILE, "rb") as fh:\n'
        '                secret = fh.read().strip()\n'
        '        except OSError:\n'
        '            return True\n',
        '    def _authorized(self, *, required_password=False):\n'
        '        try:\n'
        '            with open(AUTH_FILE, "rb") as fh:\n'
        '                secret = fh.read().strip()\n'
        '        except OSError:\n'
        '            return not required_password\n'
        '        if required_password and not secret:\n'
        '            return False\n',
    ),
    (
        '    def do_GET(self):\n        path = self.path.split("?")[0]\n',
        '    def do_GET(self):\n        path = self.path.split("?")[0]\n'
        '        if summary_panel.handle_get(self, path):\n            return\n',
    ),
    (
        '            self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")\n',
        '            page = summary_panel.attach(PAGE) if self._authorized(required_password=True) else PAGE\n'
        '            self._send(page.encode("utf-8"), "text/html; charset=utf-8")\n',
    ),
    (
        '    def log_message(self, *a):\n',
        '    def do_POST(self):\n'
        '        path = self.path.split("?")[0]\n'
        '        if not summary_panel.handle_post(self, path):\n'
        '            self.send_error(404)\n\n'
        '    def log_message(self, *a):\n',
    ),
)


def patch_viewer(path: Path, *, remove: bool) -> None:
    if path.is_symlink():
        raise RuntimeError("QQ 控制台路径是符号链接")
    page = path.read_text(encoding="utf-8")
    installed = "# QQ_SUMMARIZER_PANEL" in page
    if installed == (not remove):
        if installed and any(page.count(enhanced) != 1 for _, enhanced in VIEWER_PATCHES):
            raise RuntimeError("QQ 控制台已修改，无法确认摘要面板代码")
        return
    for original, enhanced in VIEWER_PATCHES:
        old, new = (enhanced, original) if remove else (original, enhanced)
        if page.count(old) != 1:
            raise RuntimeError("QQ 控制台版本不匹配")
        page = page.replace(old, new, 1)
    compile(page, str(path), "exec")
    write_atomic(path, page)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("add", "remove"):
        raise SystemExit("Usage: summary_panel.py add|remove /path/to/snowluma-qr-viewer.py")
    patch_viewer(Path(sys.argv[2]), remove=sys.argv[1] == "remove")
