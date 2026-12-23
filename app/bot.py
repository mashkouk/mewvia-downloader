"""Wire the standalone Telegram routes without importing other Mewvia features."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.logging import get_logger
from app.core.units import fa_digits, human_bytes
from app.db import access
from app.ui.rich import edit_rich, send_rich, text_blocks

log = get_logger(__name__)

HOME = (
    "<b>⬇️ دانلودر</b>\n"
    "لینک ویدیو، آهنگ یا پست رو همین‌جا بفرست تا دانلود شروع بشه.\n\n"
    "دنبال آهنگی یا لینک مستقیم داری؟ دکمه‌های پایین رو ببین."
)
LYRICS_HELP = "برای پیدا کردن متن آهنگ، این‌طوری بفرست: <code>/lyrics نام خواننده | نام آهنگ</code>"


class AccessMiddleware(BaseMiddleware):
    def __init__(self, settings: Settings, factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self.settings = settings
        self.factory = factory

    async def __call__(self, handler: Callable[..., Awaitable[Any]], event: Any, data: dict) -> Any:
        user = data.get("event_from_user")
        chat = data.get("event_chat")
        if isinstance(event, Update) and event.my_chat_member is not None:
            return await handler(event, data)
        if chat is None or user is None:
            return None
        private = chat.type == ChatType.PRIVATE
        owner = private and user.id == self.settings.bot_api_owner_id
        if chat.type != ChatType.PRIVATE and (
            not self.settings.allow_groups or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP)
        ):
            return None
        if not owner and self.settings.allowed_user_ids and (
            user.id not in self.settings.allowed_user_ids and not self.settings.is_admin(user.id)
        ):
            if private:
                log.info("access_dropped", reason="not_allowed", user=user.id, chat=chat.id)
            return None
        if self.factory is not None and not owner:
            async with self.factory() as check:
                if await access.denied(check, user.id, chat.id, not private):
                    log.info("access_dropped", reason="blocked", user=user.id, chat=chat.id, private=private)
                    return None
        result = await handler(event, data)
        if (self.factory is not None and result is not UNHANDLED and isinstance(event, Update)
                and (event.message is not None or event.callback_query is not None) and not user.is_bot):
            text = event.message.text if event.message else None
            command = (text or "").split(maxsplit=1)
            verb = command[0].split("@", 1)[0].lower() if command else ""
            started = private and verb == "/start"
            try:
                async with self.factory.begin() as metrics:
                    if not private:
                        await access.record_group(metrics, chat)
                    await access.record_user(metrics, user, started=started,
                                             private=private and not started, group=not private)
                    if not started and not owner:
                        await access.record_usage(metrics, user.id, chat.id, private=private)
            except SQLAlchemyError as exc:
                log.warning("access_metrics_unavailable", error_type=type(exc).__name__)
        return result


class DatabaseMiddleware(BaseMiddleware):
    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self.factory = factory

    async def __call__(self, handler: Callable[..., Awaitable[Any]], event: Any, data: dict) -> Any:
        async with self.factory() as session:
            data["session"] = session
            result = await handler(event, data)
            await session.commit()
            return result


def build_bot(settings: Settings) -> Bot:
    if settings.uses_local_api:
        api = TelegramAPIServer.from_base(settings.telegram_api_url.rstrip("/"), is_local=True)
        session = AiohttpSession(api=api, timeout=300)
    else:
        session = AiohttpSession(timeout=300)
    return Bot(settings.bot_token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


def _home_keyboard(admin: bool, *, bot_api_owner: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🎬 دانلود رسانه", callback_data="home:media"),
         InlineKeyboardButton(text="📎 فایل مستقیم", callback_data="home:file")],
        [InlineKeyboardButton(text="🎵 جست‌وجوی آهنگ", callback_data="msearch:prompt"),
         InlineKeyboardButton(text="🎙 متن و تشخیص آهنگ", callback_data="home:music")],
        [InlineKeyboardButton(text="📥 دانلودهای من", callback_data="downloads:open")],
    ]
    if admin:
        rows.append([InlineKeyboardButton(text="مدیریت کوکی اینستاگرام", callback_data="igc:list")])
        rows.append([InlineKeyboardButton(text="🧹 پاکسازی هارد", callback_data="admin:disk")])
    if bot_api_owner:
        rows.append([InlineKeyboardButton(text="⚙️ تنظیمات مالک", callback_data="access:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _open_text_message(message: Message, text: str, markup: InlineKeyboardMarkup) -> None:
    """Show a text screen from a tapped message.

    Media messages (photo/video/audio with a caption) have no text to edit,
    so the screen is sent as a fresh message instead of failing in place.
    """
    if message.text:
        await edit_rich(message, text_blocks(text), text, markup=markup)
    else:
        await send_rich(message, text_blocks(text), text, markup=markup)


def _dir_size_bytes(root: Path) -> int:
    total = 0
    stack = [root]
    while stack:
        try:
            entries = list(stack.pop().iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir() and not entry.is_symlink():
                    stack.append(entry)
                elif entry.is_file() and not entry.is_symlink():
                    total += entry.stat().st_size
            except OSError:
                continue
    return total


def _disk_panel_text(settings: Settings, *, cleaned: tuple[int, int, int] | None = None) -> str:
    try:
        usage = shutil.disk_usage(settings.data_dir)
    except OSError:
        usage = shutil.disk_usage("/")
    cache_size = _dir_size_bytes(settings.bot_api_cache_dir) if settings.bot_api_cache_dir else 0
    lines = [
        "🧹 <b>پاکسازی هارد</b>",
        "",
    ]
    if cleaned is not None:
        cache_removed, spool_removed, freed = cleaned
        lines += [
            "✅ <b>پاکسازی انجام شد</b>",
            f"فایل کش حذف‌شده: <code>{fa_digits(str(cache_removed))}</code>",
            f"لینک قدیمی حذف‌شده: <code>{fa_digits(str(spool_removed))}</code>",
            f"فضای آزادشده: <code>{human_bytes(freed)}</code>",
            "",
        ]
    lines += [
        "📦 <b>فضای دیسک</b>",
        f"مصرف‌شده: <code>{human_bytes(usage.used)} از {human_bytes(usage.total)}</code>",
        f"فضای آزاد: <code>{human_bytes(usage.free)}</code>",
        "",
        "🗂 <b>حجم پوشه‌ها</b>",
        f"کش تلگرام: <code>{human_bytes(cache_size)}</code>",
        f"لینک‌های موقت: <code>{human_bytes(_dir_size_bytes(settings.file_link_dir))}</code>",
        f"دانلودهای موقت: <code>{human_bytes(_dir_size_bytes(settings.tmp_dir))}</code>",
    ]
    return "\n".join(lines)


def _disk_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧹 پاکسازی حالا", callback_data="admin:disk-clean")],
        [InlineKeyboardButton(text="‹ بازگشت به منو", callback_data="menu:home")],
    ])


def _cleanup_disk(settings: Settings) -> tuple[int, int, int]:
    """Prune stale Bot API cache (older than 5 min) and expired spool links."""
    from app.file_links import prune as prune_spool
    from app.media.bot_api_cache import prune as prune_cache

    cache_root = settings.bot_api_cache_dir
    spool = settings.file_link_dir

    def spool_file_count() -> int:
        try:
            return sum(1 for entry in spool.iterdir() if entry.is_file() and not entry.is_symlink())
        except OSError:
            return 0

    before_bytes = (_dir_size_bytes(cache_root) if cache_root else 0) + _dir_size_bytes(spool)
    before_count = spool_file_count()
    cache_removed = prune_cache(cache_root, 300) if cache_root else 0
    prune_spool(spool)
    after_bytes = (_dir_size_bytes(cache_root) if cache_root else 0) + _dir_size_bytes(spool)
    return cache_removed, max(0, before_count - spool_file_count()), max(0, before_bytes - after_bytes)


def _home_router() -> Router:
    from app.callbacks.nav import MenuCB
    from app.media.lyrics import build_full_lyrics_message, fetch_lyrics
    from app.ui.emoji import EmojiRegistry

    router = Router(name="standalone_home")

    @router.callback_query(F.data.in_({"home:media", "home:file", "home:music"}), F.message.chat.type == ChatType.PRIVATE)
    async def guide(query: CallbackQuery, state: FSMContext, settings: Settings) -> None:
        await query.answer()
        await state.clear()
        if not isinstance(query.message, Message):
            return
        limit = human_bytes(settings.upload_limit)
        guides = {
            "home:media": "<b>🎬 دانلود رسانه</b>\n\nلینک ویدیو، آهنگ یا پست رو بفرست؛ نیازی به دستور نیست. زیر فایل، دکمه‌های «آهنگ» و «متن آهنگ» رو می‌بینی.",
            "home:file": f"<b>📎 فایل مستقیم</b>\n\nلینک مستقیم ZIP و فایل‌های مشابه رو همین‌جا بفرست. اگر لینک پسوند نداره، از این دستور استفاده کن:\n<code>/Dme https://example.com/file</code>\n\nسقف فعلی: <b>{limit}</b> · فقط در پی‌وی",
            "home:music": "<b>🎙 متن و تشخیص آهنگ</b>\n\nاسم آهنگ رو نمی‌دونی؟ روی صدا یا ویدیو ریپلای کن و /shazam رو بفرست.\nبرای پیدا کردن متن آهنگ: <code>/lyrics نام خواننده | نام آهنگ</code>",
        }
        text = guides[query.data]
        await _open_text_message(query.message, text, InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="‹ بازگشت به منو", callback_data=MenuCB(target="home").pack()),
        ]]))

    @router.message(Command("start", "help"), F.chat.type == ChatType.PRIVATE)
    async def home(message: Message, state: FSMContext, settings: Settings) -> None:
        await state.clear()
        user_id = message.from_user.id if message.from_user else None
        await send_rich(message, text_blocks(HOME), HOME, markup=_home_keyboard(
            settings.is_admin(user_id), bot_api_owner=user_id is not None and user_id == settings.bot_api_owner_id,
        ))

    @router.callback_query(MenuCB.filter(F.target.in_({"root", "home", "main", "admin"})))
    async def home_callback(query: CallbackQuery, state: FSMContext, settings: Settings) -> None:
        await query.answer()
        await state.clear()
        if isinstance(query.message, Message) and query.message.chat.type == ChatType.PRIVATE:
            user_id = query.from_user.id
            await _open_text_message(query.message, HOME, _home_keyboard(
                settings.is_admin(user_id), bot_api_owner=user_id == settings.bot_api_owner_id,
            ))

    @router.callback_query(F.data.in_({"admin:disk", "admin:disk-clean"}))
    async def disk_admin(query: CallbackQuery, state: FSMContext, settings: Settings) -> None:
        if not isinstance(query.message, Message) or query.message.chat.type != ChatType.PRIVATE:
            await query.answer()
            return
        if not settings.is_admin(query.from_user.id):
            await query.answer("این بخش فقط برای ادمین است.", show_alert=True)
            return
        await query.answer()
        await state.clear()
        if query.data == "admin:disk-clean":
            cleaned = await asyncio.to_thread(_cleanup_disk, settings)
            text = _disk_panel_text(settings, cleaned=cleaned)
        else:
            text = _disk_panel_text(settings)
        await _open_text_message(query.message, text, _disk_keyboard())

    @router.message(Command("lyrics"), F.chat.type == ChatType.PRIVATE)
    async def lyrics(message: Message, command: CommandObject) -> None:
        artist, separator, title = (command.args or "").partition("|")
        if not separator or not artist.strip() or not title.strip() or len(artist) + len(title) > 300:
            await message.reply(LYRICS_HELP)
            return
        artist, title = artist.strip(), title.strip()
        text = await fetch_lyrics(title, artist)
        if text:
            await message.reply(build_full_lyrics_message(title, artist, text, EmojiRegistry()))
        else:
            await message.reply("متن این آهنگ پیدا نشد.")

    return router


def create_dispatcher(
    settings: Settings, session_factory: async_sessionmaker[AsyncSession] | None = None
) -> Dispatcher:
    from app.admin.cookies_router import router as cookies_router
    from app.features.bot_api_settings import router as bot_api_settings_router
    from app.features.direct_transfer import router as direct_transfer_router
    from app.features.file_links import router as file_links_router
    from app.features.downloader.music_buttons import router as music_buttons_router
    from app.features.downloader.router import router as downloader_router
    from app.features.music_search.router import router as music_router
    from app.features.owner_access import router as owner_access_router
    from app.features.prices import router as prices_router
    from app.features.convert.router import router as convert_router
    from app.features.shazam.router import router as shazam_router
    from app.features.status import router as status_router
    from app.middlewares.group_guard import GroupPanelGuardMiddleware

    storage = RedisStorage.from_url(settings.redis_url, state_ttl=86400, data_ttl=86400) if settings.redis_url else MemoryStorage()
    dispatcher = Dispatcher(storage=storage, settings=settings)
    dispatcher.update.outer_middleware(AccessMiddleware(settings, session_factory))
    if session_factory is not None:
        dispatcher.update.outer_middleware(DatabaseMiddleware(session_factory))
    dispatcher.callback_query.outer_middleware(GroupPanelGuardMiddleware())
    # Specific commands and FSM inputs take precedence over URL auto-detection.
    dispatcher.include_routers(
        _home_router(), bot_api_settings_router, owner_access_router, direct_transfer_router, cookies_router, music_router,
        shazam_router, music_buttons_router, status_router, prices_router, convert_router, downloader_router, file_links_router,
    )
    return dispatcher
