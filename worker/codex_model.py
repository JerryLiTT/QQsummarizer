from __future__ import annotations

import json
import os
import re
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from adapters import ConfigurationFailure, TemporaryFailure, require_endpoint


MODEL_KEY_ENV = "QQ_SUMMARY_MODEL_KEY"
CONFIG_FAILURE = re.compile(
    r"\bHTTP (?:400|401|403|404)\b|\b(?:status|response)\s*(?:code)?[:= ]+(?:401|403|404)\b"
    r"|\b(?:401 Unauthorized|403 Forbidden|404 Not Found)\b"
    r"|unauthorized client|invalid.api.key|insufficient.quota|model.not.found",
    re.IGNORECASE,
)


def run_codex(command: list[str], env: dict, directory: Path, prompt: str) -> subprocess.CompletedProcess:
    try:
        process = subprocess.Popen(
            command, cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", start_new_session=True,
        )
    except OSError:
        raise ConfigurationFailure("无法启动服务器上的 Codex 模型客户端") from None
    with process:
        try:
            stdout, stderr = process.communicate(prompt, timeout=52)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
            raise TemporaryFailure("Codex 模型请求超时") from None
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


class CodexModel:
    def __init__(self, profile: str, model: str = "", *,
                 reasoning_effort: str = "low", api_key: str | None = None):
        try:
            import tomllib
        except ImportError:
            raise ConfigurationFailure("Codex 模型接入需要 Python 3.11 或更高版本") from None
        try:
            settings = tomllib.loads(profile)
            selected = settings["model_providers"][settings["model_provider"]]
            key = api_key if api_key is not None else selected["experimental_bearer_token"]
            base_url = selected["base_url"]
            model = model or settings["model"]
            if (
                selected.get("wire_api") != "responses"
                or not isinstance(key, str) or not key or any(char.isspace() for char in key)
                or not isinstance(base_url, str) or not isinstance(model, str) or not model.strip()
                or reasoning_effort not in ("minimal", "low", "medium", "high", "xhigh")
            ):
                raise ValueError
            self.base_url = require_endpoint(base_url)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ConfigurationFailure("Codex 配置需要已启用的 Responses 供应商、API Key 和模型名") from None
        self.model = model
        self.key = key
        self.reasoning_effort = reasoning_effort

    def complete(self, instructions: str, content: str) -> str:
        with TemporaryDirectory(prefix="qq-summary-model-") as raw:
            directory = Path(raw)
            policy = directory / "instructions.md"
            policy.write_text(instructions, encoding="utf-8")
            configuration = f"""model = {json.dumps(self.model, ensure_ascii=False)}
model_provider = "qq_summary"
model_instructions_file = {json.dumps(str(policy), ensure_ascii=False)}
model_reasoning_effort = {json.dumps(self.reasoning_effort)}
project_doc_max_bytes = 0
web_search = "disabled"

[model_providers.qq_summary]
name = "QQ Summary"
base_url = {json.dumps(self.base_url, ensure_ascii=False)}
wire_api = "responses"
env_key = "{MODEL_KEY_ENV}"

[agents]
enabled = false

[tools.update_plan]
enabled = false

[features]
shell_tool = false
apps = false
plugins = false
multi_agent_v2 = false
code_mode = false
memories = false
view_image = false
image_generation = false
request_permissions_tool = false
"""
            (directory / "config.toml").write_text(configuration, encoding="utf-8")
            env = {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "CODEX_HOME": str(directory),
                MODEL_KEY_ENV: self.key,
                "QQS_USE_PROXY": os.environ.get("QQS_USE_PROXY", "0"),
            }
            command = [
                "/opt/qqsummarizer/ops/with-proxy", "/opt/qqsummarizer/codex/bin/codex", "-a", "never",
                "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--ignore-rules",
                "--ephemeral", "--json", "--cd", str(directory), "-",
            ]
            result = run_codex(command, env, directory, content)
        return self._completed_message(result)

    @staticmethod
    def _completed_message(result: subprocess.CompletedProcess) -> str:
        completed = False
        messages = []
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "turn.completed":
                completed = True
            if event.get("type") == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        messages.append(text.strip())
        if result.returncode == 0 and completed and messages:
            return messages[-1]
        if CONFIG_FAILURE.search(result.stdout + "\n" + result.stderr):
            raise ConfigurationFailure("模型服务拒绝 Codex 客户端、凭据或模型")
        raise TemporaryFailure("Codex 没有返回已完成的摘要")
