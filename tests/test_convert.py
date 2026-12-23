"""Media conversion (GIF / stickers) ported from upstream: pipeline + handlers."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType
from aiogram.types import Chat, Message, PhotoSize, User

from app.config import Settings
from app.features.convert import router as convert_router
from app.media.fit import fit_static_webp, fit_video_sticker
from app.media.kinds import MediaKind
from app.media.pipeline import convert
from app.media.probe import probe
from app.media.specs import TARGET_GIF, TARGET_WEBM_STICKER, TARGET_WEBP, allowed_targets_for


@pytest.fixture()
def png_photo(tmp_path):
    from PIL import Image, ImageDraw

    src = tmp_path / "photo.png"
    img = Image.new("RGB", (800, 400), (30, 120, 200))
    ImageDraw.Draw(img).rectangle([100, 80, 500, 300], fill=(240, 200, 40))
    img.save(src)
    return src


@pytest.fixture()
def mp4_video(tmp_path):
    src = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=640x480:rate=24",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)],
        check=True,
    )
    return src


def test_allowed_targets_exclude_animated_tgs() -> None:
    photo_targets = {t.id for t in allowed_targets_for(MediaKind.PHOTO)}
    assert photo_targets == {"webp", "webm_sticker", "gif"}
    assert allowed_targets_for(MediaKind.STICKER_ANIMATED) == []
    assert allowed_targets_for(MediaKind.AUDIO) == []


@pytest.mark.asyncio
async def test_photo_to_static_webp_sticker(png_photo, tmp_path) -> None:
    out = tmp_path / "sticker.webp"
    info = await probe(png_photo)
    await fit_static_webp(png_photo, out, info)
    assert out.stat().st_size <= 512 * 1024
    out_info = await probe(out)
    assert max(out_info.width, out_info.height) == 512


@pytest.mark.asyncio
async def test_photo_to_gif_and_video_to_webm_sticker(png_photo, mp4_video, tmp_path) -> None:
    gif = await convert(png_photo, MediaKind.PHOTO, TARGET_GIF, tmp_path)
    assert gif.path.suffix == ".mp4"
    assert gif.info.file_size > 0

    webm = await convert(mp4_video, MediaKind.VIDEO, TARGET_WEBM_STICKER, tmp_path)
    assert webm.path.suffix == ".webm"
    assert webm.info.file_size <= 256 * 1024
    assert webm.info.duration <= 3.05

    photo_webm = await convert(png_photo, MediaKind.PHOTO, TARGET_WEBM_STICKER, tmp_path)
    assert photo_webm.path.suffix == ".webm"
    assert photo_webm.info.file_size <= 256 * 1024
    assert photo_webm.info.duration <= 3.05


@pytest.mark.asyncio
async def test_convert_command_on_replied_photo_prompts(monkeypatch, tmp_path) -> None:
    stored: list[dict] = []

    async def fake_store(**kwargs):
        stored.append(kwargs)

    monkeypatch.setattr(convert_router, "store_panel", fake_store)
    chat = Chat(id=7, type=ChatType.PRIVATE)
    photo_msg = Message(
        message_id=5, date=datetime.now(timezone.utc), chat=chat,
        photo=[PhotoSize(file_id="fid", file_unique_id="uid", width=100, height=80, file_size=1234)],
    )
    sent_prompt = SimpleNamespace(message_id=9)
    reply_mock = AsyncMock(return_value=sent_prompt)
    monkeypatch.setattr(Message, "reply", reply_mock)
    command_msg = Message(
        message_id=6, date=datetime.now(timezone.utc), chat=chat, text="/convert",
        reply_to_message=photo_msg,
    )

    await convert_router.convert_command(command_msg)

    assert reply_mock.await_count == 1
    keyboard = reply_mock.await_args.kwargs["reply_markup"]
    callbacks = {b.callback_data for row in keyboard.inline_keyboard for b in row}
    assert any(c.startswith("conv:") and "webp" in c for c in callbacks)
    assert any(c.startswith("conv:") and "gif" in c for c in callbacks)
    assert stored and stored[0]["file_id"] == "fid"
    assert stored[0]["reply_to_message_id"] == 5


@pytest.mark.asyncio
async def test_incoming_photo_prompts_conversion(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(convert_router, "store_panel", AsyncMock())
    chat = Chat(id=7, type=ChatType.PRIVATE)
    message = Message(
        message_id=11, date=datetime.now(timezone.utc), chat=chat,
        from_user=User(id=7, first_name="Tester", is_bot=False),
        photo=[PhotoSize(file_id="fid2", file_unique_id="uid2", width=100, height=80, file_size=999)],
    )
    reply_mock = AsyncMock(return_value=SimpleNamespace(message_id=12))
    monkeypatch.setattr(Message, "reply", reply_mock)
    settings = Settings(data_dir=tmp_path, _env_file=None)

    await convert_router.handle_incoming_media(message, settings)

    reply_mock.assert_awaited_once()
    convert_router.store_panel.assert_awaited_once()  # type: ignore[attr-defined]
