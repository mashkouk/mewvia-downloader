"""Byte-based Telegram transfer status, independent of the streaming loop."""

import asyncio
import re
import subprocess
import time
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

_BYTES_SENT_RE = re.compile(r"bytes_sent:(\d+)")
_PEER_RE = re.compile(r"149\.154\.\d+\.\d+:443")


def telegram_upload_bytes() -> int:
    """Live upload progress of the local Bot API towards Telegram servers.

    Sums TCP `bytes_sent` of this host's established connections to Telegram
    DCs (149.154.x.x:443) via `ss`. The bot user cannot see the Bot API
    process's owner, but destination-IP matching needs no privilege and the
    counters are visible to everyone. Returns 0 when unavailable; callers
    then keep the stage-2 bar at 0% with an activity cue.
    """
    try:
        out = subprocess.run(
            ["ss", "-tin", "state", "established"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 0
    total = 0
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if not _PEER_RE.search(line):
            continue
        blob = "\n".join(lines[i:i + 2])
        m = _BYTES_SENT_RE.search(blob)
        if m:
            total += int(m.group(1))
    return total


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
        # Stage-2 (Bot API -> Telegram DC) live counter, baseline-corrected.
        self._stage2_base: int | None = None
        self._stage2_done: int = 0
        self._stage2_started = 0.0

    def update(self, done: int, total: int | None) -> None:
        self._counts = (done, total)
        status_board.update(self._key, done, total)

    def _stage2_snapshot(self) -> int | None:
        """Bytes uploaded to Telegram DCs since this transfer entered stage 2.

        Runs in a worker thread (via asyncio.to_thread), so it must not touch
        asyncio: timestamps use time.monotonic() and render() derives the
        stage-2 elapsed from the same clock without needing a running loop.
        """
        current = telegram_upload_bytes()
        if not current:
            return None
        if self._stage2_base is None:
            self._stage2_base = current
            self._stage2_started = time.monotonic()
            return 0
        delta = current - self._stage2_base
        if delta < 0:  # sockets churned; re-baseline instead of going backwards
            self._stage2_base = current
            self._stage2_started = time.monotonic()
            return 0
        if delta > self._stage2_done:
            self._stage2_done = delta
        return self._stage2_done

    def render(self, elapsed: float) -> str:
        # One fact per line so the status stays readable on mobile RTL clients.
        lines = [f"<b>{self.title}</b>"]
        if self.name:
            lines.append(f"📄 <code>{escape(self.name)}</code>")
        done, total = self._counts
        timing = f"زمان: <code>{fa_digits(human_duration(elapsed))}</code>"
        if self.upload and total is not None and done >= total:
            # Stage 2 is the live upload from the local Bot API to Telegram's
            # servers: show its real byte progress like a download.
            uploaded = self._stage2_done
            s2_elapsed = max(0.0, time.monotonic() - self._stage2_started) \
                if self._stage2_base is not None else 0.0
            pct = min(100, uploaded * 100 // total) if total else 100
            lines.append(f"<code>{render_progress_bar(pct)}</code>")
            lines.append("مرحله ۲ از ۲ · آپلود روی سرور تلگرام")
            lines.append(f"حجم: <code>{human_bytes(min(uploaded, total))} از {human_bytes(total)}</code>")
            if uploaded and s2_elapsed >= 2:
                speed = uploaded / s2_elapsed
                lines.append(f"سرعت: <code>{human_bytes(speed)}/s</code>")
                lines.append(timing)
                if uploaded < total:
                    eta = fa_digits(human_duration((total - uploaded) / speed))
                    lines.append(f"باقی‌مانده: <code>{eta}</code>")
            else:
                lines.append(timing)
                if not uploaded and elapsed >= 6:
                    lines.append("⏳ منتظر شروع آپلود روی سرور تلگرام…")
            return "\n".join(lines)
        if self.upload:
            lines.append("مرحله ۱ از ۲ · انتقال فایل به Bot API")
        if total:
            lines.append(f"<code>{render_progress_bar(done * 100 // total)}</code>")
            lines.append(f"حجم: <code>{human_bytes(done)} از {human_bytes(total)}</code>")
        else:
            lines.append(f"<code>{render_activity_bar(int(elapsed // 3))}</code>")
            lines.append(f"حجم دریافتی: <code>{human_bytes(done)}</code>")
            lines.append("حجم کل: نامشخص")
        if done and elapsed >= 2:
            speed = done / elapsed
            lines.append(f"سرعت: <code>{human_bytes(speed)}/s</code>")
            lines.append(timing)
            if total and done < total:
                eta = fa_digits(human_duration((total - done) / speed))
                lines.append(f"باقی‌مانده: <code>{eta}</code>")
        else:
            lines.append(timing)
        if not done and elapsed >= 6:
            lines.append("⏳ منتظر آماده‌شدن فایل در سرور تلگرام…")
        return "\n".join(lines)

    async def _run(self) -> None:
        last = None
        delay = 0.0
        while True:
            if delay:
                await asyncio.sleep(delay)
            delay = 3.0
            if self.upload and self._counts[1] is not None and self._counts[0] >= self._counts[1]:
                try:
                    await asyncio.to_thread(self._stage2_snapshot)
                except Exception as exc:  # noqa: BLE001 - never kill the ticker
                    log.warning("stage2_snapshot_failed", error_type=type(exc).__name__,
                                error=str(exc)[:200])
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
