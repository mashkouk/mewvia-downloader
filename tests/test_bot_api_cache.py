import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message

from app.config import Settings
from app.features import file_links as mirror
from app.features.file_links import _cache_download_bytes, _publish_from_cache, receive_file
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


def test_publish_from_cache_copies_when_hardlink_denied(tmp_path, monkeypatch):
    cache = tmp_path / "api"
    payload = b"cached video payload" * 100
    cached = cache / "token" / "videos" / "file_1.mp4"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(payload)
    spool = tmp_path / "spool"
    spool.mkdir()
    target = spool / "part-1"

    def denied(*args, **kwargs):
        raise PermissionError("protected_hardlinks")

    monkeypatch.setattr(mirror.os, "link", denied)
    settings = Settings(file_link_dir=spool, telegram_api_cache=str(cache), bot_token="token", _env_file=None)

    assert _publish_from_cache(settings, "videos/file_1.mp4", target, len(payload)) is True
    assert target.read_bytes() == payload
    assert target.stat().st_ino != cached.stat().st_ino


def test_cache_download_bytes_uses_fresh_growing_file(tmp_path):
    videos = tmp_path / "token" / "videos"
    videos.mkdir(parents=True)
    partial = videos / "file_9.mp4"
    partial.write_bytes(b"x" * 50)
    now = partial.stat().st_mtime

    assert _cache_download_bytes(tmp_path, "token", 200, now) == 50
    temp_dir = tmp_path / "token" / "temp"
    temp_dir.mkdir()
    growing = temp_dir / "7"
    growing.write_bytes(b"x" * 150)
    assert _cache_download_bytes(tmp_path, "token", 200, now) == 150
    assert _cache_download_bytes(tmp_path, "token", 40, now) is None
    os.utime(partial, (now - 3600, now - 3600))
    os.utime(growing, (now - 3600, now - 3600))
    assert _cache_download_bytes(tmp_path, "token", 200, now) is None
    assert _cache_download_bytes(None, "token", 200, now) is None


def test_publish_from_cache_cancel_token_aborts_copy(tmp_path, monkeypatch):
    cache = tmp_path / "api"
    payload = b"cached video payload" * 100
    cached = cache / "token" / "videos" / "file_1.mp4"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(payload)
    spool = tmp_path / "spool"
    spool.mkdir()
    target = spool / "part-1"
    settings = Settings(file_link_dir=spool, telegram_api_cache=str(cache), bot_token="token", _env_file=None)

    def denied(*args, **kwargs):
        raise PermissionError("protected_hardlinks")

    monkeypatch.setattr(mirror.os, "link", denied)
    mirror._cancelled_downloads.add("tok")
    try:
        with pytest.raises(mirror.InvalidFile, match="لغو شد"):
            _publish_from_cache(settings, "videos/file_1.mp4", target, len(payload), "tok")
    finally:
        mirror._cancelled_downloads.discard("tok")
    assert not target.exists()


@pytest.mark.asyncio
async def test_cancel_button_stops_telegram_delivery_wait(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    payload = b"x" * 2048
    status = SimpleNamespace(edit_text=AsyncMock())
    message = SimpleNamespace(
        chat=SimpleNamespace(id=7, type="private"),
        video=None,
        document=SimpleNamespace(file_id="f", file_size=len(payload), file_name="clip.mp4"),
        reply=AsyncMock(return_value=status),
    )

    async def hanging_get_file(file_id):
        await asyncio.sleep(30)

    bot = SimpleNamespace(
        get_file=AsyncMock(side_effect=hanging_get_file),
        download_file=AsyncMock(),
    )
    settings = Settings(
        file_link_base_url="http://test.invalid:2526", file_link_dir=spool,
        telegram_api_cache=str(tmp_path / "api"), bot_token="token",
        media_download_timeout=120, _env_file=None,
    )

    task = asyncio.create_task(receive_file(message, bot, settings))
    await asyncio.sleep(0.5)
    token = next(iter(mirror._download_cancels))
    query_message = Message(
        message_id=5, date=datetime.now(timezone.utc), chat=Chat(id=7, type="private"),
    )
    query = SimpleNamespace(
        data=f"flc:{token}", message=query_message,
        from_user=SimpleNamespace(id=7), answer=AsyncMock(),
    )
    await mirror.cancel_download(query)
    await asyncio.wait_for(task, timeout=5)

    assert list(spool.iterdir()) == []
    assert any("لغو شد" in str(call) for call in status.edit_text.await_args_list)
