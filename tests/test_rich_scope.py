from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import Chat, Message

from types import SimpleNamespace

import app.bot as bot_module
from app.bot import _open_text_message, build_bot
from app.config import Settings
from app.features.downloader.action_keyboards import (
    build_audio_actions_kb,
    build_photo_actions_kb,
    build_video_actions_kb,
)
from app.ui.emoji import EmojiRegistry
from app.ui.progress import ProgressController
from app.ui.rich import edit_rich, send_rich, text_blocks


@pytest.mark.asyncio
@pytest.mark.parametrize(("chat_id", "chat_type", "owner"), [
    (7, "private", 7),
    (8, "private", 7),
    (-1007, "supergroup", 7),
    (7, "private", None),
])
async def test_all_release_messages_use_standard_methods(monkeypatch, chat_id, chat_type, owner):
    bot = build_bot(Settings(bot_token="123:fake", bot_api_owner_id=owner, _env_file=None))
    invoke = AsyncMock(return_value=True)
    monkeypatch.setattr(type(bot), "__call__", invoke)
    message = Message(message_id=1, date=datetime.now(timezone.utc),
                      chat=Chat(id=chat_id, type=chat_type)).as_(bot)
    text = "<b>دانلود</b>"
    await send_rich(message, text_blocks(text), text, reply=True)
    await edit_rich(message, text_blocks(text), text)
    controller = ProgressController(bot, chat_id, 1, False, "دانلود")
    await controller.edit_progress_rich(text)
    methods = [call.args[0] for call in invoke.await_args_list]
    assert [type(method) for method in methods] == [SendMessage, EditMessageText, EditMessageText]


def test_back_emoji_slot_has_builtin_fallback() -> None:
    registry = EmojiRegistry()
    assert registry.fallback("back") == "↩️"
    assert registry.fallback("no_such_slot") == "❓"


def test_photo_media_back_button_label_and_callback() -> None:
    kb = build_photo_actions_kb(EmojiRegistry())
    assert kb is not None
    button = kb.as_markup().inline_keyboard[0][0]
    assert button.text == "↩️ بازگشت"
    assert button.callback_data == "menu:root"


def test_media_back_button_omitted_in_groups() -> None:
    registry = EmojiRegistry()
    assert build_photo_actions_kb(registry, -1001486351910) is None
    assert build_audio_actions_kb(registry, -1001486351910) is None
    assert build_video_actions_kb(registry, -1001486351910) is None
    assert build_photo_actions_kb(registry, 53197311) is not None


@pytest.mark.asyncio
async def test_open_text_message_sends_fresh_message_for_media(monkeypatch) -> None:
    edit = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(bot_module, "edit_rich", edit)
    monkeypatch.setattr(bot_module, "send_rich", send)
    markup = object()

    await _open_text_message(SimpleNamespace(text=None, caption="عکس"), "home", markup)  # type: ignore[arg-type]
    send.assert_awaited_once()
    edit.assert_not_awaited()
    assert send.await_args.args[2] == "home"
    assert send.await_args.kwargs["markup"] is markup

    edit.reset_mock()
    send.reset_mock()
    await _open_text_message(SimpleNamespace(text="قدیمی"), "home", markup)  # type: ignore[arg-type]
    edit.assert_awaited_once()
    send.assert_not_awaited()
