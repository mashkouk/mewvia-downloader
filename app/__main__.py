"""Start a single polling process for the standalone Telegram bot."""

from __future__ import annotations

import asyncio
import os
from contextlib import ExitStack

from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats
from pydantic import ValidationError
from sqlalchemy import event

from app.bot import build_bot, create_dispatcher
from app.cache.redis import close_redis, init_redis
from app.config import get_settings
from app.core.logging import get_logger, setup_logging
from app.core.temp_cleanup import download_workspace
from app.db.base import Base
from app.db.session import dispose_engine, get_sessionmaker, init_engine
from app.media.bot_api_cache import prune as prune_api_cache
from app.runtime_settings import load_runtime_settings


async def prune_api_cache_loop(settings, log) -> None:
    """Keep the local Bot API cache from growing without bound while the bot runs."""
    root = settings.bot_api_cache_dir
    if root is None:
        return
    while True:
        try:
            removed = await asyncio.to_thread(prune_api_cache, root, settings.telegram_api_cache_max_age)
            if removed:
                log.info("bot_api_cache_pruned", files=removed)
        except OSError as exc:
            log.warning("bot_api_cache_prune_failed", error=str(exc))
        await asyncio.sleep(900)


async def main() -> None:
    try:
        settings = get_settings()
        bot = build_bot(settings)
    except (ValidationError, ValueError):
        raise SystemExit("Invalid configuration. Check BOT_TOKEN and .env.example.") from None

    setup_logging(settings.log_level, settings.log_json)
    log = get_logger(__name__)
    engine = init_engine(settings)

    @event.listens_for(engine.sync_engine, "connect")
    def sqlite_pragmas(conn, _record):
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout = 5000")
        finally:
            cursor.close()

    workspace = ExitStack()
    try:
        settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        removed = workspace.enter_context(download_workspace(settings.tmp_dir))
        load_runtime_settings(settings)
        log.info("download_workspace_cleanup", abandoned_directories_removed=removed)
        settings.cookie_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if settings.redis_url:
            await init_redis(settings).ping()

        factory = get_sessionmaker()
        dispatcher = create_dispatcher(settings, factory)
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode = WAL")
            await connection.run_sync(Base.metadata.create_all)

        settings.bot_username = (await bot.me()).username or ""
        await bot.delete_webhook()
        commands = [
            BotCommand(command="start", description="راهنما"),
            BotCommand(command="dl", description="دانلود با لینک"),
            BotCommand(command="music", description="جست‌وجوی آهنگ"),
            BotCommand(command="lyrics", description="متن آهنگ"),
            BotCommand(command="shazam", description="تشخیص آهنگ"),
            BotCommand(command="price", description="قیمت ارزها"),
            BotCommand(command="convert", description="تبدیل مدیا (گیف/استیکر)"),
        ]
        await bot.set_my_commands(commands)
        await bot.set_my_commands(
            [*commands, BotCommand(command="dme", description="ارسال فایل از لینک مستقیم"),
             BotCommand(command="status", description="وضعیت ربات")],
            scope=BotCommandScopeAllPrivateChats(),
        )
        log.info("standalone_downloader_start", username=settings.bot_username)
        cleaner = asyncio.create_task(prune_api_cache_loop(settings, log))
        try:
            await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types(),
                                           close_bot_session=False)
        finally:
            cleaner.cancel()
            await asyncio.gather(cleaner, return_exceptions=True)
    finally:
        try:
            await bot.session.close()
            await close_redis()
            await dispose_engine()
        finally:
            workspace.close()


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(main())
