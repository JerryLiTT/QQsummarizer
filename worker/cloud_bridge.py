from __future__ import annotations

import ipaddress
import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore
from urllib.parse import parse_qs
from uuid import uuid4

import dashboard_jobs
import summary_panel
from qq_summary import ConfigurationFailure, MAX_INSTRUCTIONS, MAX_INTERVAL_MINUTES, read_json


SNAPSHOT_PATH = "/_dashboard/snapshot"
RULES_PATH = "/_dashboard/rules"
JOBS_PATH = "/_dashboard/jobs"
SYSTEMCTL = "/usr/bin/systemctl"
RUNNER_UNIT = "qqsummarizer-lite.service"
COMMAND_DIR = Path("/run/qqsummarizer-lite-dashboard")
COMMAND_SLOT = BoundedSemaphore(1)
MAX_BODY_BYTES = 224 * 1024
MAX_SNAPSHOT_BYTES = 1024 * 1024
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
HISTORY_PAGE_SIZE = 10
CONTROL_DEFAULTS = {"enabled": True, "interval_minutes": 60, "focus": [], "instructions": "",
                    "daily_first_minutes": None}


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def require_access(request) -> None:
    address = ipaddress.ip_address(request.client_address[0])
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not address.is_loopback or request.headers.get_all("X-QQ-Dashboard") != ["1"]:
        raise RequestError(403, "此接口仅供本机控制台使用")
    if not request._authorized(required_password=True):
        raise RequestError(401, "需要控制台密码")


def text(value, limit: int) -> str:
    return value[:limit].encode("utf-8", "replace").decode("utf-8") if isinstance(value, str) else ""


def valid_interval(value) -> bool:
    return type(value) is int and 1 <= value <= MAX_INTERVAL_MINUTES


def valid_daily_first(value) -> bool:
    return type(value) is int and 0 <= value <= 1439


def policy_view(policy: dict) -> dict:
    view = {}
    if type(policy.get("enabled")) is bool:
        view["enabled"] = policy["enabled"]
    if valid_interval(policy.get("interval_minutes")):
        view["interval_minutes"] = policy["interval_minutes"]
    if valid_daily_first(policy.get("daily_first_minutes")):
        view["daily_first_minutes"] = policy["daily_first_minutes"]
    if isinstance(policy.get("focus"), list):
        view["focus"] = [text(item, 500) for item in policy["focus"][:30] if isinstance(item, str)]
    if isinstance(policy.get("instructions"), str):
        view["instructions"] = text(policy["instructions"], MAX_INSTRUCTIONS)
    return view


def read_object(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


@contextmanager
def read_db():
    path = summary_panel.STATE_DB
    if not path.exists():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def roster_view(db, config: dict, configured: dict) -> list[dict]:
    roster = {}
    if db is not None:
        row = db.execute(
            "SELECT value FROM settings WHERE key='roster' AND length(value)<=1048576",
        ).fetchone()
        roster = (read_object(row[0]) or {}) if row else {}
    groups = {}
    records = roster.get("groups", [])
    if isinstance(records, list):
        for group in records:
            if not isinstance(group, dict) or not dashboard_jobs.valid_group_id(group.get("group_id")):
                continue
            group_id = group["group_id"]
            discovered = group.get("discovered_at", roster.get("at"))
            groups[group_id] = {
                "group_id": group_id,
                "title": text(group.get("title"), 200) or group_id,
                "discovered_at": discovered if type(discovered) is int else None,
            }
    if not config.get("auto_discover", True):
        for group_id, policy in configured.items():
            if dashboard_jobs.valid_group_id(group_id) and isinstance(policy, dict):
                groups.setdefault(group_id, {
                    "group_id": group_id, "title": text(policy.get("title"), 200) or group_id,
                    "discovered_at": None,
                })
    return list(groups.values())


def job_rows(db, *, before_id=None, limit=DEFAULT_PAGE_SIZE, job_id=None, window=None):
    if db is None:
        return ()
    has_archive_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dashboard_archive_jobs'",
    ).fetchone()
    metadata = ", COALESCE(a.is_auto, 1) AS is_auto, COALESCE(a.revision, 1) AS revision"
    join = " LEFT JOIN dashboard_archive_jobs a ON j.id=a.job_id"
    if not has_archive_table:
        metadata, join = ", 1 AS is_auto, 1 AS revision", ""
    statement = (
        "SELECT j.id, j.group_id, j.start, j.end, j.state, j.message_count, j.attempts, j.next_at, "
        "substr(j.note, 1, 1000) AS note, substr(j.rendered, 1, 32768) AS rendered, "
        "CASE WHEN length(j.result_json)<=131072 THEN j.result_json END AS result_json, "
        "CASE WHEN length(j.rule_json)<=65536 THEN j.rule_json END AS rule_json"
        + metadata + " FROM jobs j" + join
    )
    if job_id is not None:
        return db.execute(statement + " WHERE j.id=?", (job_id,))
    if window is not None:
        return db.execute(statement + " WHERE j.group_id=? AND j.start=? AND j.end=?", window)
    if before_id is not None:
        return db.execute(statement + " WHERE j.id<? ORDER BY j.id DESC LIMIT ?", (before_id, limit + 1))
    return db.execute(statement + " ORDER BY j.id DESC LIMIT ?", (limit + 1,))


