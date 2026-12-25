"""Actions for the music in a specific delivered download."""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import Literal

from aiogram import Bot, Router, html
from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.errors import ConversionError, MediaError
from app.media.user_transfer import check_transfer_size, size_caption, transfer_scope, upload_limit
from app.core.logging import get_logger
from app.core.quota import check_daily_quota
from app.db.repo import ConversionRepo
from app.media.downloader import (
    create_token, download_spotify_track, get_download_context, store_download_context,
)
from app.media.ffmpeg import run_ffmpeg
from app.media.jobs import run_media_job
from app.media.lyrics import build_full_lyrics_message, embed_lyrics_to_mp3, fetch_lyrics
from app.media.probe import probe as probe_media
from app.media.shazam import ShazamTrack, identify_music_from_file
from app.ui.emoji import EmojiRegistry
from app.ui.progress import render_activity_bar
from app.ui.transfer_progress import watch_download

router = Router(name="download_music_buttons")
log = get_logger(__name__)

# Telegram cannot return large videos through the public Bot API. Keep only a
# short, bounded sample of those videos, not a second copy of each download.
_PREVIEWS: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_BUSY: set[str] = set()
_TTL = 3600


class MusicFileCB(CallbackData, prefix="dlm"):
    action: Literal["song", "lyrics", "q128", "q192", "q320", "qinfo"]
    token: str


async def prepare_preview(path: Path, work_dir: Path, settings: Settings) -> bytes | None:
    """Capture enough audio to identify an oversized video, if it has audio."""
    try:
        if path.stat().st_size <= settings.download_limit:
            return None
        with tempfile.TemporaryDirectory(dir=work_dir) as scratch:
            sample = Path(scratch) / "preview.mp3"

            async def extract() -> bytes:
                await run_ffmpeg(
                    ["-i", str(path), "-vn", "-t", "35", "-ac", "1",
                     "-c:a", "libmp3lame", "-b:a", "48k", str(sample)],
                    timeout=15,
                    settings=settings,
                )
                return await asyncio.to_thread(sample.read_bytes)

            data = await run_media_job(settings, extract, stage="download_music_preview")
        return data if 0 < len(data) <= 225_000 else None
    except (MediaError, OSError):
        return None


async def _probe_quality_label(audio_path: Path | None) -> str:
    if audio_path is None:
        return ""
    try:
        info = await probe_media(audio_path)
    except Exception:  # noqa: BLE001 - quality label is best-effort display
        return ""
    if not info.audio_bitrate:
        return ""
    codec = (info.audio_codec or "").upper()
    return f"{info.audio_bitrate}kbps {codec}".strip()


def _quality_rows(token: str, quality: str) -> list[list[InlineKeyboardButton]]:
    return [
        [InlineKeyboardButton(
            text=f"🎧 کیفیت فعلی: {quality}" if quality else "🎧 کیفیت فعلی",
            callback_data=MusicFileCB(action="qinfo", token=token).pack(),
        )],
        [
            InlineKeyboardButton(text="🎵 128kbps", callback_data=MusicFileCB(action="q128", token=token).pack()),
            InlineKeyboardButton(text="🎵 192kbps", callback_data=MusicFileCB(action="q192", token=token).pack()),
            InlineKeyboardButton(text="🎵 320kbps", callback_data=MusicFileCB(action="q320", token=token).pack()),
        ],
    ]


