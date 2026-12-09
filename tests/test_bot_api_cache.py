import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.features.file_links import receive_file
from app.media.bot_api_cache import prune


def test_prune_removes_only_old_cached_media(tmp_path):
    videos = tmp_path / "123:abc" / "videos"
    videos.mkdir(parents=True)
    old = videos / "file_1.mp4"
    fresh = videos / "file_2.mp4"
    old.write_bytes(b"old")
    fresh.write_bytes(b"new")
    os.utime(old, (1_000, 1_000))
    keep = tmp_path / "123:abc" / "td.binlog"
    keep.write_bytes(b"db")

    removed = prune(tmp_path, 3_600, now=10_000)

    assert removed == 1
    assert not old.exists()
    assert fresh.exists() and keep.exists()


def test_prune_missing_root_is_noop(tmp_path):
    assert prune(tmp_path / "missing", 60) == 0


@pytest.mark.asyncio
async def test_cached_file_is_hardlinked_instead_of_downloaded(tmp_path):
    cache = tmp_path / "api"
    payload = b"cached video"
    cached = cache / "token" / "videos" / "file_1.mp4"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(payload)
    spool = tmp_path / "spool"
    spool.mkdir()
    edit = AsyncMock()
    message = SimpleNamespace(
        chat=SimpleNamespace(id=7, type="private"),
        video=None,
        document=SimpleNamespace(file_id="f", file_size=len(payload), file_name="clip.mp4"),
        reply=AsyncMock(return_value=SimpleNamespace(edit_text=edit)),
    )
    download = AsyncMock()
    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="videos/file_1.mp4")),
        download_file=download,
    )
    settings = Settings(file_link_base_url="http://test.invalid:2526", file_link_dir=spool,
                        telegram_api_cache=str(cache), bot_token="token", _env_file=None)

    await receive_file(message, bot, settings)

    download.assert_not_awaited()
    [published] = spool.iterdir()
    assert published.read_bytes() == payload
    assert published.stat().st_ino == cached.stat().st_ino
