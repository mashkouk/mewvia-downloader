import os
import importlib
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiogram.types import Chat, Message

from app.config import MIRROR_UNLIMITED, Settings
from app.features import file_links as mirror
from app.features.file_links import receive_file
from app.file_links import TTL, create_app, prune


@pytest.mark.asyncio
@pytest.mark.parametrize(("chat", "link", "with_mirror", "expected"), [
    ("private", "https://example.org/video.mp4", True, "offer_link_choice"),
    ("private", "https://example.org/no-extension", True, "offer_link_choice"),
    ("private", "https://youtu.be/dQw4w9WgXcQ", True, "_handle_url_input"),
    ("private", "https://example.org/video.mp4", False, "transfer_file"),
    ("supergroup", "https://example.org/video.mp4", True, "transfer_file"),
])
async def test_link_choice_routing(monkeypatch, chat, link, with_mirror, expected):
    router = importlib.import_module("app.features.downloader.router")
    mocks = {name: AsyncMock() for name in ("offer_link_choice", "transfer_file", "_handle_url_input")}
    for name, mock in mocks.items():
        monkeypatch.setattr(router, name, mock)
    settings = Settings(file_link_base_url="https://files.example.org" if with_mirror else "", _env_file=None)
    await router.auto_detect_url_message(SimpleNamespace(chat=SimpleNamespace(type=chat)), link, None, None, settings)
    assert {name for name, mock in mocks.items() if mock.await_count} == {expected}


@pytest.mark.asyncio
async def test_mirror_choice_is_private_owner_bound_and_single_use(monkeypatch):
    chat = Chat(id=34, type="private")
    panel = Message(message_id=2, date=datetime.now(timezone.utc), chat=chat)
    original = SimpleNamespace(chat=chat, reply=AsyncMock())
    monkeypatch.setattr(mirror, "_choices", mirror.OrderedDict())
    monkeypatch.setattr(Message, "edit_reply_markup", AsyncMock())
    download = AsyncMock()
    monkeypatch.setattr(mirror, "mirror_url", download)
    url = "https://example.org/file.zip"
    await mirror.offer_link_choice(original, url)
    markup = original.reply.await_args.kwargs["reply_markup"]
    query = SimpleNamespace(message=panel, from_user=SimpleNamespace(id=35), answer=AsyncMock(),
                            data=markup.inline_keyboard[0][1].callback_data)
    settings = Settings(file_link_base_url="https://files.example.org", _env_file=None)
    await mirror.choose_link_action(query, None, settings)
    download.assert_not_awaited()
    query.from_user.id = 34
    await mirror.choose_link_action(query, None, settings)
    await mirror.choose_link_action(query, None, settings)
    download.assert_awaited_once_with(original, url, settings)


@pytest.mark.asyncio
async def test_mirror_url_publishes_completed_file_with_blocklist(monkeypatch, tmp_path):
    monkeypatch.setattr(mirror.shutil, "disk_usage", lambda path: SimpleNamespace(free=6_000_000_000))
    edit = AsyncMock()
    message = SimpleNamespace(chat=SimpleNamespace(id=10, type="private"),
                              reply=AsyncMock(return_value=SimpleNamespace(edit_text=edit)))

    async def download(url, stream, root, limit, *, blocked_ips, **kwargs):
        assert limit == MIRROR_UNLIMITED and blocked_ips == ["8.8.8.8"]
        stream.write(b"zip")
        return "file.zip", 3

    monkeypatch.setattr(mirror, "download_direct_file", download)
    settings = Settings(file_link_base_url="https://files.example.org", file_link_dir=tmp_path,
                        leech_blocked_ips=["8.8.8.8"], _env_file=None)
    await mirror.mirror_url(message, "https://example.org/file.zip", settings)
    [published] = tmp_path.iterdir()
    assert published.read_bytes() == b"zip"
    assert f"https://files.example.org/f/{published.name}/file.zip" in edit.await_args.args[0]


def test_prune_expires_published_token_starting_with_part(tmp_path):
    published = tmp_path / ("part-" + "A" * 38)
    published.touch()
    expired = time.time() - TTL - 1
    os.utime(published, (expired, expired))
    prune(tmp_path)
    assert not published.exists()


