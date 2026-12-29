import asyncio
import io
import aiohttp
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User
from yarl import URL

from app.config import Settings
from app.features import direct_transfer as relay
from app.media import direct_file
from app.media.user_transfer import GROUP_LIMIT_TEXT, SMALL_FILE_LIMIT
from app.ui.transfer_progress import TransferProgress, watch_download


@pytest.mark.asyncio
@pytest.mark.parametrize(("suffix", "chat_type"), [("ZIP", "private"), ("mkv", "private"), ("mkv", "supergroup")])
async def test_bare_file_uses_direct_transfer(monkeypatch, suffix, chat_type):
    import importlib

    router_module = importlib.import_module("app.features.downloader.router")
    transfer = AsyncMock()
    ordinary = AsyncMock()
    monkeypatch.setattr(router_module, "transfer_file", transfer)
    monkeypatch.setattr(router_module, "_handle_url_input", ordinary)
    url = f"https://example.org/update.{suffix}?download=1"
    message = SimpleNamespace(chat=SimpleNamespace(type=chat_type))
    await router_module.auto_detect_url_message(message, url, None, None, None)
    transfer.assert_awaited_once_with(message, url, None, None)
    ordinary.assert_not_called()


@pytest.mark.asyncio
async def test_direct_group_size_is_reported_before_reading_body(monkeypatch, tmp_path):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    settings.tmp_dir.mkdir()
    content = Mock()

    async def fetch(url, file, folder, limit, *, progress, **kwargs):
        assert limit == SMALL_FILE_LIMIT
        response = SimpleNamespace(content_length=SMALL_FILE_LIMIT + 1, headers={}, content=content)
        return await direct_file._save_response(response, file, folder, limit, progress)

    status = SimpleNamespace(message_id=8, edit_text=AsyncMock())
    message = SimpleNamespace(reply=AsyncMock(return_value=status), from_user=SimpleNamespace(id=5),
                              chat=SimpleNamespace(id=-9, type="supergroup"), message_id=4)
    monkeypatch.setattr(relay, "download_direct_file", fetch)
    await relay.transfer_file(message, "https://example.org/movie.mkv", None, settings)
    assert status.edit_text.await_args.args[0] == GROUP_LIMIT_TEXT
    content.iter_chunked.assert_not_called()


@pytest.mark.asyncio
async def test_stop_is_owner_only_and_releases_file_and_slot(monkeypatch, tmp_path):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    settings.tmp_dir.mkdir()
    pathname = "https://example.org/update.zip"
    started = asyncio.Event()
    files = []

    async def fetch(url, file, folder, limit, **kwargs):
        kwargs["progress"](0, SMALL_FILE_LIMIT + 1)
        files.append(file)
        started.set()
        await asyncio.Event().wait()

    now = datetime.now(timezone.utc)
    status_message = Message(message_id=8, date=now, chat=Chat(id=5, type="private"))
    status = SimpleNamespace(message_id=8, edit_text=AsyncMock())
    message = SimpleNamespace(reply=AsyncMock(return_value=status), from_user=SimpleNamespace(id=5),
                              chat=SimpleNamespace(id=5), message_id=4)
    answer = AsyncMock()
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    monkeypatch.setattr(relay, "download_direct_file", fetch)
    monkeypatch.setattr(relay, "_queue", relay.TransferQueue())
    task = asyncio.create_task(relay.transfer_file(message, pathname, None, settings))
    await asyncio.wait_for(started.wait(), 1)
    data = message.reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await relay.transfer_file(message, pathname, None, settings)
    assert "فایل بالای ۵۰" in status.edit_text.await_args.args[0]
    for uid in (6, 5):
        query = CallbackQuery(id=str(uid), chat_instance="test", data=data, message=status_message,
                              from_user=User(id=uid, is_bot=False, first_name="Test"))
        await relay.stop_direct_transfer(query)
        if uid == 6:
            assert not task.cancelling()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert files[0].closed
    assert not relay._queue.active
    assert status.edit_text.await_args.kwargs["reply_markup"] is None
    await relay.transfer_file(message, "", None, settings)
    assert "یک لینک مستقیم بفرست" in message.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_transfer_status_uses_real_bytes_and_waits_for_confirmation():
    status = TransferProgress(None, "ارسال", upload=True)
    status.update(1024, None)
    assert "1.0 KB" in status.render(4)
    assert "حجم کل: نامشخص" in status.render(4)
    assert "٪" not in status.render(4)
    assert "▱▰▰" in status.render(4)
    assert status.render(4) != status.render(7)
    status.update(1024, 2048)
    assert "۵۰٪" in status.render(4)
    assert "مرحله ۱" in status.render(4)
    assert "نامشخص" not in status.render(4)
    assert "مانده" in status.render(4)
    status.update(2048, 2048)
    assert "آپلود روی سرور تلگرام" in status.render(4)
    assert "مرحله ۲" in status.render(4)
    # Stage 2 starts at 0% and climbs with the Bot API -> Telegram socket
    # counters; once the sampler reports bytes the bar fills like stage 1.
    assert "۰٪" in status.render(4)
    status._stage2_done = 1024
    status._stage2_started = 0.0
    assert "۵۰٪" in status.render(4)
    assert "▱▰▰" not in status.render(4)
    assert "مانده" not in status.render(4)


