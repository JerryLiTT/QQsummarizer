from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from adapters import ConfigurationFailure, HistoryGap, ModelAPI, OneBot, TemporaryFailure, UncertainDelivery
from codex_model import CodexModel
from content import MAX_WINDOW_CHARS, WorkDeferred, build_summary, delivery_parts, render, window_label
from state import Ledger, Rule


MAX_MODEL_CALLS = 6
DEFAULT_ROSTER_REFRESH = {"enabled": True, "interval_minutes": 15}
MAX_INTERVAL_MINUTES = 525600
MAX_INSTRUCTIONS = 2000
GROUP_ID = re.compile(r"^[1-9][0-9]{0,19}$")


def report(line: str) -> None:
    print(line, flush=True)


class Engine:
    def __init__(self, ledger: Ledger, bot: OneBot, model: ModelAPI | CodexModel):
        self.ledger, self.bot, self.model = ledger, bot, model
        self.model_calls = 0

    def run(self, rules: list[Rule], now: int, *, archive_instructions: Callable[[str], str] | None = None) -> int:
        self.model_calls = 0
        self.ledger.recover()
        active = {rule.group_id: rule for rule in rules}
        for rule in active.values():
            self.ledger.enqueue(rule, now)
        jobs = self.ledger.due(set(active), now)
        for job in jobs:
            group_id = job["group_id"]
            rule = active.get(group_id)
            instructions = rule.instructions if rule else ""
            if rule is None and archive_instructions is not None:
                instructions = archive_instructions(group_id)
            self.advance(job, rule, now, instructions=instructions)
        return len(jobs)

    def advance(self, job, current_rule: Rule | None, now: int, *, instructions: str = "") -> None:
        rule = replace(Rule(**json.loads(job["rule_json"])), instructions=instructions)
        if job["state"] in ("pending_fetch", "fetch_retry"):
            self.fetch(job, rule, now)
            job = self.ledger.job(job["id"])
        if job["state"] in ("ready", "ai_retry"):
            self.generate(job, rule, now)
            job = self.ledger.job(job["id"])
        if job["state"] in ("pending_send", "send_retry"):
            if current_rule is None or current_rule.destination != rule.destination:
                self.ledger.update(job["id"], state="send_blocked", note="该周期的投递配置已变更")
            else:
                self.deliver(job, rule, now)

    def fail(self, job, phase: str, err, now: int) -> None:
        attempts = job["attempts"] + 1
        note = str(err)
        if isinstance(err, HistoryGap):
            state, next_at = "history_gap", 0
        elif isinstance(err, UncertainDelivery):
            state, next_at = "send_uncertain", 0
        elif isinstance(err, ConfigurationFailure):
            state, next_at = phase + "_blocked", 0
        else:
            state = phase + "_retry"
            next_at = now + min(3600, 30 * 2 ** min(attempts - 1, 7))
        self.ledger.update(job["id"], state=state, next_at=next_at, note=note, attempts=attempts)
        report(f"job={job['id']} state={state} reason={note}")

    def fetch(self, job, rule: Rule, now: int) -> None:
        self.ledger.update(job["id"], state="fetching")
        try:
            messages = self.bot.collect(rule.group_id, job["start"], job["end"])
            if sum(len(item["text"]) for item in messages) > MAX_WINDOW_CHARS:
                raise HistoryGap("单个周期的文字超出试验处理上限")
        except (HistoryGap, TemporaryFailure, ConfigurationFailure) as error:
            self.fail(job, "fetch", error, now)
            return
        if any(item["has_text"] for item in messages):
            self.ledger.update(
                job["id"], state="ready", input_json=json.dumps(messages, ensure_ascii=False),
                message_count=len(messages), attempts=0, next_at=0, note="",
            )
        elif rule.empty_notice and rule.delivery != "archive":
            result = {"short_summary": "本时段没有文字消息。", "long_summary": "",
                      "focus_points": []}
            self.save(job, rule, result)
        elif job["result_json"] is not None and rule.delivery == "archive":
            self.ledger.update(job["id"], state="archived", note="未找到新的文字消息，已保留原摘要",
                               attempts=0, next_at=0)
            report(f"job={job['id']} state=archived")
        else:
            self.ledger.update(job["id"], state="empty", note="本时段没有文字消息",
                               message_count=len(messages), attempts=0, next_at=0)
            report(f"job={job['id']} state=empty")

    def model_complete(self, instructions: str, content: str) -> str:
        if self.model_calls >= MAX_MODEL_CALLS:
            raise WorkDeferred
        self.model_calls += 1
        return self.model.complete(instructions, content)

    def generate(self, job, rule: Rule, now: int) -> None:
        if self.model_calls >= MAX_MODEL_CALLS:
            return
        self.ledger.update(job["id"], state="generating")
        try:
            result = build_summary(self.ledger, job, rule, json.loads(job["input_json"]), self.model_complete)
        except WorkDeferred:
            self.ledger.update(job["id"], state="ready", next_at=now + 30)
            return
        except (TemporaryFailure, ConfigurationFailure) as error:
            self.fail(job, "ai", error, now)
            return
        self.save(job, rule, result)

    def save(self, job, rule: Rule, result: dict) -> None:
        text = render(rule, job, result)
        state = "archived" if rule.delivery == "archive" else "pending_send"
        parts = None if state == "archived" else delivery_parts(text)
        self.ledger.save_result(job["id"], state=state, result_json=json.dumps(result, ensure_ascii=False),
                                rendered=text, parts_json=parts)
        report(f"job={job['id']} state={state}")

    def deliver(self, job, rule: Rule, now: int) -> None:
        parts = json.loads(job["parts_json"])
        mode, target = rule.destination
        for index in range(job["next_part"], len(parts)):
            self.ledger.update(job["id"], state="sending")
            try:
                self.bot.send(mode, target, parts[index])
            except (TemporaryFailure, ConfigurationFailure, UncertainDelivery) as error:
                self.fail(self.ledger.job(job["id"]), "send", error, now)
                return
            self.ledger.update(job["id"], next_part=index + 1, attempts=0, next_at=0, note="",
                               state="sent" if index + 1 == len(parts) else "pending_send")
        report(f"job={job['id']} state=sent")


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ConfigurationFailure("无法读取 config.json") from None
    if not isinstance(value, dict):
        raise ConfigurationFailure("config.json 应为 JSON 对象")
    return value


