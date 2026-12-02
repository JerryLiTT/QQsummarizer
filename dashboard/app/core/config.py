from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Deployment-level settings only. Business settings live in system_config."""

    model_config = SettingsConfigDict(
        env_prefix="QQS_",
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "QQSummarizer"
    environment: str = "production"
    host: str = "127.0.0.1"
    port: int = 8080

    data_dir: Path = PROJECT_ROOT / "storage"
    log_dir: Path = PROJECT_ROOT / "logs"

    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: SecretStr | None = None
    session_cookie_name: str = "qqs_session"
    session_ttl_hours: int = 12

    napcat_ws_url: str = "ws://127.0.0.1:3001"
    napcat_api_base: str = "http://127.0.0.1:3001"
    napcat_access_token: SecretStr | None = None
    napcat_ws_access_token: SecretStr | None = None

    cloud_mode: bool = False
    cloud_legacy_port: int = 17789
    cloud_legacy_certificate: Path | None = None
    cloud_legacy_password: SecretStr | None = None
    cloud_model_settings_path: Path | None = None

    microsoft_client_id: str | None = None
    microsoft_redirect_uri: str = "http://localhost:8765"
    microsoft_authority: str = "https://login.microsoftonline.com/consumers"
    # Space- or comma-separated in .env; NoDecode stops pydantic-settings from
    # JSON-decoding the raw string before _split_scopes sees it.
    microsoft_scopes: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["Mail.Send", "offline_access", "User.Read"]
    )

    enable_scheduler: bool = True
    enable_napcat: bool = True
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"

    @field_validator("microsoft_scopes", mode="before")
    @classmethod
    def _split_scopes(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.replace(",", " ").split() if part.strip()]
        return value

    @property
    def database_dir(self) -> Path:
        return self.data_dir / "database"

    @property
    def database_path(self) -> Path:
        return self.database_dir / "qqsummarizer.sqlite3"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def microsoft_dir(self) -> Path:
        return self.data_dir / "microsoft"

    @property
    def token_cache_path(self) -> Path:
        return self.microsoft_dir / "token_cache.dat"

    @property
    def browser_profiles_dir(self) -> Path:
        return self.data_dir / "browser_profiles"

    @property
    def secret_key_path(self) -> Path:
        return self.data_dir / "secret.key"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "qqsummarizer.log"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.database_path.as_posix()}"

    def ensure_directories(self) -> None:
        for path in (
            self.data_dir,
            self.database_dir,
            self.media_dir,
            self.microsoft_dir,
            self.browser_profiles_dir / "deepseek",
            self.browser_profiles_dir / "doubao",
            self.log_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings_cache() -> None:
    global _settings
    _settings = None