def result_view(raw: str | None) -> dict | None:
    result = read_object(raw)
    if result is None:
        return None
    focus = []
    points = result.get("focus_points")
    if isinstance(points, list):
        for item in points[:40]:
            if not isinstance(item, dict):
                continue
            source_ids = item.get("source_message_ids")
            focus.append({
                "category": text(item.get("category"), 150), "title": text(item.get("title"), 300),
                "content": text(item.get("content"), 1500), "importance": text(item.get("importance"), 30),
                "source_message_ids": [text(value, 80) for value in source_ids[:80] if isinstance(value, str)]
                if isinstance(source_ids, list) else [],
            })
    return {
        "short_summary": text(result.get("short_summary"), 700),
        "long_summary": text(result.get("long_summary"), 8000),
        "focus_points": focus,
    }


def job_view(row) -> dict:
    view = {key: row[key] for key in ("id", "group_id", "start", "end", "state", "message_count", "attempts", "next_at")}
    rule = read_object(row["rule_json"])
    delivery = rule.get("delivery", "archive") if rule is not None else None
    return {
        **view, "note": text(row["note"], 1000), "rendered": text(row["rendered"], 32768) if row["rendered"] is not None else None,
        "result": result_view(row["result_json"]), "is_auto": bool(row["is_auto"]), "revision": row["revision"],
        "delivery": delivery if delivery in ("archive", "group", "private") else None,
    }


def wire_size(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def previous_results(db, job_id: int, before_revision: int, budget: int) -> tuple[list[dict], int | None]:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dashboard_archive_results'",
    ).fetchone():
        return [], None
    rows = db.execute(
        "SELECT revision, substr(rendered, 1, 32768) AS rendered, "
        "CASE WHEN length(result_json)<=131072 THEN result_json END AS result_json "
        "FROM dashboard_archive_results WHERE job_id=? AND revision<? ORDER BY revision DESC LIMIT ?",
        (job_id, before_revision, HISTORY_PAGE_SIZE + 1),
    )
    results = []
    for row in rows:
        rendered = row["rendered"]
        value = {
            "revision": row["revision"], "result": result_view(row["result_json"]),
            "rendered": text(rendered, 32768) if rendered is not None else None,
        }
        budget -= 2 + wire_size(value)
        if len(results) == HISTORY_PAGE_SIZE or budget < 0:
            if not results:
                raise ConfigurationFailure("该任务的历史摘要超出控制台读取上限")
            return results, results[-1]["revision"]
        results.append(value)
    return results, None


