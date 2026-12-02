from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import reset_settings_cache
from app.database.database import Database
from app.database.models import Base
from app.services.config_service import ConfigService


@pytest.fixture(autouse=True)
def stable_timezone(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("QQS_TIMEZONE", "Asia/Shanghai")
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.fixture
def db(tmp_path: Path) -> Database:
    path = tmp_path / "data" / "test.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    database = Database(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(database.engine)
    with database.session() as session:
        ConfigService(session).seed_defaults()
    yield database
    database.dispose()


@pytest.fixture
def media_root(tmp_path: Path) -> Path:
    root = tmp_path / "media"
    root.mkdir()
    return root


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    root = tmp_path / "logs"
    root.mkdir()
    return root
