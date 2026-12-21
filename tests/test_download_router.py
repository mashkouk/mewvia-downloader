"""Downloader router dispatch, ownership and URL-filter tests (offline)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType

from app.config import Settings
from app.media.downloader import DownloadInfo

r = importlib.import_module("app.features.downloader.router")


class DummyRegistry:
    def text(self, slot: str) -> str:
        return f"[{slot}]"

    def custom_id(self, slot: str):
        return None

    def fallback(self, slot: str) -> str:
        return f"[{slot}]"


def _info(**overrides) -> DownloadInfo:
    values = {
        "url": "https://www.tiktok.com/@user/video/123",
        "platform_key": "tiktok",
        "platform_name": "تیک‌تاک",
        "platform_icon": "🎵",
        "title": "Title",
        "duration_seconds": 30,
        "duration_str": "0:30",
        "uploader": "Uploader",
        "thumbnail_url": None,
        "is_video": True,
        "is_audio_only": False,
        "is_gallery": False,
    }
    values.update(overrides)
    return DownloadInfo(**values)


class _FakeMessage:
    def __init__(self, chat_id: int = 7) -> None:
        self.chat = SimpleNamespace(id=chat_id, type=ChatType.PRIVATE)
        self.message_id = 1
        self.from_user = SimpleNamespace(id=1, first_name="User")
        self.reply = AsyncMock(return_value=None)
        self.edit_text = AsyncMock(return_value=None)
        self.answer = AsyncMock(return_value=None)


async def _run_handle_url(monkeypatch, info: DownloadInfo):
    handler = getattr(r, "_handle_url_input", None)
    if handler is None:  # pragma: no cover - defensive for future renames
        pytest.skip("router URL handler not present")

    performed: list[dict] = []

    async def _perform(**kwargs):
        performed.append(kwargs)

    async def _ready():
        return DummyRegistry()

    class _Progress:
        @classmethod
        async def start(cls, **kwargs):
            return None

    monkeypatch.setattr(r, "probe_media_url", AsyncMock(return_value=info))
    monkeypatch.setattr(r, "check_daily_quota", AsyncMock(return_value=True))
    monkeypatch.setattr(r, "ready_registry", _ready)
    monkeypatch.setattr(r, "ProgressController", _Progress)
    monkeypatch.setattr(r, "_perform_download", _perform)
    monkeypatch.setattr(r, "store_download_context", AsyncMock())
    monkeypatch.setattr(r, "create_token", lambda: "a1b2c3d4")

    message = _FakeMessage()
    settings = SimpleNamespace(
        tmp_dir=None,
        bot_username="MewviaTestBot",
        upload_limit=1000,
        job_timeout=10,
    )
    await handler(message, info.url, AsyncMock(), AsyncMock(), settings)
    return performed, message


@pytest.mark.parametrize(
    ("overrides", "action"),
    [
        ({}, "video"),
        (
            {
                "url": "https://soundcloud.com/artist/track",
                "platform_key": "soundcloud",
                "is_video": False,
                "is_audio_only": True,
            },
            "audio",
        ),
        (
            {
                "url": "https://twitter.com/user/status/123",
                "platform_key": "twitter",
                "is_video": False,
                "is_gallery": True,
            },
            "gallery",
        ),
        (
            {
                "url": "https://open.spotify.com/track/abc",
                "platform_key": "spotify",
                "is_video": False,
                "is_audio_only": True,
            },
            "spotify_track",
        ),
    ],
)
@pytest.mark.asyncio
async def test_auto_download_dispatches_media_mode(monkeypatch, overrides, action) -> None:
    performed, _ = await _run_handle_url(monkeypatch, _info(**overrides))

    assert len(performed) == 1
    assert performed[0]["action"] == action
    assert performed[0]["ctx"]["url"] == _info(**overrides).url


@pytest.mark.asyncio
async def test_playlist_is_interactive_and_does_not_auto_download(monkeypatch) -> None:
    info = _info(
        url="https://www.youtube.com/playlist?list=abc",
        platform_key="youtube",
        platform_name="یوتیوب",
        is_playlist=True,
        playlist_count=2,
        playlist_items=(
            {"title": "One", "url": "https://example.com/1"},
            {"title": "Two", "url": "https://example.com/2"},
        ),
    )

    performed, message = await _run_handle_url(monkeypatch, info)

    assert performed == []
    assert message.reply.await_count == 2
    card = message.reply.await_args_list[-1].args[0]
    assert "دانلود" in card


def test_context_owner_mismatch_rules() -> None:
    assert r._context_owner_mismatch({"user_id": 1, "chat_id": 2}, 2, 2) is True
    assert r._context_owner_mismatch({"user_id": 1, "chat_id": 2}, 1, 3) is True
    assert r._context_owner_mismatch({"user_id": 1, "chat_id": 2}, 1, 2) is False
    assert r._context_owner_mismatch({}, 1, 2) is False
    # Non-integer/absent ownership metadata must not reject anything.
    assert r._context_owner_mismatch({"user_id": "1", "chat_id": None}, 9, 9) is False


@pytest.mark.asyncio
async def test_execute_download_rejects_foreign_callback(monkeypatch) -> None:
    monkeypatch.setattr(r, "Message", _FakeMessage)
    ctx = {"url": "https://example.com/v.mp4", "user_id": 111, "chat_id": 7}
    monkeypatch.setattr(r, "get_download_context", AsyncMock(return_value=ctx))
    perform = AsyncMock()
    quota = AsyncMock(return_value=True)
    monkeypatch.setattr(r, "_perform_download", perform)
    monkeypatch.setattr(r, "check_daily_quota", quota)

    query = SimpleNamespace(
        message=_FakeMessage(chat_id=7),
        from_user=SimpleNamespace(id=222),
        answer=AsyncMock(),
    )
    callback = SimpleNamespace(action="video", token="a1b2c3d4")

    await r.execute_download(
        query, callback, bot=AsyncMock(), session=AsyncMock(), settings=SimpleNamespace()
    )

    query.answer.assert_awaited_once_with("این دکمه فقط برای کسیه که لینک رو فرستاده.", show_alert=True)
    perform.assert_not_awaited()
    quota.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_download_rejects_foreign_callback(monkeypatch) -> None:
    monkeypatch.setattr(r, "Message", _FakeMessage)
    ctx = {"url": "https://example.com/v.mp4", "user_id": 111, "chat_id": 7}
    monkeypatch.setattr(r, "get_download_context", AsyncMock(return_value=ctx))
    edit_status = AsyncMock(return_value=True)
    monkeypatch.setattr(r, "_edit_status", edit_status)

    query = SimpleNamespace(
        message=_FakeMessage(chat_id=7),
        from_user=SimpleNamespace(id=222),
        answer=AsyncMock(),
    )

    await r.cancel_download(query, SimpleNamespace(token="a1b2c3d4"))

    query.answer.assert_awaited_once_with("این دکمه فقط برای کسیه که لینک رو فرستاده.", show_alert=True)
    edit_status.assert_not_awaited()


class _FilterMessage:
    def __init__(self, text: str, chat_type=ChatType.PRIVATE) -> None:
        self.text = text
        self.chat = SimpleNamespace(type=chat_type)


@pytest.mark.asyncio
async def test_url_filter_group_accepts_supported_platforms_and_direct_files() -> None:
    filter_obj = r.ContainsMediaUrlFilter()

    supported = await filter_obj(
        _FilterMessage(
            "این ریلز رو ببینید: https://www.instagram.com/reel/DeO_JgKIVYt/",
            ChatType.SUPERGROUP,
        )
    )
    assert supported == {
        "extracted_url": "https://www.instagram.com/reel/DeO_JgKIVYt/"
    }

    zip_url = "https://ferrari.serverhive.in/ashkan/lineage-24.0-20261126-UNOFFICIAL-hormoz.zip"
    for chat_type in (ChatType.GROUP, ChatType.SUPERGROUP):
        assert await filter_obj(_FilterMessage(zip_url, chat_type)) == {"extracted_url": zip_url}

    assert (
        await filter_obj(
            _FilterMessage("خبر: https://zoomit.ir/tech/1234", ChatType.SUPERGROUP)
        )
        is False
    )
    assert (
        await filter_obj(
            _FilterMessage("عضو شوید https://t.me/some_channel", ChatType.GROUP)
        )
        is False
    )


@pytest.mark.asyncio
async def test_url_filter_ignores_commands_and_unsafe_urls_private_or_group() -> None:
    filter_obj = r.ContainsMediaUrlFilter()
    assert await filter_obj(_FilterMessage("/dl https://youtu.be/abc")) is False
    assert await filter_obj(_FilterMessage("http://127.0.0.1/stream.mp4")) is False
    assert (
        await filter_obj(
            _FilterMessage("http://localhost/music.mp3", ChatType.SUPERGROUP)
        )
        is False
    )


@pytest.mark.asyncio
async def test_url_filter_private_chat_accepts_public_generic_link() -> None:
    filter_obj = r.ContainsMediaUrlFilter()
    result = await filter_obj(_FilterMessage("look at https://example.com/page"))
    assert result == {"extracted_url": "https://example.com/page"}


def test_channel_suffix_links_source_name_without_at_mention():
    info = _info(
        uploader="Nat Geo",
        uploader_id="natgeo",
        uploader_url="https://www.instagram.com/natgeo/",
    )
    suffix = r._channel_suffix(info)
    assert "Nat Geo" in suffix
    assert "@natgeo" not in suffix
    assert 'href="https://www.instagram.com/natgeo/"' in suffix


def test_channel_suffix_skips_youtube_channel_ids_and_unsafe_urls():
    suffix = r._channel_suffix(_info(uploader_id="UC" + "x" * 22))
    assert "Uploader" in suffix
    assert "UC" not in suffix
    assert "href" not in suffix
    assert r._channel_suffix(_info(uploader="", uploader_id="UC" + "x" * 22)) == ""
    info = _info(uploader_id="someone", uploader_url="http://127.0.0.1/private")
    assert "href" not in r._channel_suffix(info)


@pytest.mark.asyncio
async def test_download_context_carries_source_channel(monkeypatch) -> None:
    info = _info(uploader_id="natgeo", uploader_url="https://www.instagram.com/natgeo/")
    performed, _ = await _run_handle_url(monkeypatch, info)
    suffix = performed[0]["ctx"]["channel_suffix"]
    assert "Uploader" in suffix
    assert "@natgeo" not in suffix
    assert "instagram.com/natgeo" in suffix


@pytest.mark.asyncio
async def test_playlist_card_shows_source_channel(monkeypatch) -> None:
    info = _info(
        url="https://www.youtube.com/playlist?list=abc",
        platform_key="youtube",
        platform_name="یوتیوب",
        uploader_id="@somechannel",
        uploader_url="https://www.youtube.com/@somechannel",
        is_playlist=True,
        playlist_count=1,
        playlist_items=({"title": "One", "url": "https://example.com/1"},),
    )
    performed, message = await _run_handle_url(monkeypatch, info)
    assert performed == []
    card = message.reply.await_args_list[-1].args[0]
    assert "@somechannel" in card
    assert "youtube.com/@somechannel" in card


@pytest.mark.asyncio
async def test_admin_can_upload_youtube_cookies(tmp_path) -> None:
    cookie_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n"
    message = SimpleNamespace(
        document=SimpleNamespace(file_id="f", file_name="youtube.txt", file_size=len(cookie_text)),
        reply=AsyncMock(),
    )

    async def download(_path, *, destination, **_kwargs):
        destination.write(cookie_text.encode())

    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="cookies/youtube.txt")),
        download_file=download,
    )
    settings = Settings(data_dir=tmp_path, _env_file=None)

    await r.upload_cookie_file(message, bot, AsyncMock(), settings)

    target = tmp_path / "cookies" / "youtube.txt"
    assert target.read_text() == cookie_text
    assert (target.stat().st_mode & 0o777) == 0o600
    assert "ذخیره شد" in message.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_youtube_cookie_upload_rejects_non_netscape_file(tmp_path) -> None:
    message = SimpleNamespace(
        document=SimpleNamespace(file_id="f", file_name="youtube.txt", file_size=3),
        reply=AsyncMock(),
    )

    async def download(_path, *, destination, **_kwargs):
        destination.write(b"junk")

    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="cookies/youtube.txt")),
        download_file=download,
    )

    await r.upload_cookie_file(message, bot, AsyncMock(), Settings(data_dir=tmp_path, _env_file=None))

    assert not (tmp_path / "cookies" / "youtube.txt").exists()
    assert "معتبر نیست" in message.reply.await_args.args[0]


def test_final_caption_has_title_source_and_size() -> None:
    caption = r._final_caption(
        kind="video",
        title="یک ویدیوی آزمایشی",
        uploader="Nat Geo",
        platform_icon="📱",
        channel_suffix=' · <a href="https://www.instagram.com/natgeo/">@natgeo</a>',
        duration_str="0:42",
        size=4 * 1024 * 1024,
        count=None,
        bot_username="MewviaTestBot",
    )

    assert "🎬" in caption and "یک ویدیوی آزمایشی" in caption
    assert "منبع:" in caption
    assert 'href="https://www.instagram.com/natgeo/"' in caption
    assert "Nat Geo" in caption
    assert "حجم:" in caption
    assert "t.me/MewviaTestBot" not in caption
    assert "دانلود با" not in caption


def test_final_caption_omits_source_when_unknown() -> None:
    caption = r._final_caption(
        kind="audio",
        title="Track",
        uploader="",
        platform_icon="🎵",
        channel_suffix="",
        duration_str="3:10",
        size=1024,
        count=None,
        bot_username="MewviaTestBot",
    )

    assert "منبع" not in caption
    assert "سازنده" not in caption
    assert "Track" in caption


def test_final_caption_stays_within_limit_with_long_title() -> None:
    caption = r._final_caption(
        kind="video",
        title="<&>" * 200,
        uploader="Someone",
        platform_icon="📱",
        channel_suffix=' · <a href="https://x.com/a">@a</a>',
        duration_str="1:00",
        size=10 * 1024 * 1024,
        count=None,
        bot_username="MewviaTestBot",
    )

    assert len(caption) <= 1024
    assert caption.count("<b>") == caption.count("</b>")
    assert caption.count("<a ") == caption.count("</a>")


def test_final_caption_shows_full_post_description() -> None:
    description = "خط اول کپشن\nخط دوم با #هشتگ و <ویژه> & ادامه متن کامل توییت"
    caption = r._final_caption(
        kind="photo",
        title="خط اول کپشن",
        uploader="Amir",
        platform_icon="🐦",
        channel_suffix=' · <a href="https://x.com/AmirMojiry">@AmirMojiry</a>',
        duration_str="—",
        size=1024,
        count=3,
        bot_username="MewviaTestBot",
        description=description,
    )

    assert "خط اول کپشن" in caption
    assert "خط دوم با #هشتگ و &lt;ویژه&gt; &amp; ادامه متن کامل توییت" in caption
    assert 'href="https://x.com/AmirMojiry"' in caption
    assert "Amir" in caption
    assert len(caption) <= 1024


def test_final_caption_trims_long_description_and_respects_reserve() -> None:
    long_text = "متن کپشن خیلی طولانی " * 200
    caption, overflow = r._caption_and_overflow(
        kind="photo",
        title="Title",
        uploader="Someone",
        platform_icon="🐦",
        channel_suffix=' · <a href="https://x.com/a">@a</a>',
        duration_str="—",
        size=10 * 1024 * 1024,
        count=2,
        bot_username="MewviaTestBot",
        description=long_text,
        reserve=80,
    )

    assert len(caption) <= 1024 - 80
    assert "…" in caption
    assert "متن کپشن خیلی طولانی" in caption
    assert overflow
    assert long_text.strip().endswith(overflow)
    assert caption.count("<a ") == caption.count("</a>")


def test_caption_and_overflow_keeps_full_text_outside_caption() -> None:
    long_text = "A" * 3000
    caption, overflow = r._caption_and_overflow(
        kind="video",
        title="Title",
        uploader="Someone",
        platform_icon="🐦",
        channel_suffix=' · <a href="https://x.com/a">@a</a>',
        duration_str="1:00",
        size=1024,
        count=None,
        bot_username="MewviaTestBot",
        description=long_text,
    )

    assert len(caption) <= 1024
    assert "…" in caption
    assert overflow
    # The part kept in the caption plus the overflow must cover the full text.
    shown = caption.split("🐦", 1)[0].removeprefix("🎬 ").strip().removesuffix("…")
    assert long_text.startswith(shown)
    assert len(shown) + len(overflow) == len(long_text)


@pytest.mark.asyncio
async def test_send_caption_overflow_splits_long_text() -> None:
    sent: list[dict] = []

    async def fake_send(**kwargs):
        sent.append(kwargs)

    bot = SimpleNamespace(send_message=fake_send)
    await r._send_caption_overflow(
        bot, chat_id=7, text=("خط متن\n" * 1200), reply_to_message_id=55
    )

    assert len(sent) >= 2
    assert sent[0]["text"].startswith("📝 ادامهٔ کپشن:")
    assert all(item["parse_mode"] is None for item in sent)
    assert all(item["chat_id"] == 7 and item["reply_to_message_id"] == 55 for item in sent)
    assert all(len(item["text"]) <= 4096 for item in sent)


def test_gallery_caption_plain_has_description_source_and_no_html() -> None:
    caption, overflow = r._gallery_caption_plain(
        description="متن کامل توییت",
        platform_icon="🐦",
        uploader="Amir",
        uploader_id="AmirMojiry",
        uploader_url="https://x.com/AmirMojiry",
        count=3,
        size=356016,
        bot_username="leechermashkoukbot",
    )
    assert overflow == ""
    assert "🖼 متن کامل توییت" in caption
    assert "منبع: Amir" in caption
    assert "@AmirMojiry" not in caption
    assert "https://x.com/AmirMojiry" not in caption
    assert "سازنده:" not in caption
    assert "تعداد: ۳ فایل" in caption
    assert "@leechermashkoukbot" not in caption
    assert "دانلود با" not in caption
    assert "<" not in caption
    entities = r._caption_link_entities(
        caption, "Amir", "https://x.com/AmirMojiry"
    )
    assert len(entities) == 1
    ent = entities[0]
    assert ent.type == "text_link"
    assert ent.url == "https://x.com/AmirMojiry"
    raw = caption.encode("utf-16-le")
    assert raw[ent.offset * 2 : (ent.offset + ent.length) * 2].decode("utf-16-le") == "Amir"


def test_gallery_caption_plain_skips_numeric_source_id() -> None:
    caption, _overflow = r._gallery_caption_plain(
        description="متن پست",
        platform_icon="📱",
        uploader="",
        uploader_id="123456789",
        uploader_url="",
        count=2,
        size=2048,
        bot_username="leechermashkoukbot",
    )
    assert "123456789" not in caption
    assert "منبع:" not in caption
    assert r._source_display_name("12345", "natgeo") == "natgeo"
    assert r._source_display_name("", "123456789") == ""


def test_gallery_caption_link_targets_meta_source_not_post_text() -> None:
    caption, _overflow = r._gallery_caption_plain(
        description="منبع: Amir در متن خودِ پست آمده است",
        platform_icon="🐦",
        uploader="Amir",
        uploader_id="AmirMojiry",
        uploader_url="https://x.com/AmirMojiry",
        count=1,
        size=1024,
        bot_username="leechermashkoukbot",
    )
    entities = r._caption_link_entities(
        caption, "Amir", "https://x.com/AmirMojiry"
    )
    assert len(entities) == 1
    ent = entities[0]
    raw = caption.encode("utf-16-le")
    assert raw[ent.offset * 2 : (ent.offset + ent.length) * 2].decode("utf-16-le") == "Amir"
    meta_pos = caption.rfind("منبع: Amir")
    meta_offset = len(caption[: meta_pos + len("منبع: ")].encode("utf-16-le")) // 2
    assert ent.offset == meta_offset


def test_final_caption_does_not_duplicate_plain_source_name() -> None:
    caption = r._final_caption(
        kind="video",
        title="عنوان",
        uploader="Amir",
        platform_icon="🐦",
        channel_suffix=" · Amir",
        duration_str="0:10",
        size=1024,
        count=None,
        bot_username="MewviaTestBot",
    )
    assert "منبع:</b> Amir" in caption
    assert "سازنده:" not in caption