async def music_keyboard(
    chat_id: int, owner_id: int, kind: Literal["audio", "video"], *,
    title: str = "", artist: str = "", lyrics: str | None = None,
    preview: bytes | None = None, source_message: Message | None = None, label: str = "",
    audio_path: Path | None = None,
) -> InlineKeyboardMarkup:
    token = create_token()
    quality = await _probe_quality_label(audio_path) if audio_path is not None else ""
    payload = {
        "kind": kind, "chat_id": chat_id, "owner_id": owner_id,
        "title": title, "artist": artist, "lyrics": lyrics[:3800] if lyrics else lyrics,
        "quality": quality,
        "expires": time.time() + _TTL,
    }
    if source_message and source_message.video:
        payload.update({
            "reply_to": source_message.message_id,
            "file_id": source_message.video.file_id,
            "file_size": source_message.video.file_size or 0,
        })
    if preview:
        _PREVIEWS[token] = (time.monotonic() + _TTL, preview)
        if len(_PREVIEWS) > 32:
            _PREVIEWS.popitem(last=False)
    await store_download_context(token, payload)
    rows = [[
        InlineKeyboardButton(text=f"🎵 آهنگ{label}", callback_data=MusicFileCB(action="song", token=token).pack()),
        InlineKeyboardButton(text=f"📝 متن آهنگ{label}", callback_data=MusicFileCB(action="lyrics", token=token).pack()),
    ]]
    if audio_path is not None:
        rows.extend(_quality_rows(token, quality))
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def quality_keyboard(
    chat_id: int, owner_id: int, *,
    title: str = "", artist: str = "", lyrics: str | None = None, audio_path: Path,
) -> InlineKeyboardMarkup:
    """Quality-only keyboard for audios sent outside the downloader flow (music search)."""
    token = create_token()
    quality = await _probe_quality_label(audio_path)
    await store_download_context(token, {
        "kind": "audio", "chat_id": chat_id, "owner_id": owner_id,
        "title": title, "artist": artist, "lyrics": lyrics[:3800] if lyrics else lyrics,
        "quality": quality,
        "expires": time.time() + _TTL,
    })
    return InlineKeyboardMarkup(inline_keyboard=_quality_rows(token, quality))


async def _recognize(bot: Bot, file_id: str, file_size: int, token: str, settings: Settings) -> ShazamTrack | None:
    preview = _PREVIEWS.get(token)
    if not (preview and preview[0] > time.monotonic()) and (not file_id or file_size > settings.download_limit):
        raise ConversionError("صدا برای شناسایی در دسترس نیست. دوباره از لینک دانلود کن.")

    async def identify() -> ShazamTrack | None:
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir) as folder:
            root = Path(folder)
            sample = root / "input_media"
            if preview and preview[0] > time.monotonic():
                await asyncio.to_thread(sample.write_bytes, preview[1])
            else:
                await bot.download(file_id, destination=sample)
            return await identify_music_from_file(sample, root)

    return await run_media_job(settings, identify, stage="download_music_identify")


