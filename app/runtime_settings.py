"""Persist only non-secret settings editable from the owner panel and installer."""

import fcntl
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from app.config import Settings

# Mirror cap defaults to 0 (unlimited, disk-space bound); an optional custom
# cap can be set up to 1e9 MB so no artificial 2 GB ceiling remains.
LIMITS = {"private": ("max_private_mb", 2000), "group": ("max_group_mb", 2000),
          "mirror": ("max_mirror_mb", 1_000_000_000)}
_MAX = {field: limit for field, limit in LIMITS.values()}
_FILE = "runtime-settings.json"
_MIRROR_URL = re.compile(r"https?://(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?/?")


def valid_mirror_url(url: str) -> bool:
    try:
        if len(url) > 512 or not _MIRROR_URL.fullmatch(url):
            return False
        parsed = urlsplit(url)
        return bool(parsed.hostname and (parsed.port is None or 1 <= parsed.port <= 65535))
    except ValueError:
        return False


def _read(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as stream:
            values = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(values, dict):
        raise ValueError("Invalid runtime settings")
    for key, value in values.items():
        if key == "file_link_base_url" and isinstance(value, str) and valid_mirror_url(value):
            continue
        if key not in _MAX or type(value) is not int or not 0 <= value <= _MAX[key]:
            raise ValueError("Invalid runtime settings")
    return values


def load_runtime_settings(settings: Settings) -> None:
    for key, value in _read(settings.data_dir / _FILE).items():
        if key != "file_link_base_url" or settings.file_link_base_url:
            setattr(settings, key, value)


def save_runtime_settings(settings: Settings, **updates) -> None:
    # A shared lock prevents the installer and owner panel from clobbering one another.
    fd = os.open(settings.data_dir / f"{_FILE}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = settings.data_dir / _FILE
        combined = _read(path) | updates
        for key, value in updates.items():
            if key == "file_link_base_url":
                if not settings.file_link_base_url or not isinstance(value, str) or not valid_mirror_url(value):
                    raise ValueError("Mirror is disabled or the URL is invalid")
            elif key not in _MAX or type(value) is not int or not 0 <= value <= _MAX[key]:
                raise ValueError("Invalid file size limit")
        temp = None
        try:
            with NamedTemporaryFile(mode="w", dir=settings.data_dir, delete=False, encoding="utf-8") as stream:
                temp = Path(stream.name)
                json.dump(combined, stream)
            temp.replace(path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        load_runtime_settings(settings)


if __name__ == "__main__":
    settings = Settings()
    if len(sys.argv) == 3 and sys.argv[1] == "mirror-url":
        save_runtime_settings(settings, file_link_base_url=sys.argv[2])
    elif len(sys.argv) == 5 and sys.argv[1] == "limits":
        save_runtime_settings(settings, **{field: int(value)
                              for (field, _), value in zip(LIMITS.values(), sys.argv[2:], strict=True)})
    else:
        raise SystemExit("Expected mirror-url URL or limits PRIVATE GROUP MIRROR")
