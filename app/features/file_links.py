"""Receive Telegram attachments only in private chats and publish temporary links."""

import asyncio
import errno
import os
import shutil
from collections import OrderedDict
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from urllib.parse import quote

import aiohttp
from aiogram import Bot, F, Router, html
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from app.config import Settings
from app.core.errors import ConversionError
from app.core.logging import get_logger
from app.core.units import human_bytes
from app.file_links import TOKEN
from app.features.direct_transfer import transfer_file
from app.media.direct_file import DirectFileError, download_direct_file
from app.media.user_transfer import SMALL_FILE_LIMIT, admit_transfer, notify_queue, track_transfer, transfer_scope
from app.ui.transfer_progress import TransferProgress

router = Router(name="file_links")
router.message.filter(F.chat.type == ChatType.PRIVATE)
log = get_logger(__name__)
_active: dict[int, int] = {}
_FILE_LIMIT = 2_000_000_000
_CAPACITY = 6_000_000_000
_RESERVE = 512 * 1024 * 1024
_choices: OrderedDict[str, tuple[float, Message, str]] = OrderedDict()
_published_by: OrderedDict[str, tuple[float, int]] = OrderedDict()


@router.callback_query(F.data.startswith("mirror-revoke:"), F.message.chat.type == ChatType.PRIVATE)
async def revoke_mirror(query: CallbackQuery, settings: Settings) -> None:
    token = (query.data or "").removeprefix("mirror-revoke:")
    entry = _published_by.get(token)
    if (not TOKEN.fullmatch(token) or not entry or entry[0] <= monotonic() or entry[1] != query.from_user.id):
        await query.answer("این لینک دیگه قابل لغو نیست.", show_alert=True)
        return
    try:
        (settings.file_link_dir / token).unlink(missing_ok=True)
    except OSError:
        await query.answer("نتونستم لینک رو لغو کنم.", show_alert=True)
        return
    _published_by.pop(token, None)
    await query.answer("لینک لغو شد.")
    if isinstance(query.message, Message):
        await query.message.edit_text("⏹ لینک میرور لغو شد.")


async def offer_link_choice(message: Message, url: str) -> None:
    now = monotonic()
    while _choices and (len(_choices) >= 512 or next(iter(_choices.values()))[0] <= now):
        _choices.popitem(last=False)
    key = token_urlsafe(12)
    _choices[key] = (now + 600, message, url)
    await message.reply("با این لینک چی کار کنم؟", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📎 ارسال فایل", callback_data=f"mirror-choice:file:{key}"),
        InlineKeyboardButton(text="🔗 لینک میرور", callback_data=f"mirror-choice:link:{key}"),
    ]]))


@router.callback_query(F.data.startswith("mirror-choice:"))
async def choose_link_action(query: CallbackQuery, bot: Bot, settings: Settings) -> None:
    if not isinstance(query.message, Message) or query.message.chat.type != ChatType.PRIVATE:
        await query.answer("این گزینه فقط در پی‌وی کار می‌کنه.")
        return
    parts = (query.data or "").split(":", 2)
    if len(parts) != 3:
        await query.answer("این گزینه معتبر نیست.")
        return
    _, action, key = parts
    choice = _choices.get(key)
    if (not choice or choice[0] <= monotonic() or choice[1].chat.id != query.message.chat.id
            or query.from_user.id != query.message.chat.id or action not in {"file", "link"}):
        await query.answer("این گزینه منقضی شده یا برای شما نیست؛ لینک رو دوباره بفرست.", show_alert=True)
        return
    _choices.pop(key)
    await query.answer()
    with suppress(TelegramAPIError):
        await query.message.edit_reply_markup(reply_markup=None)
    _, original, url = choice
    if action == "file":
        await transfer_file(original, url, bot, settings)
    elif settings.file_link_base_url:
        await mirror_url(original, url, settings)
    else:
        await original.reply("میرور فعال نیست.")


class InvalidFile(Exception):
    pass