@pytest.mark.asyncio
async def test_stage2_snapshot_runs_in_worker_thread(monkeypatch):
    """Regression: _stage2_snapshot runs via asyncio.to_thread; it must not
    call asyncio.get_running_loop() (no running loop in worker threads)."""
    from app.ui import transfer_progress

    status = TransferProgress(None, "ارسال", upload=True)
    status.update(2048, 2048)
    monkeypatch.setattr(transfer_progress, "telegram_upload_bytes", lambda: 5_000_000)
    first = await asyncio.to_thread(status._stage2_snapshot)
    assert first == 0
    monkeypatch.setattr(transfer_progress, "telegram_upload_bytes", lambda: 6_000_000)
    second = await asyncio.to_thread(status._stage2_snapshot)
    assert second == 1_000_000
    assert "۱۰۰٪" in status.render(4)  # delta (1 MB) exceeds the 2 KB total


@pytest.mark.asyncio
async def test_media_hook_updates_progress_from_download_thread(monkeypatch):
    from app.media.downloader import _build_ytdlp_opts

    trackers = []
    original = TransferProgress.update

    def capture(self, done, total):
        original(self, done, total)
        trackers.append(self.render(4))

    monkeypatch.setattr(TransferProgress, "update", capture)

    def run_hook():
        hook, = _build_ytdlp_opts(download=True)["progress_hooks"]
        hook({"downloaded_bytes": 1024, "total_bytes": 2048})

    await watch_download(SimpleNamespace(edit_text=AsyncMock()), lambda: asyncio.to_thread(run_hook))
    assert "۵۰٪" in trackers[0]
    assert "1.0 KB از 2.0 KB" in trackers[0]


@pytest.mark.asyncio
async def test_three_active_fifo_one_request_per_user():
    q = relay.TransferQueue()
    jobs = [q.join(user) for user in range(1, 7)]
    assert [position for _, position in jobs] == [0, 0, 0, 1, 2, 3]
    with pytest.raises(direct_file.DirectFileError):
        q.join(2)
    with pytest.raises(direct_file.DirectFileError):
        q.join(5)
    q.finish(3, jobs[2][0])
    assert q.active == {1, 2, 4}
    assert not jobs[4][0].done()
    q.finish(5, jobs[4][0])
    assert jobs[4][0].cancelled()
    q.finish(1, jobs[0][0])
    assert q.active == {2, 4, 6}


