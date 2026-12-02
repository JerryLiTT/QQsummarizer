from __future__ import annotations

import os
from pathlib import Path

import uvicorn
from pydantic import SecretStr

from app.core.config import Settings
from app.main import create_app


def main() -> None:
    directory = Path(os.environ["CREDENTIALS_DIRECTORY"])

    def credential(name: str) -> SecretStr:
        text = (directory / name).read_text(encoding="utf-8").strip()
        if not text:
            raise RuntimeError(f"required credential is empty: {name}")
        return SecretStr(text)

    password = credential("console-password")
    settings = Settings(
        _env_file=None, cloud_mode=True, bootstrap_admin_password=password,
        cloud_legacy_password=password, cloud_legacy_certificate=directory / "tls-cert",
        napcat_access_token=credential("http-token"),
        napcat_ws_access_token=credential("ws-token"),
        cloud_model_settings_path=Path("/var/lib/qqsummarizer-model/settings.json"),
    )
    uvicorn.run(
        create_app(settings), host=settings.host, port=settings.port,
        ssl_certfile=str(directory / "tls-cert"), ssl_keyfile=str(directory / "tls-key"),
        proxy_headers=False, access_log=False, timeout_keep_alive=5,
    )


if __name__ == "__main__":
    main()
