import asyncio
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.core.errors import ConversionError
from app.media.downloader import _GroupDownloadLogger
from app.media.user_transfer import SMALL_FILE_LIMIT, check_transfer_size, transfer_scope, upload_limit


@pytest.mark.asyncio
async def test_small_transfer_does_not_block_or_conflict_with_heavy():
    started, finish = asyncio.Event(), asyncio.Event()
    private = SimpleNamespace(from_user=SimpleNamespace(id=92), chat=SimpleNamespace(type="private"))

    @transfer_scope
    async def transfer(message, size, wait=False):
        await asyncio.to_thread(check_transfer_size, size)
        if wait:
            started.set()
            await finish.wait()

    first = asyncio.create_task(transfer(private, SMALL_FILE_LIMIT + 1, True))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await transfer(private, SMALL_FILE_LIMIT)
        with pytest.raises(ConversionError, match="در حال انتقال"):
            await transfer(private, SMALL_FILE_LIMIT + 1)
    finally:
        finish.set()
        await first
    await transfer(private, SMALL_FILE_LIMIT + 1)


@pytest.mark.asyncio
async def test_group_cap_does_not_depend_on_format_or_backend():
    group = SimpleNamespace(from_user=SimpleNamespace(id=92), chat=SimpleNamespace(type="supergroup"))

    @transfer_scope
    async def transfer(message, size):
        check_transfer_size(size)

    await transfer(group, SMALL_FILE_LIMIT)
    with pytest.raises(ConversionError, match="توی گروه دانلودش نمی‌کنه"):
        await transfer(group, SMALL_FILE_LIMIT + 1)
    settings = Settings(telegram_api_url="http://127.0.0.1:8081", _env_file=None)
    assert upload_limit(settings, -1001) == 2_000_000_000
    assert upload_limit(settings, 92) == 2_000_000_000

    capped = Settings(telegram_api_url="http://127.0.0.1:8081", max_group_mb=100, _env_file=None)
    assert upload_limit(capped, -1001) == 100_000_000
    assert upload_limit(Settings(_env_file=None), -1001) == SMALL_FILE_LIMIT

    @transfer_scope
    async def local_group_transfer(message, settings=None, size=0):
        check_transfer_size(size)

    await local_group_transfer(group, settings=settings, size=1_500_000_000)


def test_generic_downloader_failure_is_not_reported_as_group_size_limit():
    logger = _GroupDownloadLogger()
    logger.error("HTTP Error 403: Forbidden")
    with pytest.raises(ConversionError, match="توی گروه دانلودش نمی‌کنه"):
        logger.debug("[download] File is larger than max-filesize (100000000 bytes > 52428800 bytes). Aborting.")