def read_credential(location: Path, name: str) -> str:
    credential_dir = Path(os.environ["CREDENTIALS_DIRECTORY"]) if "CREDENTIALS_DIRECTORY" in os.environ else location
    try:
        return (credential_dir / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_start(value) -> int | None:
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is None:
            raise ValueError
        return int(stamp.timestamp())
    except (TypeError, ValueError, OverflowError):
        raise ConfigurationFailure("start_at 应为带时区的日期时间") from None


def instructions_for(policy: dict) -> str:
    value = policy.get("instructions", "")
    if not isinstance(value, str):
        raise ConfigurationFailure("instructions 应为文字")
    return value[:MAX_INSTRUCTIONS]


def archive_instructions_for(config: dict, group_id: str) -> str:
    override = config.get("groups", {}).get(group_id, {})
    if not isinstance(override, dict):
        raise ConfigurationFailure("groups 包含无效的群配置")
    return instructions_for({**config.get("defaults", {}), **override})


def rules_for(config: dict, roster: list[dict], *, include_disabled: bool = False) -> list[Rule]:
    defaults = config.get("defaults", {})
    configured = config.get("groups", {})
    if not isinstance(defaults, dict) or not isinstance(configured, dict):
        raise ConfigurationFailure("defaults 和 groups 应为 JSON 对象")
    groups = roster if config.get("auto_discover", True) else [{"group_id": key} for key in configured]
    result = []
    for group in groups:
        group_id = str(group["group_id"])
        name = str(group.get("title") or group_id)
        override = configured.get(group_id, {})
        if not GROUP_ID.fullmatch(group_id) or not isinstance(override, dict):
            raise ConfigurationFailure("groups 包含无效的群配置")
        policy = {**defaults, **override}
        if not include_disabled and not policy.get("enabled", True):
            continue
        period = policy.get("interval_minutes", 60)
        mode = policy.get("delivery", "archive")
        target = str(policy.get("recipient") or "")
        focus = policy.get("focus", [])
        if type(period) is not int or period <= 0 or period > MAX_INTERVAL_MINUTES:
            raise ConfigurationFailure("总结周期应为正整数分钟，且不超过一年")
        daily_first = policy.get("daily_first_minutes")
        if daily_first is not None and (type(daily_first) is not int or not 0 <= daily_first <= 1439):
            raise ConfigurationFailure("每日第一次总结时间应为 0 到 1439 之间的整数分钟")
        if mode not in ("archive", "group", "private") or (mode == "private" and not GROUP_ID.fullmatch(target)):
            raise ConfigurationFailure("投递方式无效或私聊接收人为空")
        if not isinstance(focus, list) or not all(isinstance(item, str) for item in focus):
            raise ConfigurationFailure("focus 应为文字列表")
        discovered = group.get("discovered_at")
        start = read_start(policy.get("start_at"))
        if start is None:
            start = discovered
        elif discovered is not None and "start_at" not in override:
            start = max(start, discovered)
        result.append(Rule(
            group_id, period, str(policy.get("title") or name)[:200], start,
            tuple(item[:500] for item in focus[:30]),
            mode, target, bool(policy.get("empty_notice", False)),
            instructions_for(policy), daily_first,
        ))
    return result


def roster_refresh_settings(config: dict) -> dict:
    overrides = config.get("roster_refresh", {})
    if not isinstance(overrides, dict):
        raise ConfigurationFailure("群列表刷新设置应为 JSON 对象")
    enabled = overrides.get("enabled", DEFAULT_ROSTER_REFRESH["enabled"])
    period = overrides.get("interval_minutes", DEFAULT_ROSTER_REFRESH["interval_minutes"])
    if type(enabled) is not bool or type(period) is not int or not 1 <= period <= MAX_INTERVAL_MINUTES:
        raise ConfigurationFailure("自动刷新需要开关和 1 到 525600 之间的整数分钟")
    return {"enabled": enabled, "interval_minutes": period}


def roster_for(ledger: Ledger, bot: OneBot, now: int, config: dict | None = None, *,
               force: bool = False) -> list[dict]:
    cached = ledger.get_setting("roster", {"at": 0, "groups": []})
    if not force:
        settings = roster_refresh_settings(config or {})
        last_attempt = ledger.get_setting("roster_refresh_status", cached)["at"]
        if not settings["enabled"] or (last_attempt and now - last_attempt < settings["interval_minutes"] * 60):
            return cached["groups"]
    status = {"at": now, "id": uuid4().hex, "trigger": "manual" if force else "scheduled"}
    try:
        groups = bot.groups()
    except (TemporaryFailure, ConfigurationFailure) as error:
        ledger.set_setting("roster_refresh_status", {**status, "ok": False, "error": str(error)})
        if force:
            raise
        report(f"群列表刷新等待：{error}")
        return cached["groups"]
    found_at = {
        group["group_id"]: group.get("discovered_at", cached["at"])
        for group in cached["groups"]
    }
    groups = [{**group, "discovered_at": found_at.get(group["group_id"], now)} for group in groups]
    ledger.set_settings({
        "roster": {"at": now, "groups": groups},
        "roster_refresh_status": {**status, "ok": True, "count": len(groups)},
    })
    report(f"群列表刷新成功，发现 {len(groups)} 个群")
    return groups


def make_onebot(config: dict, location: Path) -> OneBot:
    return OneBot(str(config.get("onebot_url", "http://127.0.0.1:3000")),
                  read_credential(location, "onebot-token"))


MODEL_SETTINGS = Path("/var/lib/qqsummarizer-model/settings.json")


def make_model(config: dict, location: Path, *, model_settings: Path | None = None) -> ModelAPI | CodexModel:
    settings = config.get("model", {})
    if not isinstance(settings, dict):
        raise ConfigurationFailure("model 应为 JSON 对象")
    addresses = settings.get("connect_addresses", [])
    if not isinstance(addresses, list) or not all(isinstance(address, str) for address in addresses):
        raise ConfigurationFailure("connect_addresses 应为 IP 列表")
    if settings.get("interface") == "codex":
        profile = read_credential(location, "codex-config")
        if not profile and "CREDENTIALS_DIRECTORY" not in os.environ:
            try:
                profile = Path("/var/lib/ai-tools/.codex/config.toml").read_text(encoding="utf-8")
            except OSError:
                pass
        path = model_settings if model_settings is not None else MODEL_SETTINGS
        try:
            override = read_json(path)
        except ConfigurationFailure:
            if path.exists():
                raise ConfigurationFailure("服务器的模型设置无效") from None
            override = {}
        return CodexModel(
            profile, override.get("name", str(settings.get("name") or "")),
            reasoning_effort=override.get("reasoning_effort", "low"),
            api_key=override.get("api_key") or read_credential(location, "ai-api-key") or None,
        )
    return ModelAPI(str(settings.get("base_url", "")), str(settings.get("name", "")),
                    read_credential(location, "ai-api-key"), str(settings.get("interface", "chat")),
                    addresses)


@contextmanager
def execution_lock(state_dir: Path, name: str = "runner.lock", *, wait: bool = False):
    import fcntl

    state_dir.mkdir(parents=True, exist_ok=True)
    flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
    with (state_dir / name).open("a+b") as handle:
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError:
            yield False
        else:
            yield True


def refresh_roster(ledger: Ledger, bot: OneBot, config: dict, state_dir: Path, *,
                   force: bool = False) -> list[dict]:
    with execution_lock(state_dir, "roster.lock", wait=force) as locked:
        if locked:
            return roster_for(ledger, bot, int(time.time()), config, force=force)
        return ledger.get_setting("roster", {"groups": []})["groups"]


def show_status(ledger: Ledger, config: dict) -> None:
    cached = ledger.get_setting("roster", {})
    counts = dict(ledger.db.execute("SELECT state, count(*) FROM jobs GROUP BY state"))
    report(json.dumps({"enabled": bool(config.get("enabled")), "auto_discover": bool(config.get("auto_discover", True)),
                       "groups_discovered": len(cached.get("groups", [])), "jobs": counts,
                       "roster_refresh": roster_refresh_settings(config),
                       "last_roster_refresh": ledger.get_setting("roster_refresh_status")}, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="QQ 群聊定时摘要")
    parser.add_argument("--config-dir", type=Path, default=Path("/etc/qqsummarizer-lite"))
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/qqsummarizer-lite"))
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--status", action="store_true")
    commands.add_argument("--latest", metavar="群号")
    commands.add_argument("--discover", action="store_true")
    commands.add_argument("--retry-blocked", action="store_true")
    args = parser.parse_args()
    try:
        runtime_config = Path(os.environ.get("CREDENTIALS_DIRECTORY", args.config_dir))
        config = read_json(runtime_config / "config.json")
        if args.discover:
            with Ledger(args.state_dir / "summary.sqlite3") as ledger:
                bot = make_onebot(config, args.config_dir)
                refresh_roster(ledger, bot, config, args.state_dir, force=True)
            return 0
        with execution_lock(args.state_dir) as locked:
            if not locked:
                report("已有一轮摘要任务运行，本轮结束")
                return 0
            with Ledger(args.state_dir / "summary.sqlite3") as ledger:
                if args.status:
                    show_status(ledger, config)
                elif args.latest:
                    job = ledger.latest_result(args.latest)
                    if job is None:
                        report("该群暂无已保存的摘要")
                        return 1
                    report(job["rendered"] + "\n\n【详细总结】\n" + json.loads(job["result_json"])["long_summary"])
                elif args.retry_blocked:
                    ledger.retry_blocked()
                    report("配置相关的阻塞任务已重新排队")
                else:
                    discover = config.get("auto_discover", True)
                    if discover or config.get("enabled"):
                        bot = make_onebot(config, args.config_dir)
                        roster = refresh_roster(ledger, bot, config, args.state_dir) if discover else []
                        if config.get("enabled"):
                            model = make_model(config, args.config_dir)
                            rules = rules_for(config, roster)
                            count = Engine(ledger, bot, model).run(
                                rules, int(time.time()),
                                archive_instructions=lambda group_id: archive_instructions_for(config, group_id),
                            )
                            if count:
                                report(f"本轮处理 {count} 个群时间段")
        return 0
    except (TemporaryFailure, ConfigurationFailure) as error:
        report(str(error))
        return 2


if __name__ == "__main__":
    sys.exit(main())
