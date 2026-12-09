"""Prune stale files from the local Telegram Bot API download cache."""

from __future__ import annotations

import time
from pathlib import Path

from app.core.logging import get_logger

log = get_logger(__name__)
FOLDERS = ("videos", "documents", "temp", "photos", "audio", "voice", "animation", "stickers")


def prune(root: Path, max_age: float, *, now: float | None = None) -> int:
    """Delete cached media older than ``max_age`` seconds and return how many files went away."""
    if max_age <= 0 or not root.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - max_age
    removed = 0
    for account in root.iterdir():
        if not account.is_dir() or account.name.startswith(".") or account.name == "http-spool":
            continue
        for name in FOLDERS:
            folder = account / name
            try:
                if not folder.is_dir():
                    continue
                paths = list(folder.iterdir())
            except OSError as exc:
                log.debug("bot_api_cache_skip_folder", path=str(folder), error=str(exc))
                continue
            for path in paths:
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                        removed += 1
                except OSError as exc:
                    log.debug("bot_api_cache_skip", path=str(path), error=str(exc))
    return removed
