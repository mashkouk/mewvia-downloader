"""Byte-based Telegram transfer status, independent of the streaming loop."""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from html import escape
from typing import TypeVar

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from app.core.logging import get_logger
from app.core.units import fa_digits, human_bytes, human_duration
from app.ui import status_board
from app.ui.progress import render_activity_bar, render_progress_bar
from app.ui.rich import edit_rich, text_blocks

T = TypeVar("T")
log = get_logger(__name__)
_observer: ContextVar[Callable[[int, int | None], None] | None] = ContextVar("download_progress", default=None)


def report_download(done: int, total: int | None) -> None:
    observer = _observer.get()
    if observer is not None:
        observer(done, total)


async def watch_download(message, operation: Callable[[], Awaitable[T]], title: str = "⬇️ دانلود رسانه") -> T:
    if message is None:
        return await operation()
    async with TransferProgress(message, title) as progress:
        token = _observer.set(progress.update)
        try:
            return await operation()
        finally:
            _observer.reset(token)


class TransferProgress:
    def __init__(self, message: Message, title: str, *, upload: bool = False,
                 sample: Callable[[], int] | None = None, reply_markup=None,
                 name: str | None = None) -> None:
        self.message = message
        self.title = title
        self.upload = upload
        self.sample = sample
        self.reply_markup = reply_markup
        self.name = name
        self._counts: tuple[int, int | None] = (0, None)
        self._key = f"transfer-{id(self)}"
        self.started = asyncio.get_running_loop().time()

    def update(self, done: int, total: int | None) -> None:
        self._counts = (done, total)
        status_board.update(self._key, done, total)

    def render(self, elapsed: float) -> str:
        # Compact three-line card: title, bar, one-line stats.
        title_line = f"<b>{self.title}</b>"
        if self.name:
            title_line += f" · 📄 <code>{escape(self.name)}</code>"
        done, total = self._counts
        timing = f"زمان: <code>{fa_digits(human_duration(elapsed))}</code>"
        if self.upload and total is not None and done >= total:
            return "\n".join([
                title_line,
                f"<code>{render_activity_bar(int(elapsed // 3))}</code>",
                "مرحله ۲ از ۲ · در انتظار تأیید تلگرام",
            ])
        stats: list[str] = []
        if self.upload:
            stats.append("مرحله ۱ از ۲")
        if total:
            bar = f"<code>{render_progress_bar(done * 100 // total)}</code>"
            stats.append(f"حجم: <code>{human_bytes(done)} از {human_bytes(total)}</code>")
        else:
            bar = f"<code>{render_activity_bar(int(elapsed // 3))}</code>"
            stats.append(f"حجم: <code>{human_bytes(done)}</code> · حجم کل: نامشخص")
        if done and elapsed >= 2:
            speed = done / elapsed
            stats.append(f"سرعت: <code>{human_bytes(speed)}/s</code>")
            stats.append(timing)
            if total and done < total:
                eta = fa_digits(human_duration((total - done) / speed))
                stats.append(f"<code>{eta}</code> مانده")
        else:
            stats.append(timing)
        if not done and elapsed >= 6:
            stats.append("⏳ منتظر آماده‌شدن فایل در سرور تلگرام…")
        return "\n".join([title_line, bar, " · ".join(stats)])

    async def _run(self) -> None:
        last = None
        delay = 0.0
        while True:
            if delay:
                await asyncio.sleep(delay)
            delay = 3.0
            if self.sample is not None:
                try:
                    self.update(await asyncio.to_thread(self.sample), None)
                except OSError:
                    continue
            text = self.render(asyncio.get_running_loop().time() - self.started)
            if text == last:
                continue
            try:
                async with asyncio.timeout(5):
                    try:
                        if hasattr(self.message, "edit_progress_rich"):
                            await self.message.edit_progress_rich(text)
                        else:
                            await edit_rich(self.message, text_blocks(text), text, markup=self.reply_markup)
                    except TelegramBadRequest as exc:
                        if "message is not modified" in exc.message.lower():
                            last = text
                            continue
                        log.debug("progress_rich_edit_fallback", error=str(exc))
                        await self.message.edit_text(text)
                if not getattr(self, "_logged_tick", False):
                    self._logged_tick = True
                    done, total = self._counts
                    log.info("progress_tick", percent=int(done * 100 / total) if total else None,
                             message_id=self.message.message_id)
                last = text
            except TelegramRetryAfter as exc:
                delay = max(delay, exc.retry_after)
            except (TelegramAPIError, TimeoutError) as exc:
                log.debug("progress_edit_error", error_type=type(exc).__name__, error=str(exc))
            except Exception as exc:  # noqa: BLE001 - never let the ticker die silently
                log.warning("progress_ticker_error", error_type=type(exc).__name__, error=str(exc))

    async def __aenter__(self) -> 'TransferProgress':
        status_board.add(status_board.Task(
            key=self._key, name=self.name or self.title, title=self.title, upload=self.upload,
        ))
        status_board.update(self._key, *self._counts)
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        status_board.remove(self._key)
        self._task.cancel()
        result, = await asyncio.gather(self._task, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result
