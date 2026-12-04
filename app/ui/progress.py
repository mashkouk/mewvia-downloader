"""Visual progress indicator and live progress bar for media operations.

Provides:
- Sleek unicode visual progress bars: [▰▰▰▰▱▱▱▱▱▱] ۳۵٪
- Dynamic loading GIF animation support with animated captions
- Resilient fallback to high-tech text progress indicators
- Background progress ticker with smooth progression
- Duck-typed interface compatible with aiogram Message (edit_text, delete, message_id)
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from aiogram import Bot, html
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.units import fa_digits
from app.media.progress_gif import get_random_loading_gif
from app.ui.emoji import EmojiRegistry, get_emoji_registry
from app.ui.rich import EditRich, allows_rich, payload, text_blocks

if TYPE_CHECKING:
    pass

log = get_logger(__name__)


_PARTIAL_BLOCKS = ("", "▤", "▥", "▦", "▧", "▨", "▩")


def render_progress_bar(percent: int, length: int = 12) -> str:
    """Format a 12-cell bar with half-step blocks, e.g. [■■■■■▦□□□□□□] ۴۵٪."""
    p = max(0, min(100, int(percent)))
    cells = length * p / 100
    full = int(cells)
    part = cells - full
    bar = "■" * full
    if full < length and part > 0:
        bar += _PARTIAL_BLOCKS[min(6, max(1, round(part * 7)))]
    bar += "□" * (length - len(bar))
    return f"[{bar}]  {fa_digits(str(p))}٪"


def render_activity_bar(step: int = 0) -> str:
    """A moving marker, with no implication of a completion percentage."""
    offset = step % 10
    return "▱" * offset + "▰▰" + "▱" * (10 - offset)


def format_progress_caption(
    stage_title: str,
    percent: int | None,
    registry: EmojiRegistry | None = None,
    detail: str | None = None,
    *,
    sub_title: str | None = None,
    extra_line: str | None = None,
) -> str:
    """Format sleek, clean progress message or animation caption.

    Layout is strictly: title (and optional context lines) on top, progress bar
    last. Nothing is rendered below the bar — explanatory one-liners there were
    noise.
    """
    # Avoid double icon or double wrapping if stage_title is already formatted
    if "<" in stage_title and ">" in stage_title:
        title_block = stage_title
    else:
        if "دانلود" in stage_title:
            ic_icon = registry.text("download") if registry else "📥"
        else:
            ic_icon = registry.text("processing") if registry else "⏳"
        title_block = f"{ic_icon} <b>{html.quote(stage_title)}</b>"

    lines = [title_block]

    if sub_title:
        lines.append(sub_title)
    if extra_line:
        lines.append(extra_line)

    if detail:
        lines.append(html.quote(detail))
    if percent is not None:
        lines.append(f"<code>{render_progress_bar(percent)}</code>")
    else:
        lines.append(f"<code>{render_activity_bar()}</code>")

    return "\n".join(lines)


class ProgressController:
    """Live progress indicator controller for long-running media operations."""

    async def edit_progress_rich(self, text: str) -> None:
        if not self.is_animation and allows_rich(self.bot, self.chat_id):
            try:
                await self.bot(EditRich(chat_id=self.chat_id, message_id=self.message_id,
                                        rich_message=payload(text_blocks(text))))
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message.lower():
                    return
            except TelegramNotFound:
                pass
        await self.edit_text(text)

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int,
        is_animation: bool,
        stage_title: str,
        registry: EmojiRegistry | None = None,
        auto_tick: bool = False,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.is_animation = is_animation
        self.stage_title = stage_title
        self.percent: int | None = 15 if auto_tick else None
        self.registry = registry
        self._completed = False
        self._last_edit_time = time.perf_counter()
        self._tick_task: asyncio.Task[None] | None = None

        if auto_tick:
            self._tick_task = asyncio.create_task(self._ticker_loop())

    async def _ticker_loop(self) -> None:
        """Gradually advance the progress percentage while the operation runs."""
        steps = [
            (25, 1.8),
            (42, 2.0),
            (58, 2.2),
            (73, 2.5),
            (86, 2.8),
            (94, 3.0),
        ]
        for pct, delay in steps:
            try:
                await asyncio.sleep(delay)
                if self._completed:
                    break
                await self.update_stage(
                    self.stage_title,
                    percent=pct,
                    from_ticker=True,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.debug("progress_ticker_tick_failed", error=str(exc))
                break

    @classmethod
    async def start(
        cls,
        bot: Bot,
        chat_id: int,
        reply_to_id: int | None = None,
        initial_stage: str = "در حال پردازش رسانه…",
        session: AsyncSession | None = None,
        replace_msg: Message | None = None,
        auto_tick: bool = False,
    ) -> ProgressController:
        """Instantiate and send a progress indicator (GIF or text) into the chat."""
        registry: EmojiRegistry | None = None
        try:
            registry = get_emoji_registry()
            await registry.refresh_premium_flag()
            await registry.load()
        except Exception:
            pass

        # Check for configured loading GIF
        gif_file_id: str | None = None
        try:
            gif_file_id = await get_random_loading_gif(session)
        except Exception as exc:
            log.warning("get_random_loading_gif_failed", error=str(exc))

        caption = format_progress_caption(
            initial_stage, percent=(15 if auto_tick else None), registry=registry
        )

        if replace_msg is not None:
            try:
                await replace_msg.edit_text(caption, reply_markup=None, parse_mode="HTML")
                return cls(bot, chat_id, replace_msg.message_id, False, initial_stage,
                           registry=registry, auto_tick=auto_tick)
            except Exception:
                pass

        # Try sending as animation if GIF is available
        if gif_file_id:
            try:
                sent_anim = await bot.send_animation(
                    chat_id=chat_id,
                    animation=gif_file_id,
                    caption=caption,
                    parse_mode="HTML",
                    reply_to_message_id=reply_to_id,
                )
                if sent_anim and sent_anim.message_id:
                    if replace_msg is not None:
                        try:
                            await replace_msg.delete()
                        except Exception:
                            pass
                    return cls(
                        bot=bot,
                        chat_id=chat_id,
                        message_id=sent_anim.message_id,
                        is_animation=True,
                        stage_title=initial_stage,
                        registry=registry,
                        auto_tick=auto_tick,
                    )
            except Exception as anim_exc:
                log.warning("send_loading_animation_failed_fallback_text", error=str(anim_exc))

        # Fallback to high-tech text message progress indicator
        sent_msg = await bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode="HTML",
            reply_to_message_id=reply_to_id,
        )
        if sent_msg and replace_msg is not None:
            try:
                await replace_msg.delete()
            except Exception:
                pass
        msg_id = sent_msg.message_id if sent_msg else 0
        return cls(
            bot=bot,
            chat_id=chat_id,
            message_id=msg_id,
            is_animation=False,
            stage_title=initial_stage,
            registry=registry,
            auto_tick=auto_tick,
        )

    async def update_stage(
        self,
        stage_title: str,
        percent: int | None = None,
        detail: str | None = None,
        *,
        sub_title: str | None = None,
        extra_line: str | None = None,
        force: bool = False,
        from_ticker: bool = False,
    ) -> None:
        """Update the displayed stage and progress bar."""
        if self._completed or not self.message_id:
            return

        self.stage_title = stage_title
        if percent is not None:
            self.percent = max(0, min(100, percent))
            if not from_ticker and self._tick_task and not self._tick_task.done():
                self._tick_task.cancel()

        now = time.perf_counter()
        if not force and (now - self._last_edit_time < 1.4):
            return
        self._last_edit_time = now

        caption = format_progress_caption(
            self.stage_title,
            self.percent,
            registry=self.registry,
            detail=detail,
            sub_title=sub_title,
            extra_line=extra_line,
        )

        try:
            if self.is_animation:
                await self.bot.edit_message_caption(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    caption=caption,
                    parse_mode="HTML",
                )
            else:
                await self.bot.edit_message_text(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    text=caption,
                    parse_mode="HTML",
                )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                log.debug("progress_edit_failed", error=str(exc))
        except Exception as exc:
            log.debug("progress_edit_error", error=str(exc))

    async def complete(self, delete: bool = True) -> None:
        """Complete the operation and cleanup the loading indicator."""
        self._completed = True
        if self._tick_task and not self._tick_task.done():
            self._tick_task.cancel()

        if delete and self.message_id:
            try:
                await self.bot.delete_message(self.chat_id, self.message_id)
            except Exception as exc:
                log.debug("progress_delete_failed", error=str(exc))
            self.message_id = 0

    async def complete_with_text(self, text: str) -> None:
        """Finish operation and display final completion text without ticker or progress bar."""
        self._completed = True
        if self._tick_task and not self._tick_task.done():
            self._tick_task.cancel()
        if not self.message_id:
            return
        try:
            if self.is_animation:
                await self.bot.edit_message_caption(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    caption=text,
                    parse_mode="HTML",
                )
            else:
                await self.bot.edit_message_text(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    text=text,
                    parse_mode="HTML",
                )
        except Exception as exc:
            log.debug("complete_with_text_failed", error=str(exc))

    async def fail(self, error_message: str) -> None:
        """Show an error message and cleanup."""
        self._completed = True
        if self._tick_task and not self._tick_task.done():
            self._tick_task.cancel()

        if self.message_id:
            if self.is_animation:
                try:
                    await self.bot.delete_message(self.chat_id, self.message_id)
                except Exception as del_exc:
                    log.warning("progress_animation_delete_failed", error=str(del_exc))
                try:
                    await self.bot.send_message(self.chat_id, error_message, parse_mode="HTML")
                except Exception as send_exc:
                    log.warning("progress_fail_send_message_failed", error=str(send_exc))
                self.message_id = 0
            else:
                try:
                    await self.bot.edit_message_text(
                        chat_id=self.chat_id,
                        message_id=self.message_id,
                        text=error_message,
                    )
                except Exception:
                    try:
                        await self.bot.send_message(self.chat_id, error_message)
                    except Exception as fallback_exc:
                        log.warning("progress_fail_fallback_send_failed", error=str(fallback_exc))

    # Duck-typing methods for compatibility with code that treats status_msg as a Message
    async def edit_text(self, text: str, reply_markup: Any = None, **kwargs: Any) -> Any:
        self._completed = True
        if self._tick_task and not self._tick_task.done():
            self._tick_task.cancel()

        markup = kwargs.get("reply_markup", reply_markup)

        if any(
            w in text
            for w in (
                "❌",
                "⚠️",
                "خطا",
                "ناموفق",
                "نیاز به",
                "متأسفانه",
                "هشدار",
                "مشکل",
                "نشد",
                "یافت نشد",
            )
        ):
            await self.fail(text)
            return self

        if not self.message_id:
            return self

        try:
            if self.is_animation:
                await self.bot.edit_message_caption(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    caption=text,
                    reply_markup=markup,
                    parse_mode="HTML",
                )
            else:
                await self.bot.edit_message_text(
                    chat_id=self.chat_id,
                    message_id=self.message_id,
                    text=text,
                    reply_markup=markup,
                    parse_mode="HTML",
                )
        except Exception as exc:
            log.debug("progress_edit_text_fallback", error=str(exc))
            try:
                if self.is_animation:
                    await self.bot.delete_message(self.chat_id, self.message_id)
                    await self.bot.send_message(
                        self.chat_id, text, reply_markup=markup, parse_mode="HTML"
                    )
                    self.message_id = 0
                else:
                    await self.bot.send_message(
                        self.chat_id, text, reply_markup=markup, parse_mode="HTML"
                    )
            except Exception as fb_exc:
                log.warning("progress_edit_fallback_send_failed", error=str(fb_exc))
        return self

    async def delete(self) -> Any:
        await self.complete(delete=True)

    async def __aenter__(self) -> ProgressController:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_val is not None:
            await self.fail(str(exc_val))
        else:
            await self.complete(delete=True)
