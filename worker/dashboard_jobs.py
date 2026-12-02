from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

from qq_summary import (
    ConfigurationFailure, GROUP_ID, MAX_INTERVAL_MINUTES, execution_lock, read_json, read_start, rules_for,
)
from state import DUE_STATES, Ledger


STATE_DIR = Path("/var/lib/qqsummarizer-lite")
MAX_JOB_ID = 2**63 - 1
MAX_COMMAND_BYTES = 1024
JOB_CONFLICT_EXIT = 3
RETRY_STATES = {
    "fetch_retry": "pending_fetch", "fetch_blocked": "pending_fetch", "history_gap": "pending_fetch",
    "ai_retry": "ready", "ai_blocked": "ready",
    "send_retry": "pending_send", "send_blocked": "pending_send",
}


class JobConflict(Exception):
    pass


def valid_group_id(value) -> bool:
    return isinstance(value, str) and GROUP_ID.fullmatch(value) is not None


def epoch(value) -> int:
    if isinstance(value, str):
        value = read_start(value)
    if type(value) is not int or not 1 <= value <= MAX_JOB_ID:
        raise ConfigurationFailure("开始与结束时间应为秒级时间戳或含时区的日期时间")
    return value


def validate(value: dict, now: int) -> dict:
    action = value.get("action")
    if action == "run_due" and set(value) == {"action"}:
        return value
    if action in ("retry", "cancel", "regenerate") and set(value) == {"action", "job_id"}:
        job_id = value["job_id"]
        if type(job_id) is int and 1 <= job_id <= MAX_JOB_ID:
            return value
    if action == "enqueue" and set(value) == {"action", "group_id", "start", "end"}:
        if not valid_group_id(value["group_id"]):
            raise ConfigurationFailure("需要有效的群号")
        start, end = epoch(value["start"]), epoch(value["end"])
        if not start < end <= now or end - start > MAX_INTERVAL_MINUTES * 60:
            raise ConfigurationFailure("只能选择已结束且不超过一年的时间段")
        return {**value, "start": start, "end": end}
    raise ConfigurationFailure("无效的任务操作或参数")


def enqueue(ledger: Ledger, config: dict, group_id: str, start: int, end: int, now: int) -> int:
    existing = ledger.window(group_id, start, end)
    if existing is not None:
        return existing["id"]
    overrides = config.get("groups", {})
    if not isinstance(overrides, dict):
        raise ConfigurationFailure("groups 应为 JSON 对象")
    roster = ledger.get_setting("roster", {}).get("groups", [])
    group = next((group for group in roster if group.get("group_id") == group_id), None)
    if group is None and group_id not in overrides:
        raise JobConflict("未发现该 QQ 群")
    group = group or {"group_id": group_id}
    config = {**config, "groups": {group_id: overrides.get(group_id, {})}}
    rule, = rules_for(config, [group], include_disabled=True)
    if rule.delivery != "archive" and ledger.scheduled_window(rule, start, end, now):
        raise JobConflict("该时间段已保留给自动投递，请先等待计划任务入队")
    return ledger.enqueue_archive(replace(rule, delivery="archive", recipient="", empty_notice=False), start, end)


def apply(ledger: Ledger, config: dict, command: dict, *, now: int) -> int:
    action = command["action"]
    if action == "enqueue":
        return enqueue(ledger, config, command["group_id"], command["start"], command["end"], now)

    job_id = command["job_id"]
    job = ledger.job(job_id)
    if job is None:
        raise JobConflict("找不到该任务")
    current = job["state"]
    if action == "retry" and current in RETRY_STATES:
        ledger.update(job_id, state=RETRY_STATES[current], attempts=0, next_at=0, note="")
    elif action == "cancel" and current == "cancelled":
        return job_id
    elif action == "cancel" and current in (*DUE_STATES, *RETRY_STATES):
        ledger.reset_dashboard_job(job_id, regenerate=False)
    elif action == "regenerate" and current == "archived" and job["result_json"] is not None:
        if json.loads(job["rule_json"]).get("delivery", "archive") != "archive":
            raise JobConflict("只能重新生成已归档的摘要")
        ledger.reset_dashboard_job(job_id, regenerate=True)
    else:
        raise JobConflict("任务当前状态不支持该操作")
    return job_id


def main() -> int:
    try:
        directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
        with (directory / "dashboard-request").open("rb") as request:
            data = request.read(MAX_COMMAND_BYTES + 1)
        if len(data) > MAX_COMMAND_BYTES:
            raise ValueError
        command = json.loads(data)
        if not isinstance(command, dict):
            raise ValueError
        now = int(time.time())
        command = validate(command, now)
        if command["action"] == "run_due":
            raise ValueError
        config = read_json(directory / "config.json") if command["action"] == "enqueue" else {}
        with execution_lock(STATE_DIR, wait=True) as locked:
            if not locked:
                return 2
            with Ledger(STATE_DIR / "summary.sqlite3") as ledger:
                ledger.recover()
                apply(ledger, config, command, now=now)
    except JobConflict as error:
        print(str(error), flush=True)
        return JOB_CONFLICT_EXIT
    except (ConfigurationFailure, KeyError, OSError, RecursionError, sqlite3.Error, ValueError):
        print("无法处理任务控制请求", flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
