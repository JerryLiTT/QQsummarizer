from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener


SUMMARY_HEADER = "【QQ 定时总结】"
PAGE_SIZE = 50
PAGE_LIMIT = 80
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MEDIA_NAMES = {"image": "图片", "video": "视频", "file": "文件", "record": "语音"}
CQ_MEDIA = re.compile(r"\[CQ:(image|video|file|record)(?:,[^\]]*)?\]", re.IGNORECASE)


class TemporaryFailure(Exception):
    pass


class ConfigurationFailure(Exception):
    pass


class HistoryGap(Exception):
    pass


class UncertainDelivery(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


class AddressOverride(HTTPSHandler):
    def __init__(self, addresses: list[str]):
        super().__init__()
        try:
            self.addresses = [str(ipaddress.ip_address(address)) for address in addresses]
        except ValueError:
            raise ConfigurationFailure("模型连接地址必须是有效 IP") from None

    def _connect(self, endpoint, timeout=None, source_address=None):
        last_failure = None
        for address in self.addresses:
            try:
                return socket.create_connection((address, endpoint[1]), timeout, source_address)
            except OSError as error:
                last_failure = error
        raise last_failure or OSError("no model addresses")

    def https_open(self, request):
        def factory(host, **kwargs):
            connection = http.client.HTTPSConnection(host, **kwargs)
            # Preserve the URL hostname for both TLS verification and the HTTP Host header.
            connection._create_connection = self._connect
            return connection

        return self.do_open(factory, request, context=self._context)


def require_endpoint(url: str) -> str:
    parsed = urlsplit(url)
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
        or not (parsed.scheme == "https" or parsed.scheme == "http" and local)
    ):
        raise ConfigurationFailure("API 地址应使用 HTTPS 或本机回环 HTTP")
    return url.rstrip("/")


def read_event_stream(response) -> dict | None:
    total = 0
    for line in iter(lambda: response.readline(MAX_RESPONSE_BYTES + 1), b""):
        total += len(line)
        if total > MAX_RESPONSE_BYTES:
            return None
        if not line.startswith(b"data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") in {"response.completed", "response.failed", "response.incomplete"}:
            result = event.get("response")
            return result if isinstance(result, dict) else None
        if event.get("type") == "error":
            error = event.get("error")
            code = error.get("code") if isinstance(error, dict) else event.get("code")
            if code in {"invalid_api_key", "insufficient_quota", "model_not_found"}:
                raise ConfigurationFailure("模型接口拒绝当前凭据、配额或模型")
            raise TemporaryFailure("模型响应流发生错误")
    return None


def post_json(url: str, token: str, data: dict, timeout: int, *, sending: bool = False,
              opener=HTTP) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "QQSummarizer-Lite/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(url, json.dumps(data, ensure_ascii=False).encode("utf-8"), headers)
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.headers.get_content_type() == "text/event-stream":
                value = read_event_stream(response)
                if value is None:
                    raise TemporaryFailure("模型响应流没有完成事件")
                return value
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        with error:
            code = error.code
        if code == 429:
            raise TemporaryFailure("接口限流 HTTP 429") from None
        if code in (408, 425) or 500 <= code <= 599:
            failure = UncertainDelivery if sending else TemporaryFailure
            raise failure(f"接口暂不可用 HTTP {code}") from None
        raise ConfigurationFailure(f"接口拒绝请求 HTTP {code}") from None
    except (URLError, TimeoutError, OSError, ValueError, http.client.IncompleteRead):
        failure = UncertainDelivery if sending else TemporaryFailure
        raise failure("连接中断或超时") from None
    try:
        value = json.loads(raw) if len(raw) <= MAX_RESPONSE_BYTES else None
    except ValueError:
        value = None
    if not isinstance(value, dict):
        failure = UncertainDelivery if sending else TemporaryFailure
        raise failure("接口返回无法识别的 JSON") from None
    return value


