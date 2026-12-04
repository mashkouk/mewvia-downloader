"""Admin /status panel: live tasks plus server statistics."""

from __future__ import annotations

from contextlib import suppress

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from app.config import Settings
from app.ui.status_board import collect_stats, render_status, snapshot

router = Router(name="status")


def _allowed(user_id: int | None, settings: Settings) -> bool:
    return user_id is not None and (settings.is_admin(user_id) or user_id == settings.bot_api_owner_id)


@router.message(Command("status"), F.chat.type == ChatType.PRIVATE)
async def status_command(message: Message, settings: Settings) -> None:
    if not _allowed(message.from_user.id if message.from_user else None, settings):
        await message.reply("⛔️ وضعیت ربات فقط برای ادمین‌هاست.")
        return
    text, keyboard = render_status(snapshot(), await collect_stats())
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(F.data.startswith("status:"))
async def status_callback(query: CallbackQuery, settings: Settings) -> None:
    if not _allowed(query.from_user.id if query.from_user else None, settings):
        await query.answer("⛔️ دسترسی نداری.", show_alert=True)
        return
    page = 1
    parts = (query.data or "").split(":")
    if len(parts) == 3 and parts[1] == "page" and parts[2].isdigit():
        page = int(parts[2])
    text, keyboard = render_status(snapshot(), await collect_stats(), page)
    await query.answer()
    if query.message is not None:
        with suppress(TelegramBadRequest):
            await query.message.edit_text(text, reply_markup=keyboard)
