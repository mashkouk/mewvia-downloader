import os
import json
import stat
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import DeleteMessage
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, Message, User

from app.bot import _cleanup_disk, _disk_panel_text, _home_keyboard
from app.config import Settings
from app.features import bot_api_settings as panel

TEST_HASH = "a" * 32
TEST_ID = 12345679


def test_credentials_accept_any_supported_id_and_common_input_formats():
    assert panel._parse_credentials(f"API_ID={TEST_ID}\nAPI_HASH={TEST_HASH}") == (TEST_ID, TEST_HASH)
    assert panel._parse_credentials(f"API_ID=2040\nAPI_HASH={TEST_HASH}") == (2040, TEST_HASH)
    assert panel._parse_credentials(f"API ID: ۱۷۳۴۹\nAPI Hash: {TEST_HASH.upper()}") == (17349, TEST_HASH)
    assert panel._parse_credentials(f"\u200f2040 {TEST_HASH}") == (2040, TEST_HASH)
    assert panel._parse_credentials(f"0 {TEST_HASH}") is None
    assert panel._parse_credentials("API_ID=718 API_HASH=bad") is None


def test_owner_only_menu_and_restricted_file(tmp_path):
    plain = _home_keyboard(True)
    owner = _home_keyboard(False, bot_api_owner=True)
    assert all(row[0].callback_data != "bot_api:open" for row in plain.inline_keyboard)
    assert owner.inline_keyboard[-1][0].callback_data == "access:settings"
    assert not {"access:home", "bot_api:open"} & {b.callback_data for row in owner.inline_keyboard for b in row}
    panel._stage_credentials(tmp_path, TEST_ID, TEST_HASH)
    datafile = tmp_path / panel._CREDENTIAL_FILE
    assert json.loads(datafile.read_text()) == {"api_id": TEST_ID, "api_hash": TEST_HASH}
    if os.name == "posix":
        assert stat.S_IMODE(datafile.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [datafile.name]
    assert TEST_HASH not in panel._panel(Settings(data_dir=tmp_path, _env_file=None))


@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "chat_type", "allow"), [(42, "private", True), (7, "private", False), (42, "supergroup", False)])
async def test_owner_filter(actor, chat_type, allow):
    msg = Message(message_id=1, date=datetime.now(timezone.utc),
                  chat=Chat(id=actor, type=chat_type), from_user=User(id=actor, is_bot=False, first_name="Tester"))
    assert await panel.BotAPIOwner()(msg, Settings(bot_api_owner_id=42, _env_file=None)) is allow


@pytest.mark.asyncio
async def test_secure_entry_removes_message_first_and_never_echoes_secret(tmp_path):
    message = SimpleNamespace(
        text=f"API_ID={TEST_ID}\nAPI_HASH={TEST_HASH}", delete=AsyncMock(), answer=AsyncMock(),
    )
    settings = Settings(data_dir=tmp_path, _env_file=None)
    message.delete.side_effect = TelegramBadRequest(method=DeleteMessage(chat_id=1, message_id=1), message="denied")
    await panel._receive(message, settings, time.time() + 20)
    assert not list(tmp_path.iterdir())
    message.delete.side_effect = None
    await panel._receive(message, settings, time.time() - 1)
    assert not list(tmp_path.iterdir())
    await panel._receive(message, settings, time.time() + 20)
    assert (tmp_path / panel._CREDENTIAL_FILE).is_file()
    assert all(TEST_HASH not in entry.args[0] for entry in message.answer.await_args_list)


def test_admin_home_keyboard_has_disk_cleanup_option():
    admin_callbacks = {b.callback_data for row in _home_keyboard(True).inline_keyboard for b in row}
    user_callbacks = {b.callback_data for row in _home_keyboard(False).inline_keyboard for b in row}
    assert "admin:disk" in admin_callbacks
    assert "admin:disk" not in user_callbacks


def test_disk_cleanup_prunes_old_cache_and_expired_links(tmp_path):
    cache = tmp_path / "api"
    videos = cache / "token" / "videos"
    videos.mkdir(parents=True)
    old_cached = videos / "file_old.mp4"
    old_cached.write_bytes(b"old cache payload")
    fresh_cached = videos / "file_fresh.mp4"
    fresh_cached.write_bytes(b"fresh")
    old_time = time.time() - 3600
    os.utime(old_cached, (old_time, old_time))

    spool = tmp_path / "spool"
    spool.mkdir()
    expired_link = spool / ("e" * 43)
    expired_link.write_bytes(b"expired link payload")
    os.utime(expired_link, (old_time, old_time))
    fresh_link = spool / ("f" * 43)
    fresh_link.write_bytes(b"fresh")

    settings = Settings(
        data_dir=tmp_path, file_link_dir=spool, telegram_api_cache=str(cache),
        bot_token="token", _env_file=None,
    )
    cache_removed, spool_removed, freed = _cleanup_disk(settings)

    assert cache_removed == 1
    assert spool_removed == 1
    assert freed > 0
    assert not old_cached.exists()
    assert fresh_cached.exists()
    assert not expired_link.exists()
    assert fresh_link.exists()
    assert "پاکسازی هارد" in _disk_panel_text(settings)