def snapshot(*, before_id=None, limit=DEFAULT_PAGE_SIZE, job_id=None, before_revision=None) -> dict:
    config = read_json(summary_panel.CONFIG_PATH)
    defaults, configured = config.get("defaults", {}), config.get("groups", {})
    if not isinstance(defaults, dict) or not isinstance(configured, dict):
        raise ConfigurationFailure("defaults 和 groups 应为 JSON 对象")
    model = config.get("model")
    model = model if isinstance(model, dict) else {}
    with read_db() as db:
        overrides = {
            group_id: policy_view(policy) for group_id, policy in configured.items()
            if dashboard_jobs.valid_group_id(group_id) and isinstance(policy, dict)
        }
        response = {
            "ok": True, "enabled": bool(config.get("enabled")), "groups": roster_view(db, config, configured),
            "defaults": {**CONTROL_DEFAULTS, **policy_view(defaults)}, "overrides": overrides,
            "model": {"interface": text(model.get("interface"), 80) or "chat", "name": text(model.get("name"), 256)},
            "jobs": [], "next_before_id": None,
        }
        # Reserve bytes for the page cursor and the history keys in an exact lookup.
        size = wire_size(response) + (128 if job_id is not None else 24)
        if size > MAX_SNAPSHOT_BYTES:
            raise ConfigurationFailure("群设置超出控制台读取上限")
        jobs = response["jobs"]
        for row in job_rows(db, before_id=before_id, job_id=job_id, limit=limit):
            job = job_view(row)
            size += 2 + wire_size(job)
            if len(jobs) == limit or size > MAX_SNAPSHOT_BYTES:
                if not jobs:
                    raise ConfigurationFailure("该任务超出控制台读取上限")
                response["next_before_id"] = jobs[-1]["id"]
                break
            jobs.append(job)
        if job_id is not None and jobs:
            job = jobs[0]
            history, cursor = previous_results(db, job_id, before_revision or job["revision"], MAX_SNAPSHOT_BYTES - size)
            job["previous_results"] = history
            job["next_before_revision"] = cursor
        return response


def snapshot_query(request) -> dict:
    query = request.path.partition("?")[2]
    if not query:
        return {}
    try:
        values = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        if "job_id" in values and not set(values) <= {"job_id", "before_revision"}:
            raise ValueError
        if "before_revision" in values and "job_id" not in values:
            raise ValueError
        result = {}
        for key, args in values.items():
            value, = args
            if key not in ("before_id", "limit", "job_id", "before_revision") or not re.fullmatch(r"[1-9][0-9]{0,18}", value):
                raise ValueError
            limit = MAX_PAGE_SIZE if key == "limit" else dashboard_jobs.MAX_JOB_ID
            result[key] = int(value)
            if result[key] > limit:
                raise ValueError
        return result
    except ValueError:
        raise RequestError(400, "无效的分页参数") from None


def read_body(request) -> dict:
    if request.headers.get_content_type() != "application/json":
        raise RequestError(415, "需要提交 JSON")
    lengths = request.headers.get_all("Content-Length", [])
    if (request.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,8}", lengths[0])):
        raise RequestError(400, "需要明确的请求长度")
    size = int(lengths[0])
    if size > MAX_BODY_BYTES:
        raise RequestError(413, "请求正文过大")
    previous_timeout = request.connection.gettimeout()
    try:
        request.connection.settimeout(5)
        data = request.rfile.read(size)
        if len(data) != size:
            raise ValueError
        result = json.loads(data.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, OSError, RecursionError):
        raise RequestError(400, "请求正文格式有误") from None
    finally:
        request.connection.settimeout(previous_timeout)