@pytest.mark.asyncio
async def test_gofile_share_resolves_to_direct_url(monkeypatch):
    monkeypatch.setattr(
        direct_file, "_gofile_resolve_sync",
        lambda url: (
            "https://store1.gofile.io/download/web/abc/file.zip",
            {"User-Agent": "UA", "Cookie": "accountToken=xyz"},
        ),
    )
    link, headers = await direct_file.resolve_gofile_url("https://gofile.io/d/abc123")
    assert link == "https://store1.gofile.io/download/web/abc/file.zip"
    assert headers == {"User-Agent": "UA", "Cookie": "accountToken=xyz"}
    assert relay.is_bare_file_url("https://gofile.io/d/abc123")
    assert await direct_file.resolve_gofile_url("https://example.org/file.zip") == \
        ("https://example.org/file.zip", {})


@pytest.mark.asyncio
async def test_gofile_multi_file_folder_rejected(monkeypatch):
    def two_files(url):
        raise direct_file.DirectFileError("این لینک GoFile چند تا فایل داره (۲ تا)؛ بات فقط تک‌فایلی رو میاره. لینک مستقیم تک‌فایل رو بفرست.")

    monkeypatch.setattr(direct_file, "_gofile_resolve_sync", two_files)
    with pytest.raises(direct_file.DirectFileError, match="چند تا فایل"):
        await direct_file.resolve_gofile_url("https://gofile.io/d/multi1")


@pytest.mark.parametrize("url", ["file:///tmp/test", "http://localhost/file", "http://127.0.0.1/file", "http://192.168.1.5/file"])
def test_private_or_non_http_destinations_refused(url):
    with pytest.raises(direct_file.DirectFileError):
        direct_file._public_url(url, ())


def test_host_configuration_and_filename():
    settings = Settings(leech_blocked_ips="8.8.8.8, 1.1.1.1", _env_file=None)
    with pytest.raises(direct_file.DirectFileError):
        direct_file._public_url("https://8.8.8.8/file", settings.leech_blocked_ips)
    assert direct_file._filename(URL("https://example.org/file"), {
        "Content-Disposition": "attachment; filename*=UTF-8''test%20file.zip",
    }) == "test file.zip"
    assert Settings(_env_file=None).upload_limit == 50 * 1024 * 1024
    assert Settings(telegram_api_url="http://127.0.0.1:8081", _env_file=None).upload_limit == 2_000_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [None, 20])
async def test_size_limit_with_and_without_content_length(monkeypatch, tmp_path, length):
    async def chunks(_):
        yield b"1234"
        yield b"5678"

    monkeypatch.setattr(direct_file.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**10))
    response = SimpleNamespace(content_length=length, headers={}, content=SimpleNamespace(iter_chunked=chunks))
    output = io.BytesIO()
    with pytest.raises(direct_file.DirectFileError):
        await direct_file._save_response(response, output, tmp_path, 5)
    assert output.getvalue() == (b"1234" if length is None else b"")


