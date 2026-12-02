from __future__ import annotations

import mimetypes
import re
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath

_SAFE_EXTENSION = re.compile(r"^\.[a-zA-Z0-9]{1,10}$")


def safe_extension(filename: str, media_type: str) -> str:
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix
    if suffix and _SAFE_EXTENSION.match(suffix):
        return suffix.lower()
    guessed = mimetypes.guess_extension(
        {
            "image": "image/jpeg",
            "video": "video/mp4",
            "file": "application/octet-stream",
        }.get(media_type, "application/octet-stream")
    )
    return guessed or ""


def sanitize_group_component(group_id: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]", "_", group_id)
    return cleaned[:40] or "unknown"


def build_storage_path(
    media_root: Path,
    *,
    group_id: str,
    original_filename: str,
    media_type: str,
    moment: datetime,
) -> tuple[Path, str]:
    relative_dir = Path(
        sanitize_group_component(group_id), moment.strftime("%Y%m")
    )
    directory = media_root / relative_dir
    directory.mkdir(parents=True, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}{safe_extension(original_filename, media_type)}"
    return directory / stored_name, stored_name


def is_within(root: Path, candidate: Path) -> bool:
    try:
        root_resolved = root.resolve()
        candidate_resolved = candidate.resolve()
        return candidate_resolved == root_resolved or root_resolved in candidate_resolved.parents
    except OSError:
        return False


def guess_mime(filename: str, header_value: str | None) -> str:
    if header_value:
        return header_value.split(";")[0].strip()
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"
