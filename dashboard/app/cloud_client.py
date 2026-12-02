from __future__ import annotations

import ssl
from pathlib import Path

import httpx


class CloudError(Exception):
    pass


class CloudClient:
    def __init__(self, port: int, cert: Path, password: str):
        address = f"https://127.0.0.1:{port}"
        tls = ssl.create_default_context(cafile=str(cert))
        tls.check_hostname = False
        self._client = httpx.Client(
            base_url=address, verify=tls, trust_env=False,
            timeout=httpx.Timeout(52, connect=3), limits=httpx.Limits(max_connections=12),
        )
        self._origin = address
        self._password = password

    def close(self) -> None:
        self._client.close()

    def raw(self, method: str, path: str, *, params=None, payload=None,
            administrator: bool = True, authorization: str | None = None,
            origin: bool = False) -> httpx.Response:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Invalid loopback route")
        headers = {"X-QQ-Dashboard": "1"} if path.startswith("/_dashboard/") else {}
        if origin:
            headers["Origin"] = self._origin
        if authorization is not None:
            headers["Authorization"] = authorization
        try:
            return self._client.request(
                method, path, headers=headers, params=params, json=payload,
                auth=("admin", self._password) if administrator else None,
            )
        except (httpx.HTTPError, ValueError):
            raise CloudError("本机 QQ 控制服务暂不可用") from None

    def json(self, method: str, path: str, *, params=None, payload=None) -> dict:
        response = self.raw(method, path, params=params, payload=payload, origin=method == "POST")
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.is_success and isinstance(data, dict):
            return data
        error = data.get("error") if isinstance(data, dict) else None
        raise CloudError(str(error)[:240] if error else "本机 QQ 控制服务未完成请求")

    def snapshot(self, *, before_id=None, limit=100, job_id=None, before_revision=None) -> dict:
        params = {"limit": limit}
        if before_id is not None:
            params["before_id"] = before_id
        if job_id is not None:
            params = {"job_id": job_id}
            if before_revision is not None:
                params["before_revision"] = before_revision
        return self.json("GET", "/_dashboard/snapshot", params=params)

    def set_rule(self, group_id: str, rule: dict) -> dict:
        return self.json("POST", "/_dashboard/rules", payload={"group_id": group_id, "rule": rule})

    def job_action(self, action: str, **fields) -> dict:
        return self.json("POST", "/_dashboard/jobs", payload={"action": action, **fields})