@pytest.mark.asyncio
async def test_mirror_allows_over_two_gigabytes_from_telegram(monkeypatch, tmp_path):
    publish = AsyncMock()
    monkeypatch.setattr(mirror, "_publish", publish)
    settings = Settings(file_link_base_url="http://test.invalid:2526",
                        telegram_api_url="http://127.0.0.1:8081", file_link_dir=tmp_path, _env_file=None)
    message = SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), video=None,
                              document=SimpleNamespace(file_id="bigfile", file_size=3_000_000_000,
                                                        file_name="big.zip"),
                              reply=AsyncMock())
    bot = SimpleNamespace(get_file=AsyncMock())
    await receive_file(message, bot, settings)
    message.reply.assert_not_awaited()
    publish.assert_awaited_once()
    assert publish.await_args.args[2] == 3_000_000_000


@pytest.mark.asyncio
async def test_mirror_custom_cap_still_enforced():
    settings = Settings(file_link_base_url="http://test.invalid:2526",
                        telegram_api_url="http://127.0.0.1:8081", max_mirror_mb=100, _env_file=None)
    message = SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), video=None,
                              document=SimpleNamespace(file_size=2_000_000_001), reply=AsyncMock())
    bot = SimpleNamespace(get_file=AsyncMock())
    await receive_file(message, bot, settings)
    bot.get_file.assert_not_awaited()
    assert "سقف مجاز" in message.reply.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["document", "video"])
async def test_only_private_attachment_becomes_downloadable(tmp_path, kind):
    data = b"fake attachment"
    attachment = SimpleNamespace(file_id="abc", file_size=len(data), file_name="test.bin")
    edit = AsyncMock()
    message = SimpleNamespace(chat=SimpleNamespace(id=-10, type="supergroup"),
                              document=attachment if kind == "document" else None,
                              video=attachment if kind == "video" else None,
                              reply=AsyncMock(return_value=SimpleNamespace(edit_text=edit)))
    bot = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(file_path="remote-path")))

    async def copy(_path, *, destination, **_kwargs):
        destination.write(data)

    bot.download_file = copy
    settings = Settings(file_link_base_url="http://test.invalid:2526", file_link_dir=tmp_path, _env_file=None)
    await receive_file(message, bot, settings)
    message.reply.assert_not_awaited()
    bot.get_file.assert_not_awaited()

    message.chat = SimpleNamespace(id=10, type="private")
    await receive_file(message, bot, settings)
    [published] = list(tmp_path.iterdir())
    url = f"/f/{published.name}/test.bin"
    assert url in edit.await_args.args[0]

    async with TestClient(TestServer(create_app(tmp_path))) as client:
        async with client.get(url) as response:
            assert response.status == 200
            assert await response.read() == data
            assert response.headers["Content-Disposition"].startswith("attachment")
            assert "no-store" in response.headers["Cache-Control"]
        async with client.get(url, headers={"Range": "bytes=2-4"}) as response:
            assert response.status == 206
            assert await response.read() == data[2:5]
        expired = time.time() - TTL - 1
        os.utime(published, (expired, expired))
        async with client.get(url) as response:
            assert response.status == 404
        prune(tmp_path)
        assert not published.exists()


@pytest.mark.asyncio
async def test_partial_attachment_is_not_published(tmp_path):
    edit = AsyncMock()
    message = SimpleNamespace(chat=SimpleNamespace(id=5, type="private"), video=None,
                              document=SimpleNamespace(file_id="abc", file_size=10, file_name="demo"),
                              reply=AsyncMock(return_value=SimpleNamespace(edit_text=edit)))
    bot = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(file_path="path")),
                          download_file=AsyncMock())
    settings = Settings(file_link_base_url="http://test.invalid:2526", file_link_dir=tmp_path, _env_file=None)
    await receive_file(message, bot, settings)
    bot.download_file.assert_awaited_once()
    assert not list(tmp_path.iterdir())
    assert "لینک ساخته نشد" in edit.await_args.args[0]
    assert "تلگرام فایل را کامل نفرستاد" in edit.await_args.args[0]


def test_bounded_writer_reports_download_progress(tmp_path):
    seen: list[tuple[int, int | None]] = []
    with (tmp_path / "stream").open("wb") as stream:
        writer = mirror.BoundedWriter(stream, 6, tmp_path, progress=lambda done, total: seen.append((done, total)))
        writer.write(b"abc")
        writer.write(b"def")
    assert seen == [(3, 6), (6, 6)]
