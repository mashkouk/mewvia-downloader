"""Byte-based Telegram transfer status, independent of the streaming loop."""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from html import escape
from typing import TypeVar

from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import Message

from app.core.units import fa_digits, human_bytes, human_duration
from app.ui.progress import render_activity_bar, render_progress_bar
from app.ui.rich import edit_rich, text_blocks

T = TypeVar("T")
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
        self.started = asyncio.get_running_loop().time()

    def update(self, done: int, total: int | None) -> None:
        self._counts = (done, total)

    def render(self, elapsed: float) -> str:
        lines = [f"<b>{self.title}</b>"]
        if self.name:
            lines.append(f"📄 <code>{escape(self.name)}</code>")
        done, total = self._counts
        if self.upload:
            if total is not None and done >= total:
                return "\n".join([
                    *lines,
                    "مرحله ۲ از ۲ · در انتظار تأیید تلگرام",
                    f"<code>{render_activity_bar(int(elapsed // 3))}</code>",
                    f"📦 حجم فایل: <code>{human_bytes(total)}</code>",
                    f"⏱ زمان این تلاش: <code>{fa_digits(human_duration(elapsed))}</code>",
                    "ℹ️ فایل به سرور تلگرام تحویل شد و در حال پردازش است؛ برای فایل‌های بزرگ چند دقیقه طول می‌کشد.",
                ])
            lines.append("مرحله ۱ از ۲ · انتقال فایل به Bot API")
        size = human_bytes(done)
        if total:
            size += f" / {human_bytes(total)}"
            lines.append(f"<code>{render_progress_bar(done * 100 // total)}</code>")
            lines.append(f"📦 حجم: <code>{size}</code>")
        else:
            lines.append(f"<code>{render_activity_bar(int(elapsed // 3))}</code>")
            lines.append(f"📦 حجم: <code>{size}</code>")
            lines.append("حجم کل: نامشخص")
        if done and elapsed >= 2:
            speed = done / elapsed
            rate = f"⚡ میانگین: <code>{human_bytes(speed)}/s</code>"
            if total and done < total:
                eta = human_duration((total - done) / speed)
                rate += f" · باقی‌مانده <code>{fa_digits(eta)}</code>"
            lines.append(rate)
        return "\n".join(lines)

    async def _run(self) -> None:
        last = None
        delay = 3.0
        while True:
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
                    if hasattr(self.message, "edit_progress_rich"):
                        await self.message.edit_progress_rich(text)
                    else:
                        await edit_rich(self.message, text_blocks(text), text, markup=self.reply_markup)
                last = text
            except TelegramRetryAfter as exc:
                delay = max(delay, exc.retry_after)
            except (TelegramAPIError, TimeoutError):
                pass

    async def __aenter__(self) -> 'TransferProgress':
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._task.cancel()
        result, = await asyncio.gather(self._task, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result
