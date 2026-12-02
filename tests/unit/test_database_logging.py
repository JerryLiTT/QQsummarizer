from __future__ import annotations

import logging
from pathlib import Path

from app.database.database import Database, sqlite_url_for


def test_migrations_do_not_replace_root_logging_handlers(tmp_path: Path) -> None:
    root = logging.getLogger()
    marker = logging.NullHandler()
    root.addHandler(marker)
    try:
        Database(sqlite_url_for(tmp_path / "migrations.sqlite3")).run_migrations()
        assert marker in root.handlers
    finally:
        root.removeHandler(marker)
