from __future__ import annotations

import os
from pathlib import Path

import msal


class TokenStore:
    """Serializes MSAL's token cache to a server-side file with tight permissions."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> msal.SerializableTokenCache:
        cache = msal.SerializableTokenCache()
        if self._path.exists():
            try:
                cache.deserialize(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cache = msal.SerializableTokenCache()
        return cache

    def save(self, cache: msal.SerializableTokenCache) -> None:
        if not cache.has_state_changed:
            return
        temp = self._path.with_suffix(".tmp")
        temp.write_text(cache.serialize(), encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, self._path)
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    def clear(self) -> None:
        self._path.unlink(missing_ok=True)
        self._path.with_suffix(".tmp").unlink(missing_ok=True)