@asynccontextmanager
async def _waiting_status(status: Message, text: str):
    """Keep the status message alive while Telegram prepares a file, showing elapsed seconds."""
    started = monotonic()

    async def tick() -> None:
        while True:
            await asyncio.sleep(4)
            with suppress(TelegramAPIError, TimeoutError):
                async with asyncio.timeout(5):
                    await status.edit_text(f"{text} · {int(monotonic() - started)} ثانیه")

    task = asyncio.create_task(tick())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class BoundedWriter:
    def __init__(self, file, size: int, root: Path, progress: Callable[[int, int | None], None] | None = None):
        self.file = file
        self.size = size
        self.root = root
        self.progress = progress
        self.written = 0
        self.next_check = 0

    def write(self, chunk: bytes):
        self.written += len(chunk)
        if self.written > self.size:
            raise InvalidFile("حجم فایل دریافتی بیشتر از حجمی بود که تلگرام اعلام کرد.")
        if self.written >= self.next_check:
            if shutil.disk_usage(self.root).free < _RESERVE:
                raise InvalidFile("فضای موقت سرور حین دریافت پر شد.")
            self.next_check = self.written + 16 * 1024 * 1024
        if self.progress is not None:
            self.progress(self.written, self.size)
        return self.file.write(chunk)

    def flush(self):
        self.file.flush()


@router.message(F.document | F.video)
@transfer_scope
async def receive_file(message: Message, bot: Bot, settings: Settings) -> None:
    if not settings.file_link_base_url or message.chat.type != ChatType.PRIVATE:
        return
    attachment = message.document or message.video
    if attachment is None:
        return
    limit = min(settings.mirror_limit, settings.download_limit)
    size = attachment.file_size
    log.info("file_link_receive", chat=message.chat.id, size=size, name=getattr(attachment, "file_name", None),
             kind="video" if message.video else "document")
    if not size or size <= 0:
        await message.reply("⚠️ تلگرام حجم معتبر فایل رو اعلام نکرد؛ فایل رو دوباره بفرست.")
        return
    if size > limit:
        limit_label = "۲ گیگابایت" if limit == _FILE_LIMIT else human_bytes(limit)
        await message.reply(f"⚠️ حجم فایل بیشتر از سقف {limit_label} برای ساخت لینکه.")
        return

    async def fetch(stream, status):
        started = monotonic()
        async with _waiting_status(status, "⏳ در انتظار تحویل فایل از تلگرام"):
            info = await bot.get_file(attachment.file_id)
        if not info.file_path:
            raise InvalidFile("تلگرام مسیر دریافت این فایل رو برنگردوند.")
        log.info("file_link_get_file", seconds=round(monotonic() - started, 2), size=size)
        writer = BoundedWriter(stream, size, settings.file_link_dir)
        first_byte: list[float] = []

        def on_progress(done: int, total: int | None) -> None:
            if not first_byte:
                first_byte.append(monotonic())
                log.info("file_link_first_byte", seconds=round(first_byte[0] - started, 2))
            progress.update(done, total)

        async with TransferProgress(status, "⬇️ دریافت فایل از تلگرام", name=attachment.file_name) as progress:
            writer.progress = on_progress
            progress.update(0, size)
            await bot.download_file(info.file_path, destination=writer, seek=False,
                                    timeout=settings.media_download_timeout)
        elapsed = monotonic() - started
        log.info("file_link_downloaded", seconds=round(elapsed, 1), bytes=writer.written,
                 mb_per_second=round(writer.written / elapsed / 1_000_000, 1) if elapsed else None)
        if writer.written != size:
            raise InvalidFile("تلگرام فایل رو کامل نفرستاد.")
        return attachment.file_name or ("video.mp4" if message.video else "download"), size

    await _publish(message, settings, size, settings.media_download_timeout, fetch, remote=False)


@transfer_scope
async def mirror_url(message: Message, url: str, settings: Settings) -> None:
    if not settings.file_link_base_url or message.chat.type != ChatType.PRIVATE:
        return

    limit = settings.mirror_limit

    async def fetch(stream, status):
        async def admit(size: int) -> None:
            await admit_transfer(size)
            if size > SMALL_FILE_LIMIT and _active[message.chat.id] != limit:
                _reserve_mirror(message.chat.id, settings.file_link_dir, limit)

        async with TransferProgress(status, "⬇️ دانلود برای میرور") as progress:
            return await download_direct_file(
                url, stream, settings.file_link_dir, limit,
                blocked_ips=settings.leech_blocked_ips, timeout=settings.direct_download_timeout,
                progress=progress.update,
                admit=admit,
            )

    await _publish(message, settings, limit, settings.direct_download_timeout, fetch, remote=True)


def _reserve_mirror(user: int, root: Path, size: int) -> None:
    stored = 0
    for path in root.iterdir():
        if TOKEN.fullmatch(path.name):
            with suppress(FileNotFoundError):
                stored += path.stat().st_size
    pending = sum(_active.values()) - _active[user] + size
    if stored + pending > _CAPACITY or shutil.disk_usage(root).free < pending + _RESERVE:
        raise InvalidFile("فضای موقت پره؛ چند دقیقه بعد دوباره امتحان کن.")
    _active[user] = size