def save_rule(value: dict) -> dict:
    if set(value) != {"group_id", "rule"} or not dashboard_jobs.valid_group_id(value.get("group_id")):
        raise ConfigurationFailure("需要提供有效的群号和群规则")
    group_id, rule = value["group_id"], value["rule"]
    required = {"enabled", "interval_minutes", "focus"}
    if not isinstance(rule, dict) or not required <= set(rule) <= required | {"instructions", "daily_first_minutes"}:
        raise ConfigurationFailure("需要提供开关、间隔和关注事项")
    if type(rule["enabled"]) is not bool or not valid_interval(rule["interval_minutes"]):
        raise ConfigurationFailure("总结周期应为 1 到 525600 之间的整数分钟")
    if rule.get("daily_first_minutes") is not None and not valid_daily_first(rule["daily_first_minutes"]):
        raise ConfigurationFailure("每日第一次总结时间应为 0 到 1439 之间的整数分钟")
    focus, instructions = rule["focus"], rule.get("instructions", "")
    if (not isinstance(focus, list) or len(focus) > 30
            or not all(isinstance(item, str) and text(item, 500) == item for item in focus)):
        raise ConfigurationFailure("最多配置 30 项关注事项，每项最多 500 字")
    if not isinstance(instructions, str) or text(instructions, MAX_INSTRUCTIONS) != instructions:
        raise ConfigurationFailure("补充要求最多 2000 字")
    with summary_panel.SETTINGS_LOCK:
        config = read_json(summary_panel.CONFIG_PATH)
        configured = config.setdefault("groups", {})
        if not isinstance(configured, dict) or not isinstance(configured.get(group_id, {}), dict):
            raise ConfigurationFailure("群配置格式有误")
        configured[group_id] = {**configured.get(group_id, {}), **rule}
        summary_panel.write_atomic(summary_panel.CONFIG_PATH, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return policy_view(configured[group_id])


def unit_failed(unit: str) -> None:
    command = [SYSTEMCTL, "--no-ask-password"]
    try:
        status = subprocess.run(
            [*command, "show", "--property=ExecMainStatus", "--value", unit],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True, text=True,
        )
        if status.stdout.strip() == str(dashboard_jobs.JOB_CONFLICT_EXIT):
            raise RequestError(409, "找不到该群或任务，或当前状态不支持此操作")
    finally:
        try:
            subprocess.run([*command, "reset-failed", unit], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def dispatch(command: dict) -> None:
    systemctl = [SYSTEMCTL, "--no-ask-password"]
    if command["action"] == "run_due":
        subprocess.run([*systemctl, "--no-block", "start", RUNNER_UNIT], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=True)
        return
    if not COMMAND_SLOT.acquire(blocking=False):
        raise RequestError(503, "已有任务操作正在执行")
    pending = temporary = None
    try:
        directory = COMMAND_DIR.lstat()
        if (not stat.S_ISDIR(directory.st_mode)
                or (os.name == "posix" and
                    (directory.st_uid != os.geteuid() or stat.S_IMODE(directory.st_mode) != 0o700))):
            raise OSError("invalid dashboard command directory")
        token = uuid4().hex
        unit = f"qqsummarizer-lite-dashboard@{token}.service"
        pending = COMMAND_DIR / (token + ".json")
        with NamedTemporaryFile(dir=COMMAND_DIR, delete=False) as spool:
            temporary = Path(spool.name)
            spool.write(json.dumps(command, ensure_ascii=False).encode("utf-8"))
        os.replace(temporary, pending)
        try:
            subprocess.run([*systemctl, "start", unit], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=32, check=True)
        except subprocess.CalledProcessError:
            unit_failed(unit)
            raise
    finally:
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            if pending is not None:
                pending.unlink(missing_ok=True)
        finally:
            COMMAND_SLOT.release()


def change_jobs(value: dict) -> dict:
    command = dashboard_jobs.validate(value, int(time.time()))
    dispatch(command)
    response = {"ok": True}
    if command["action"] != "run_due":
        if command["action"] == "enqueue":
            lookup = {"window": (command["group_id"], command["start"], command["end"])}
        else:
            lookup = {"job_id": command["job_id"]}
            response["job_id"] = command["job_id"]
        try:
            with read_db() as db:
                row = next(iter(job_rows(db, **lookup)), None)
                if row is not None:
                    response.update(job_id=row["id"], job=job_view(row))
        except (OSError, sqlite3.Error):
            pass  # The command has committed, so report success even if a fresh read is unavailable.
    return response


def handle_get(request, path: str) -> bool:
    if path != SNAPSHOT_PATH:
        return False
    try:
        require_access(request)
        response = snapshot(**snapshot_query(request))
    except RequestError as error:
        summary_panel.send_json(request, error.status, {"error": str(error)})
    except (ConfigurationFailure, OSError, sqlite3.Error, ValueError):
        summary_panel.send_json(request, 503, {"error": "暂时读不到摘要状态"})
    else:
        summary_panel.send_json(request, 200, response)
    return True


def handle_post(request, path: str) -> bool:
    if path not in (RULES_PATH, JOBS_PATH):
        return False
    request.close_connection = True
    try:
        require_access(request)
        body = read_body(request)
        response = {"ok": True, "rule": save_rule(body)} if path == RULES_PATH else change_jobs(body)
    except RequestError as error:
        summary_panel.send_json(request, error.status, {"error": str(error)})
    except ConfigurationFailure as error:
        summary_panel.send_json(request, 400, {"error": str(error)})
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError):
        summary_panel.send_json(request, 503, {"error": "暂时无法完成摘要操作，请稍后重试"})
    else:
        summary_panel.send_json(request, 200, response)
    return True