def message_text(value) -> tuple[str, bool]:
    if isinstance(value, str):
        has_text = bool(re.sub(r"\[CQ:[^\]]*\]", "", value).strip())
        text = CQ_MEDIA.sub(lambda m: "[" + MEDIA_NAMES[m.group(1).lower()] + "]", value)
        return text.strip(), has_text
    if not isinstance(value, list):
        return "", False
    pieces = []
    has_text = False
    for segment in value:
        if not isinstance(segment, dict):
            continue
        kind = segment.get("type")
        data = segment.get("data")
        if kind == "text" and isinstance(data, dict) and isinstance(data.get("text"), str):
            pieces.append(data["text"])
            has_text = has_text or bool(data["text"].strip())
        elif isinstance(kind, str) and kind in MEDIA_NAMES:
            pieces.append("[" + MEDIA_NAMES[kind] + "]")
    return "".join(pieces).strip(), has_text


class OneBot:
    def __init__(self, address: str, token: str):
        self.address = require_endpoint(address)
        self.token = token
        self._self_id: str | None = None

    def action(self, name: str, params: dict | None = None, *, sending: bool = False):
        response = post_json(self.address + "/" + name, self.token, params or {}, 9, sending=sending)
        if response.get("retcode") == 0:
            return response.get("data")
        if "retcode" not in response:
            failure = UncertainDelivery if sending else TemporaryFailure
            raise failure(f"OneBot {name} 缺少回执")
        code = response.get("retcode")
        if code in (401, 403, 404, 1400, 1401, 1403, 1404):
            raise ConfigurationFailure(f"OneBot {name} 拒绝请求，retcode={code}")
        if sending and code not in (429, 1429):
            raise UncertainDelivery(f"OneBot {name} 没有返回成功回执")
        safe_code = code if type(code) is int else "unknown"
        raise TemporaryFailure(f"OneBot {name} 暂不可用，retcode={safe_code}")

    def online(self) -> None:
        data = self.action("get_status")
        if not isinstance(data, dict) or not data.get("online"):
            raise TemporaryFailure("QQ 当前未在线")

    def groups(self) -> list[dict]:
        self.online()
        data = self.action("get_group_list", {"no_cache": True})
        if not isinstance(data, list):
            raise TemporaryFailure("群列表无法识别")
        groups = {}
        for item in data:
            if not isinstance(item, dict):
                raise TemporaryFailure("群列表包含无效条目")
            group_id = str(item.get("group_id", ""))
            if not re.fullmatch(r"[1-9][0-9]{0,19}", group_id):
                raise TemporaryFailure("群列表缺少有效群号")
            name = item.get("group_name")
            groups[group_id] = str(name or group_id)[:200]
        return [{"group_id": group_id, "title": name} for group_id, name in groups.items()]

    def _is_own_summary(self, message: dict, text: str) -> bool:
        if not text.startswith(SUMMARY_HEADER):
            return False
        if self._self_id is None:
            login = self.action("get_login_info")
            self._self_id = str(login.get("user_id") or "") if isinstance(login, dict) else ""
            if not self._self_id:
                raise TemporaryFailure("无法确认摘要发送账号")
        return str(message.get("user_id") or "") == self._self_id

    def collect(self, group_id: str, start: int, end: int) -> list[dict]:
        self.online()
        anchor = None
        visited = set()
        collected: dict[str, dict] = {}
        for _ in range(PAGE_LIMIT):
            params = {"group_id": int(group_id), "count": PAGE_SIZE}
            if anchor is not None:
                params["message_id"] = anchor
            data = self.action("get_group_msg_history", params)
            rows = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise TemporaryFailure("OneBot 历史返回缺少消息列表")
            if not rows:
                if anchor is None:
                    return []
                raise HistoryGap("历史结束，未能确认覆盖时间段起点")
            candidates = []
            for row in rows:
                try:
                    message_id = row["message_id"]
                    ts = int(row["time"])
                    if type(message_id) not in (str, int) or str(message_id) == "" or ts <= 0:
                        raise ValueError
                    if str(row.get("group_id") or group_id) != group_id:
                        raise ValueError
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                    raise TemporaryFailure("历史消息缺少有效编号、时间或群号") from None
                candidates.append((ts, message_id))
                if not start <= ts < end or str(message_id) in collected:
                    continue
                raw = row.get("message", row.get("raw_message"))
                text, has_text = message_text(raw)
                if not text or self._is_own_summary(row, text):
                    continue
                sender = row.get("sender")
                nickname = (sender.get("card") or sender.get("nickname")) if isinstance(sender, dict) else ""
                collected[str(message_id)] = {
                    "id": str(message_id), "time": ts, "speaker": str(nickname or "")[:150],
                    "text": text, "has_text": has_text,
                }
            if min(ts for ts, _ in candidates) < start:
                return sorted(collected.values(), key=lambda item: (item["time"], item["id"]))
            earliest = min(ts for ts, _ in candidates)
            available = [mid for ts, mid in candidates if ts == earliest and str(mid) not in visited]
            if not available:
                raise HistoryGap("历史翻页无法继续，时间段覆盖不完整")
            anchor = available[0]
            visited.add(str(anchor))
        raise HistoryGap("历史翻页达到本轮上限，时间段覆盖不完整")

    def send(self, mode: str, target: str, text: str) -> None:
        field = "group_id" if mode == "group" else "user_id"
        action = "send_group_msg" if mode == "group" else "send_private_msg"
        reply = self.action(action, {field: int(target), "message": text, "auto_escape": True}, sending=True)
        if not isinstance(reply, dict) or reply.get("message_id") is None:
            raise UncertainDelivery("QQ 未返回发送后的消息编号")