@pytest.mark.asyncio
@pytest.mark.parametrize("succeed", [True, False])
async def test_upload_retries_reuse_file_and_finally_close(monkeypatch, tmp_path, succeed):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    settings.tmp_dir.mkdir()
    attempts = []
    captured = []

    async def fetch(url, file, folder, limit, *, blocked_ips, timeout, progress, admit, headers=None):
        assert timeout == settings.direct_download_timeout
        captured.append(file)
        file.write(b"image data")
        progress(10, 10)
        assert not list(Path(folder).iterdir())
        return "file.zip", 10

    async def bot(method, request_timeout):
        assert request_timeout == settings.direct_upload_timeout
        assert not captured[0].closed
        content = b"".join([chunk async for chunk in method.document.read(None)])
        attempts.append(content)
        if len(attempts) < 3 or not succeed:
            raise TimeoutError

    status = SimpleNamespace(message_id=8, edit_text=AsyncMock(), delete=AsyncMock())
    message = SimpleNamespace(reply=AsyncMock(return_value=status), from_user=SimpleNamespace(id=5),
                              chat=SimpleNamespace(id=5), message_id=4)
    monkeypatch.setattr(relay, "download_direct_file", AsyncMock(side_effect=fetch))
    monkeypatch.setattr(relay, "_queue", relay.TransferQueue())
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await relay.direct_transfer(message, SimpleNamespace(args="https://example.org/file.zip"), bot, settings)

    assert attempts == [b"image data"] * 3
    assert captured[0].closed
    assert not list(settings.tmp_dir.iterdir())
    relay.download_direct_file.assert_awaited_once()
    if succeed:
        status.delete.assert_awaited_once()
    else:
        assert "۳ بار تلاش" in status.edit_text.await_args.args[0]
        assert "ارسال در مهلت این تلاش تأیید نشد" in status.edit_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "reason"), [
    (TimeoutError(), "مهلت دانلود تمام شد"),
    (aiohttp.SocketTimeoutError(), "برای مدتی داده‌ای نفرستاد"),
    (aiohttp.ClientPayloadError(), "فایل رو ناقص فرستاد"),
])
async def test_direct_download_reports_failure_stage_and_cause(monkeypatch, tmp_path, error, reason):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    settings.tmp_dir.mkdir()
    status = SimpleNamespace(message_id=8, edit_text=AsyncMock())
    message = SimpleNamespace(reply=AsyncMock(return_value=status), from_user=SimpleNamespace(id=5),
                              chat=SimpleNamespace(id=5), message_id=4)
    monkeypatch.setattr(relay, "download_direct_file", AsyncMock(side_effect=error))
    await relay.transfer_file(message, "https://example.org/file.zip", None, settings)
    text = status.edit_text.await_args.args[0]
    assert "نتونستم فایل رو دانلود کنم" in text and reason in text


@pytest.mark.asyncio
@pytest.mark.parametrize("during_backoff", [False, True])
async def test_total_upload_deadline_closes_file_and_ends_retries(monkeypatch, tmp_path, during_backoff):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    assert settings.direct_upload_timeout == 3600
    settings = settings.model_copy(update={"direct_upload_timeout": 0.02})
    settings.tmp_dir.mkdir()
    files = []

    async def fetch(url, file, *args, **kwargs):
        files.append(file)
        file.write(b"content")
        return "file.zip", 7

    async def bot(method, request_timeout):
        assert request_timeout == 0.02
        assert b"".join([chunk async for chunk in method.document.read(None)]) == b"content"
        if during_backoff:
            raise TimeoutError  # Retry backoff is also part of the budget.
        await asyncio.Future()  # Telegram hasn't returned a response yet.

    status = SimpleNamespace(message_id=8, edit_text=AsyncMock(), delete=AsyncMock())
    message = SimpleNamespace(reply=AsyncMock(return_value=status), from_user=SimpleNamespace(id=5),
                              chat=SimpleNamespace(id=5), message_id=4)
    monkeypatch.setattr(relay, "download_direct_file", fetch)
    monkeypatch.setattr(relay, "_queue", relay.TransferQueue())
    upload = AsyncMock(side_effect=bot)
    await relay.transfer_file(message, "https://example.org/file.zip", upload, settings)

    upload.assert_awaited_once()
    assert files[0].closed
    assert not relay._queue.active
    assert "وقت ارسال تموم شد" in status.edit_text.await_args.args[0]
    assert status.edit_text.await_args.kwargs["reply_markup"] is None


@pytest.mark.asyncio
async def test_cancelled_waiter_releases_place():
    q = relay.TransferQueue()
    first = [q.join(user) for user in (1, 2, 3)]
    waiting, position = q.join(4)
    assert position == 1
    waiting.cancel()
    q.finish(4, waiting)
    next_job, position = q.join(5)
    assert position == 1
    q.finish(1, first[0][0])
    await next_job
    assert q.active == {2, 3, 5}
