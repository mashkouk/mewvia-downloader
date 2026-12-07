from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.features.owner_access import change_settings, pick_cap, receive_setting, settings_panel
from app.media.user_transfer import GroupFileSizeError, check_transfer_size, transfer_scope, upload_limit
from app.runtime_settings import load_runtime_settings, save_runtime_settings


@pytest.mark.asyncio
async def test_owner_limit_command_persists_separate_effective_caps(tmp_path):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    message = SimpleNamespace(answer=AsyncMock())
    await change_settings(message, SimpleNamespace(command="limits", args="۱۰۰۰ ۲۰ ۵۰۰"), settings)
    message.answer.assert_awaited_once()
    assert "ذخیره شد" in message.answer.await_args.args[0]
    restarted = Settings(data_dir=tmp_path, _env_file=None)
    load_runtime_settings(restarted)
    assert upload_limit(restarted, 1) == 50 * 1024 * 1024
    assert upload_limit(restarted, -1) == 20_000_000
    assert restarted.mirror_limit == 500_000_000

    @transfer_scope
    async def group_download(message, settings):
        check_transfer_size(20_000_001)

    group = SimpleNamespace(chat=SimpleNamespace(type="supergroup"), from_user=SimpleNamespace(id=8))
    with pytest.raises(GroupFileSizeError, match="20 MB"):
        await group_download(group, restarted)


def test_mirror_address_rejects_credentials_and_cannot_enable_listener(tmp_path):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    with pytest.raises(ValueError):
        save_runtime_settings(settings, file_link_base_url="https://files.example.org")
    settings.file_link_base_url = "https://original.example.org"
    with pytest.raises(ValueError):
        save_runtime_settings(settings, file_link_base_url="https://user:pass@files.example.org")
    save_runtime_settings(settings, file_link_base_url="https://files.example.org:8443")
    assert settings.file_link_base_url == "https://files.example.org:8443"
    restarted = Settings(data_dir=tmp_path, _env_file=None)
    load_runtime_settings(restarted)
    assert restarted.file_link_base_url == ""


@pytest.mark.asyncio
async def test_group_cap_reaches_two_gigabytes_with_local_api(tmp_path):
    settings = Settings(data_dir=tmp_path, telegram_api_url="http://127.0.0.1:8081", _env_file=None)
    save_runtime_settings(settings, max_group_mb=2000)
    restarted = Settings(data_dir=tmp_path, telegram_api_url="http://127.0.0.1:8081", _env_file=None)
    load_runtime_settings(restarted)
    assert upload_limit(restarted, -1001) == 2_000_000_000

    state = SimpleNamespace(clear=AsyncMock())
    query = SimpleNamespace(data="access:pick:group:2000", message=None, answer=AsyncMock())
    await pick_cap(query, restarted, state)
    assert restarted.max_group_mb == 2000
    with pytest.raises(ValueError):
        save_runtime_settings(restarted, max_group_mb=2001)


@pytest.mark.asyncio
async def test_owner_preset_changes_one_cap_and_default_restores_it(tmp_path):
    settings = Settings(data_dir=tmp_path, _env_file=None)
    save_runtime_settings(settings, max_private_mb=30)
    state = SimpleNamespace(clear=AsyncMock())
    query = SimpleNamespace(data="access:pick:group:40", message=None, answer=AsyncMock())
    await pick_cap(query, settings, state)
    assert (settings.max_group_mb, settings.max_private_mb) == (40, 30)
    query.data = "access:pick:group:2000"
    await pick_cap(query, settings, state)
    assert settings.max_group_mb == 40
    query.data = "access:pick:group:0"
    await pick_cap(query, settings, state)
    assert (settings.max_group_mb, settings.max_private_mb) == (0, 30)


@pytest.mark.asyncio
async def test_mirror_form_only_saves_matching_unexpired_reply(tmp_path):
    settings = Settings(data_dir=tmp_path, file_link_base_url="https://old.example.com", _env_file=None)
    state = SimpleNamespace(clear=AsyncMock(), get_data=AsyncMock(return_value={
        "owner_input": "url", "prompt_id": 10, "expires": float("inf"),
    }))
    message = SimpleNamespace(text="https://new.example.com", answer=AsyncMock(),
                              reply_to_message=SimpleNamespace(message_id=9))
    await receive_setting(message, settings, state)
    assert settings.file_link_base_url == "https://old.example.com"
    message.reply_to_message.message_id = 10
    await receive_setting(message, settings, state)
    assert settings.file_link_base_url == "https://new.example.com"
    state.clear.assert_awaited_once()
    _, keyboard = settings_panel(settings)
    actions = {b.callback_data for row in keyboard.inline_keyboard for b in row}
    assert {"access:input:url", "access:cap:private", "access:cap:group", "access:cap:mirror", "access:home", "bot_api:open"} <= actions