@router.callback_query(MusicFileCB.filter())
@transfer_scope
async def handle_music_action(
    query: CallbackQuery, callback_data: MusicFileCB, bot: Bot,
    session: AsyncSession, settings: Settings,
) -> None:
    message = query.message
    token, action = callback_data.token, callback_data.action
    ctx = await get_download_context(token)
    if (not isinstance(message, Message) or not ctx or ctx.get("expires", 0) <= time.time()
            or ctx.get("chat_id") != message.chat.id):
        await query.answer("وقت این دکمه تموم شده. لینک رو دوباره بفرست.", show_alert=True)
        return
    if ctx.get("owner_id") != query.from_user.id:
        await query.answer("این دکمه فقط برای کسیه که لینک رو فرستاده.", show_alert=True)
        return
    if action == "qinfo":
        await query.answer(f"🎧 کیفیت فعلی: {ctx.get('quality') or 'نامشخص'}", show_alert=True)
        return
    media = message.audio if ctx["kind"] == "audio" else message.video
    file_id = media.file_id if media else ctx.get("file_id", "")
    file_size = (media.file_size or 0) if media else ctx.get("file_size", 0)
    limit = upload_limit(settings, message.chat.id)
    target_id = ctx.get("reply_to") or message.message_id
    reply = {
        "chat_id": message.chat.id,
        "message_thread_id": message.message_thread_id if message.is_topic_message else None,
        "reply_parameters": ReplyParameters(message_id=target_id, allow_sending_without_reply=True),
    }
    if token in _BUSY:
        await query.answer("هنوز در حال بررسی همین فایل‌ام…")
        return
    _BUSY.add(token)
    try:
        if action == "song" and ctx["kind"] == "video" and not await check_daily_quota(session, query.from_user.id, query):
            return
        await query.answer("⏳ در حال آماده‌سازی…")
        if action.startswith("q") and action != "qinfo":
            kbps = int(action[1:])
            if not await check_daily_quota(session, query.from_user.id, query):
                return
            title_q = str(ctx.get("title") or "")
            artist_q = str(ctx.get("artist") or "")
            settings.tmp_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=settings.tmp_dir) as folder:
                src = Path(folder) / "source_audio"
                dst = Path(folder) / f"audio_{kbps}k.mp3"
                await bot.download(file_id, destination=src)
                cmd = ["-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", f"{kbps}k"]
                if title_q:
                    cmd += ["-metadata", f"title={title_q}"]
                if artist_q:
                    cmd += ["-metadata", f"artist={artist_q}"]
                cmd.append(str(dst))
                await run_ffmpeg(cmd, timeout=300, settings=settings)
                if ctx.get("lyrics"):
                    try:
                        embed_lyrics_to_mp3(dst, ctx["lyrics"])
                    except Exception:  # noqa: BLE001 - lyrics embedding is best-effort
                        pass
                size_q = dst.stat().st_size
                check_transfer_size(size_q)
                if size_q > limit:
                    raise ConversionError("حجم آهنگ بیشتر از سقف ارسال است.")
                kb_q = await music_keyboard(
                    message.chat.id, query.from_user.id, "audio",
                    title=title_q, artist=artist_q, lyrics=ctx.get("lyrics") or "",
                    audio_path=dst,
                )
                await bot.send_audio(
                    audio=FSInputFile(dst),
                    title=title_q[:64] or None,
                    performer=artist_q[:64] or None,
                    caption=f"{size_caption(size_q)}\n🎧 کیفیت: {kbps}kbps MP3",
                    reply_markup=kb_q,
                    **reply,
                )
            return
        if action == "song" and ctx["kind"] == "audio" and media:
            check_transfer_size(file_size)
            if file_size > limit:
                raise ConversionError("حجم آهنگ بیشتر از سقف ارسال است.")
            await bot.send_audio(audio=file_id, caption=size_caption(file_size), **reply)
            return

        title, artist = ctx["title"], ctx["artist"]
        lyrics = ctx.get("lyrics")
        if action == "lyrics" and lyrics is None and ctx["kind"] == "audio" and title:
            lyrics = await fetch_lyrics(title, artist)
        track = ShazamTrack.from_dict(ctx["track"]) if ctx.get("track") else None
        if not lyrics or action == "song":
            if not track and not ctx.get("checked"):
                track = await _recognize(bot, file_id, file_size, token, settings)
                ctx = {**ctx, "checked": True, "track": track.to_dict() if track else None}
                await store_download_context(token, ctx)
            if track:
                title, artist = track.title, track.artist
                if action == "lyrics" and not lyrics:
                    lyrics = await fetch_lyrics(title, artist)

        if action == "lyrics":
            if lyrics:
                await store_download_context(token, {**ctx, "title": title, "artist": artist, "lyrics": lyrics[:3800]})
                await bot.send_message(text=build_full_lyrics_message(title, artist, lyrics, EmojiRegistry()), **reply)
            else:
                await bot.send_message(text="متن آهنگ پیدا نشد." if track else "آهنگ شناسایی نشد و متنی پیدا نشد.", **reply)
            return
        if not track:
            await bot.send_message(text="آهنگ داخل این فایل شناسایی نشد.", **reply)
            return

        await session.commit()

        status = await bot.send_message(text=f"<b>⬇️ دانلود آهنگ</b>\n<code>{render_activity_bar()}</code>", **reply)

        async def send_song() -> int:
            settings.tmp_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=settings.tmp_dir) as folder:
                audio = await watch_download(status, lambda: download_spotify_track(
                    title, artist, track.cover_url, Path(folder), limit,
                ), "⬇️ دانلود آهنگ")
                size = audio.stat().st_size
                check_transfer_size(size)
                if size > limit:
                    raise ConversionError("حجم آهنگ بیشتر از سقف ارسال تلگرام است.")
                await bot.send_audio(
                    audio=FSInputFile(audio), title=title[:64], performer=artist[:64], caption=size_caption(size), **reply,
                )
                return size

        try:
            size = await run_media_job(settings, send_song, stage="download_music_song")
        finally:
            with suppress(TelegramAPIError):
                await status.delete()
        await ConversionRepo(session).log_conversion(
            telegram_id=query.from_user.id, source_kind="url", target_id="dl_music", out_bytes=size,
        )
    except ConversionError as exc:
        await bot.send_message(text=f"❌ {html.quote(str(exc))}", **reply)
    except Exception as exc:
        log.warning("download_music_action_failed", action=action, error_type=type(exc).__name__)
        await bot.send_message(text="❌ نتونستم آماده‌ش کنم. یه بار دیگه امتحان کن.", **reply)
    finally:
        _BUSY.discard(token)