async def _publish(message, settings: Settings, reservation: int, timeout: int, fetch, *, remote: bool) -> None:
    user = message.chat.id
    track_transfer("میرور")
    if user in _active:
        await message.reply("⏳ فایل قبلی‌ات هنوز در حال دریافته؛ بعد از پایانش دوباره بفرست.")
        return
    root = settings.file_link_dir
    token = token_urlsafe(32)
    staging = root / f"part-{token}"
    published = root / token
    _active[user] = 0
    status = None
    try:
        status = await message.reply("⬇️ در حال دریافت فایل و ساخت لینک…")
        async def waiting(position: int) -> None:
            with suppress(TelegramAPIError, TimeoutError):
                async with asyncio.timeout(5):
                    await status.edit_text(f"⏳ توی صف فایل‌های حجیم هستی · نوبت {position}")
        notify_queue(waiting)
        try:
            if not remote:
                await admit_transfer(reservation)
            _reserve_mirror(user, root, min(reservation, SMALL_FILE_LIMIT) if remote else reservation)
            async with asyncio.timeout(timeout):
                with staging.open("xb") as stream:
                    name, size = await fetch(stream, status)
                    await admit_transfer(size)
                    os.fchmod(stream.fileno(), 0o640)
                os.utime(staging, None)
                staging.rename(published)
        except (TelegramAPIError, aiohttp.ClientError, OSError, TimeoutError, InvalidFile, DirectFileError, ConversionError, ValueError) as exc:
            if isinstance(exc, (InvalidFile, DirectFileError, ConversionError)):
                reason = str(exc)
            elif isinstance(exc, TimeoutError):
                reason = "مهلت دانلود از لینک تمام شد." if remote else "مهلت دریافت فایل از تلگرام تمام شد."
            elif isinstance(exc, TelegramRetryAfter):
                reason = "تلگرام موقتاً دریافت فایل رو محدود کرده؛ کمی بعد امتحان کن."
            elif isinstance(exc, (TelegramNetworkError, aiohttp.ClientError)):
                reason = ("ارتباط با سرور لینک قطع شد یا برقرار نشد." if remote else
                          "ارتباط با سرویس دریافت فایل تلگرام قطع شد یا برقرار نشد.")
            elif isinstance(exc, TelegramAPIError):
                reason = "تلگرام درخواست دریافت این فایل رو نپذیرفت."
            elif isinstance(exc, ValueError):
                reason = "لینک یا مسیر دریافت فایل معتبر نبود."
            elif exc.errno in (errno.ENOSPC, errno.EDQUOT):
                reason = "فضای موقت سرور کافی نیست."
            else:
                reason = "خواندن فایل تلگرام یا ذخیرهٔ موقت روی سرور ممکن نبود."
            await status.edit_text(f"❌ لینک ساخته نشد.\n{html.quote(reason)}")
            return
        name = name.replace("\\", "/")
        name = name.rsplit("/", 1)[-1].strip()[:100] or "download"
        if name in {".", ".."}:
            name = "download"
        url = f"{settings.file_link_base_url.rstrip('/')}/f/{token}/{quote(name, safe='')}"
        now = monotonic()
        while _published_by and (len(_published_by) >= 2048 or next(iter(_published_by.values()))[0] <= now):
            _published_by.popitem(last=False)
        _published_by[token] = (now + 1800, user)
        await status.edit_text(
            f'✅ <a href="{html.quote(url)}">دانلود مستقیم فایل</a>\n'
            f"حجم: <code>{human_bytes(size)}</code> · اعتبار: ۳۰ دقیقه\n"
            "هر کسی لینک رو داشته باشه می‌تونه فایل رو دانلود کنه.",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="لغو لینک", callback_data=f"mirror-revoke:{token}",
            )]]),
        )
    except asyncio.CancelledError:
        if status is not None:
            with suppress(TelegramAPIError, TimeoutError):
                async with asyncio.timeout(5):
                    await status.edit_text("⏹ ساخت لینک متوقف شد.")
        raise
    except OSError:
        await message.reply("❌ فضای موقت دریافت فایل در دسترس نیست.")
    finally:
        _active.pop(user, None)
        with suppress(OSError):
            staging.unlink(missing_ok=True)