class ModelAPI:
    def __init__(self, base_url: str, model: str, key: str, interface: str = "chat",
                 addresses: list[str] | None = None):
        self.base_url = require_endpoint(base_url)
        self.model = model
        self.key = key
        self.interface = interface
        if not self.model or not self.key or interface not in {"chat", "responses"}:
            raise ConfigurationFailure("需要模型名、API Key 和有效接口类型")
        if addresses and urlsplit(base_url).scheme != "https":
            raise ConfigurationFailure("模型连接地址覆盖需要 HTTPS")
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), AddressOverride(addresses)) if addresses else HTTP

    def complete(self, instructions: str, content: str) -> str:
        if self.interface == "responses":
            data = post_json(
                self.base_url + "/responses", self.key,
                {"model": self.model, "instructions": instructions,
                 "input": [{"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": content}]}],
                 "stream": True, "store": False}, 45, opener=self.opener,
            )
            if data.get("status") in ("failed", "incomplete", "cancelled"):
                raise TemporaryFailure("模型未完成本次摘要")
            text = data.get("output_text") or self._response_text(data)
        else:
            data = post_json(
                self.base_url + "/chat/completions", self.key,
                {"model": self.model, "messages": [
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": content},
                ]}, 45, opener=self.opener,
            )
            choices = data.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else {}
            if isinstance(choice, dict) and choice.get("finish_reason") == "length":
                raise TemporaryFailure("模型输出被截断")
            message = choice.get("message") if isinstance(choice, dict) else None
            text = message.get("content") if isinstance(message, dict) else ""
        if not isinstance(text, str) or not text.strip():
            raise TemporaryFailure("模型返回了空摘要")
        return text.strip()

    @staticmethod
    def _response_text(data: dict) -> str:
        if data.get("status") == "incomplete":
            raise TemporaryFailure("模型输出被截断")
        outputs = data.get("output")
        if not isinstance(outputs, list):
            return ""
        pieces = []
        for output in outputs:
            content = output.get("content") if isinstance(output, dict) else None
            if not isinstance(content, list):
                continue
            pieces.extend(item["text"] for item in content if isinstance(item, dict)
                          and item.get("type") == "output_text" and isinstance(item.get("text"), str))
        return "\n".join(pieces)
