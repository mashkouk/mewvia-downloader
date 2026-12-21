"""Social media & web media downloader router.

Handles links sent by users:
1. Detects URL from message (YouTube, Instagram, TikTok, Twitter/X, Pinterest, SoundCloud, etc.)
2. Probes metadata and format availability
3. For YouTube videos and all Playlists/Albums: presents interactive options (quality/format/ZIP)
4. For all other platforms: auto-downloads immediately at top speed
5. Downloads within temporary sandbox under process-wide concurrency & quota controls
6. Sends media back to the user with custom captions and thumbnails
"""

from __future__ import annotations

import asyncio
import io
import os
import re
import tempfile
import time
import zipfile
from html import unescape as html_unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiogram import Bot, F, Router, html
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandObject, StateFilter
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InputMediaPhoto,
    InputMediaVideo,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.callbacks.downloader import DownloaderCB
from app.config import Settings
from app.core.errors import ConversionError, MewviaError
from app.core.logging import get_logger
from app.core.quota import check_daily_quota
from app.core.units import fa_digits, human_bytes
from app.db.repo import ConversionRepo, InstagramCookieRepo
from app.features.direct_transfer import is_bare_file_url, transfer_file
from app.features.file_links import offer_link_choice
from app.features.downloader.action_keyboards import build_photo_actions_kb
from app.features.downloader.music_buttons import music_keyboard, prepare_preview
from app.features.registry import Feature, register
from app.filters import IsAdmin
from app.media.downloader import (
    SUPPORTED_PLATFORMS,
    DownloadInfo,
    create_token,
    detect_platform,
    download_audio,
    download_gallery,
    download_spotify_track,
    download_video,
    extract_first_url,
    find_cookie_file,
    get_download_context,
    is_safe_remote_url,
    is_supported_media_url,
    probe_media_url,
    store_download_context,
)
from app.media.jobs import run_media_job
from app.media.kinds import MediaKind
from app.media.lyrics import (
    embed_lyrics_to_mp3,
    fetch_lyrics,
)
from app.media.probe import probe
from app.media.user_transfer import (GroupFileSizeError, admit_transfer, notify_queue, size_caption,
                                     track_transfer, transfer_phase, transfer_scope, upload_limit)
from app.middlewares.group_guard import store_panel
from app.ui.emoji import EmojiRegistry, get_emoji_registry
from app.ui.kb import KB, inline_button
from app.ui.progress import ProgressController, render_activity_bar, render_progress_bar
from app.ui.rich import send_rich, text_blocks
from app.ui.styles import Style
from app.ui.texts import error_text, t
from app.ui.transfer_progress import TransferProgress, watch_download

log = get_logger(__name__)

router = Router(name="downloader")


def _gallery_downloaded_bytes(folder: Path) -> int:
    size = 0
    for path in folder.rglob("*"):
        try:
            if path.is_file():
                size += path.stat().st_size
        except FileNotFoundError:
            continue  # gallery-dl renames completed partial files.
    return size


def _add_to_zip(zip_path: Path, file_path: Path, arcname: str) -> None:
    with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(file_path, arcname=arcname)


# Containers Telegram accepts via sendVideo. After the iOS pass every one of
# these should normally be `.mp4`, but a failed conversion may leave the
# original file behind.
_VIDEO_SUFFIXES = frozenset({".mp4", ".m4v", ".mov", ".mkv", ".webm"})


def _is_video_file(path: Path) -> bool:
    return path.suffix.lower() in _VIDEO_SUFFIXES


_HANDLE_RE = re.compile(r"[A-Za-z0-9_.-]{2,64}")


def _valid_source_handle(*candidates: str) -> str:
    for raw in candidates:
        handle = str(raw or "").strip().lstrip("@")
        if not _HANDLE_RE.fullmatch(handle):
            continue
        # Numeric ids, YouTube UC… ids and Reddit t2_… ids are not usernames.
        if handle.isdigit() or handle.startswith("t2_") or (len(handle) == 24 and handle.startswith("UC")):
            continue
        return handle
    return ""


def _channel_handle(info: DownloadInfo) -> str:
    """Best-effort username of the source channel/page, e.g. ``@natgeo``."""
    candidates: list[str] = []
    if info.uploader_url:
        candidates.append(urlsplit(info.uploader_url).path.strip("/").rsplit("/", 1)[-1])
    candidates.append(info.uploader_id or "")
    handle = _valid_source_handle(*candidates)
    return f"@{handle}" if handle else ""


def _is_plausible_display_name(name: str) -> bool:
    clean = str(name or "").strip().lstrip("@")
    if not clean or clean.lower() in ("unknown", "spotify"):
        return False
    return not (
        clean.isdigit()
        or clean.startswith("t2_")
        or (len(clean) == 24 and clean.startswith("UC"))
    )


def _source_display_name(uploader: str | None, handle: str = "") -> str:
    """Human-readable source name; never a Telegram-style @mention."""
    clean = (uploader or "").strip()
    if _is_plausible_display_name(clean):
        return clean.lstrip("@")[:64]
    return _valid_source_handle(handle)[:64]


def _source_name_and_url(
    uploader: str | None,
    uploader_id: str | None,
    uploader_url: str | None,
) -> tuple[str, str]:
    """Single source rule shared by HTML and plain gallery captions."""
    url = str(uploader_url or "").strip()
    safe_url = url if url and is_safe_remote_url(url) else ""
    url_handle = urlsplit(url).path.strip("/").rsplit("/", 1)[-1] if url else ""
    handle = _valid_source_handle(url_handle, str(uploader_id or ""))
    return _source_display_name(uploader, handle), safe_url


def _channel_suffix(info: DownloadInfo) -> str:
    """Render `` · Name`` next to the platform name, linking the name to the profile."""
    name, url = _source_name_and_url(info.uploader, info.uploader_id, info.uploader_url)
    if not name:
        return ""
    if url:
        return f' · <a href="{html.quote(url)}">{html.quote(name)}</a>'
    return f" · {html.quote(name)}"


def _source_line(platform_icon: str, channel_suffix: str) -> str:
    """Turn the inline `` · @handle`` suffix into a standalone source row."""
    source = channel_suffix.strip().lstrip("·").strip()
    if not source:
        return ""
    return f"{platform_icon} <b>منبع:</b> {source}"


def _fit_html_prefix(text: str, budget: int) -> tuple[str, int]:
    """Return (escaped text within budget, number of raw characters used)."""
    if budget <= 0 or not text:
        return "", 0
    escaped = html.quote(text)
    if len(escaped) <= budget:
        return escaped, len(text)
    low, high = 0, len(text)
    best = ""
    best_n = 0
    while low <= high:
        mid = (low + high) // 2
        candidate = html.quote(text[:mid].rstrip()) + "…"
        if len(candidate) <= budget:
            best, best_n = candidate, mid
            low = mid + 1
        else:
            high = mid - 1
    if best:
        if best_n < len(text) and not text[best_n].isspace():
            boundary = max(
                text[:best_n].rfind(" "),
                text[:best_n].rfind("\n"),
                text[:best_n].rfind("\t"),
            )
            if boundary > 0:
                candidate = html.quote(text[:boundary].rstrip()) + "…"
                if len(candidate) <= budget:
                    return candidate, boundary
        return best, best_n
    return ("…" if budget >= 1 else ""), 0


def _caption_and_overflow(
    *,
    kind: str,
    title: str,
    uploader: str,
    platform_icon: str,
    channel_suffix: str,
    duration_str: str,
    size: int | None,
    count: int | None,
    bot_username: str,
    description: str = "",
    reserve: int = 0,
) -> tuple[str, str]:
    """Build the media caption plus any post text that did not fit in it.

    Kept within Telegram's 1024-character caption limit (minus *reserve* used
    by callers that prefix their own line). The full post text is shown when
    available; only if it is longer than the remaining room is it shortened
    and returned as *overflow* for a follow-up message. HTML tags are never
    sliced through.
    """
    head_icon = {"video": "🎬", "audio": "🎵", "photo": "🖼"}.get(kind, "📥")
    source = _source_line(platform_icon, channel_suffix)
    source_match = re.search(r"منبع:</b>\s*(.*)$", source)
    source_name = (
        html_unescape(re.sub(r"<[^>]+>", "", source_match.group(1))).strip().lstrip("·").strip()
        if source_match
        else ""
    )
    footer = (
        f'🐾 دانلود با <a href="https://t.me/{html.quote(bot_username)}">'
        f"@{html.quote(bot_username)}</a>"
    )

    def build(body: str) -> str:
        lines: list[str] = []
        if body:
            lines.append(body)
        if source:
            lines.append(source)
        if uploader and uploader.strip() and uploader.strip().lstrip("@").lower() not in (
            "unknown", "spotify", source_name.lower()
        ):
            lines.append(f"👤 <b>سازنده:</b> {html.quote(uploader.strip().lstrip('@')[:64])}")
        if kind == "video" and duration_str and duration_str != "—":
            lines.append(f"⏱ <b>مدت:</b> <code>{fa_digits(duration_str)}</code>")
        if count and count > 1:
            lines.append(f"🗂 <b>تعداد:</b> <code>{fa_digits(str(count))}</code> فایل")
        if size is not None:
            label = "حجم کل" if count and count > 1 else "حجم"
            lines.append(f"📦 <b>{label}:</b> <code>{human_bytes(size)}</code>")
        caption = "\n".join(lines)
        return f"{caption}\n\n{footer}" if caption else footer

    budget = 1024 - max(0, reserve)
    clean_desc = description.strip()
    clean_title = title.strip()
    overflow = ""

    if clean_desc:
        body_prefix = f"{head_icon} "
        overhead = len(build("X")) - 1
        room = budget - overhead - len(body_prefix)
        body_text, consumed = _fit_html_prefix(clean_desc, room)
        if body_text:
            caption = build(f"{body_prefix}{body_text}")
            if len(caption) <= budget:
                return caption, clean_desc[consumed:].strip()
        overflow = clean_desc

    for max_title in (90, 60, 40, 20, 0):
        body = ""
        if clean_title and max_title:
            snippet = clean_title[:max_title] + ("…" if len(clean_title) > max_title else "")
            body = f"{head_icon} <b>{html.quote(snippet)}</b>"
        caption = build(body)
        if len(caption) <= budget:
            return caption, overflow
    return footer, overflow


def _caption_link_entities(
    caption: str, name: str, url: str
) -> list[MessageEntity]:
    """Attach a text_link entity to the source name without HTML parsing."""
    clean_name = (name or "").strip()
    clean_url = (url or "").strip()
    if not clean_name or not clean_url or not is_safe_remote_url(clean_url):
        return []
    marker = f"منبع: {clean_name}"
    # The meta source line follows the post body, so the last match is the
    # intended one even when the post text itself contains the same phrase.
    idx = caption.rfind(marker)
    pos = idx + len("منبع: ") if idx >= 0 else caption.rfind(clean_name)
    if pos < 0:
        return []
    offset = len(caption[:pos].encode("utf-16-le")) // 2
    length = len(clean_name.encode("utf-16-le")) // 2
    return [
        MessageEntity(type="text_link", offset=offset, length=length, url=clean_url)
    ]


def _gallery_caption_plain(
    *,
    description: str,
    platform_icon: str,
    uploader: str,
    uploader_id: str,
    uploader_url: str,
    count: int,
    size: int,
    bot_username: str,
    reserve: int = 0,
) -> tuple[str, str]:
    """Plain-text gallery caption (no HTML parse_mode) plus overflow."""
    clean_desc = description.strip()
    source_name, _source_url = _source_name_and_url(uploader, uploader_id, uploader_url)

    def build(desc_text: str) -> str:
        blocks: list[str] = []
        if desc_text:
            blocks.append(f"🖼 {desc_text}")
        meta: list[str] = []
        if source_name:
            meta.append(f"{platform_icon} منبع: {source_name}")
        if count:
            meta.append(f"🗂 تعداد: {fa_digits(str(count))} فایل")
        meta.append(f"📦 حجم کل: {human_bytes(size)}")
        blocks.append("\n".join(meta))
        if bot_username:
            blocks.append(f"🐾 دانلود با @{bot_username}")
        return "\n\n".join(blocks)

    budget = 1024 - max(0, reserve)
    full = build(clean_desc)
    if len(full) <= budget:
        return full, ""
    meta_only = build("")
    prefix_len = len("🖼 ") + 2 if meta_only else len("🖼 ")
    room = max(0, budget - len(meta_only) - prefix_len - 1)
    if clean_desc and room > 0:
        cut = clean_desc[:room].rstrip() + "…"
        while cut and len(build(cut)) > budget:
            cut = cut[:-1].rstrip()
            if cut.endswith("…"):
                cut = cut[:-1].rstrip() + "…"
        if cut and cut != "…":
            used = len(cut) - 1 if cut.endswith("…") else len(cut)
            return build(cut), clean_desc[used:].strip()
    return meta_only[:budget], clean_desc


def _final_caption(**kwargs: Any) -> str:
    """Return only the caption text (see :func:`_caption_and_overflow`)."""
    return _caption_and_overflow(**kwargs)[0]


async def _send_caption_overflow(
    bot: Bot,
    *,
    chat_id: int,
    text: str,
    reply_to_message_id: int | None = None,
) -> None:
    """Deliver the part of a long post caption that did not fit in the media."""
    text = text.strip()
    if not text:
        return
    prefix = "📝 ادامهٔ کپشن:\n\n"
    chunk_size = 3800
    first = True
    try:
        while text:
            raw = text[:chunk_size]
            if len(text) > chunk_size:
                cut = raw.rfind("\n")
                if cut >= chunk_size // 2:
                    raw = text[:cut]
            if not raw:
                break
            text = text[len(raw):].lstrip()
            chunk = raw.strip()
            if not chunk:
                continue
            await bot.send_message(
                chat_id=chat_id,
                text=f"{prefix}{chunk}" if first else chunk,
                parse_mode=None,
                reply_to_message_id=reply_to_message_id,
            )
            first = False
    except Exception as exc:
        log.warning("caption_overflow_send_failed", error=str(exc)[:200])


async def _edit_status(status_msg: ProgressController | Message | None, text: str) -> bool:
    """Edit the status message, tolerating deleted/uneditable messages."""
    if status_msg is None:
        return False
    try:
        await status_msg.edit_text(text)
        return True
    except Exception as exc:
        log.debug("download_status_edit_failed", error=str(exc))
        return False


async def _notify_error(
    status_msg: ProgressController | Message | None,
    text: str,
    *,
    bot: Bot,
    chat_id: int,
    fallback_msg: Message | None = None,
) -> None:
    """Deliver an error through the status message, reply chain or a fresh DM."""
    if await _edit_status(status_msg, text):
        return
    try:
        if fallback_msg is not None:
            await fallback_msg.reply(text)
        else:
            await bot.send_message(chat_id=chat_id, text=text)
    except Exception as exc:
        log.debug("download_error_notify_failed", error=str(exc))


def _context_owner_mismatch(ctx: dict[str, Any], user_id: int, chat_id: int) -> bool:
    """True when the callback belongs to a different user/chat than the request."""
    owner = ctx.get("user_id")
    chat = ctx.get("chat_id")
    return (isinstance(owner, int) and owner != user_id) or (
        isinstance(chat, int) and chat != chat_id
    )


async def ready_registry() -> EmojiRegistry:
    try:
        registry = get_emoji_registry()
        await registry.refresh_premium_flag()
        await registry.load()
        return registry
    except Exception:
        return get_emoji_registry()


async def _perform_download(
    *,
    chat_id: int,
    user_id: int,
    reply_to_id: int | None,
    action: str,
    ctx: dict[str, Any],
    status_msg: Message | ProgressController | None,
    bot: Bot,
    session: AsyncSession,
    settings: Settings,
    fallback_msg: Message | None = None,
) -> None:
    """Execute the media download and send the media back to the user."""
    registry = await ready_registry()
    url = str(ctx.get("url", ""))
    platform_key = str(ctx.get("platform_key", "other"))
    platform_name = str(ctx.get("platform_name") or "رسانه")
    platform_icon = str(ctx.get("platform_icon") or "📥")
    channel_suffix = str(ctx.get("channel_suffix") or "")
    uploader = str(ctx.get("uploader") or "").strip()
    description = str(ctx.get("description") or "").strip()
    duration_str = str(ctx.get("duration_str") or "")
    title = str(ctx.get("title", "media"))
    start_time = time.perf_counter()
    limit = upload_limit(settings, chat_id)
    track_transfer(platform_key)

    async def waiting(position: int) -> None:
        await _edit_status(
            status_msg,
            f"⏳ <b>در صف فایل‌های حجیم</b>\n🔢 نوبت: <code>{fa_digits(str(position))}</code>",
        )

    notify_queue(waiting)

    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=settings.tmp_dir) as tmp_dir:
        work_dir = Path(tmp_dir)

        cookie_file_str: str | None = None
        cookie_record = None
        repo_cookie = InstagramCookieRepo(session)
        if platform_key == "instagram":
            cookie_record = await repo_cookie.get_next_cookie()
            if (
                cookie_record
                and cookie_record.cookie_text
                and cookie_record.is_active
                and cookie_record.status != "invalid"
            ):
                ig_cookie_path = work_dir / "ig_session.txt"
                ig_cookie_path.write_text(cookie_record.cookie_text, encoding="utf-8")
                cookie_file_str = str(ig_cookie_path)

        # Release database transaction so connection returns to pool during heavy download
        await session.commit()

        try:
            if action.startswith("video"):
                match = re.fullmatch(r"video_(2160|1440|1080|720|480|360|240|144)", action)
                max_h = int(match[1]) if match else None

                async def _do_video() -> Path:
                    return await download_video(
                        url,
                        work_dir,
                        max_height=max_h,
                        max_bytes=limit,
                        cookie_file=cookie_file_str,
                        **({"fit_size": True} if action == "video_fit" else {}),
                    )

                downloaded_file = await watch_download(status_msg, lambda: run_media_job(
                    settings, _do_video, stage="download_video", timeout=settings.media_download_timeout,
                ), f"⬇️ دانلود ویدیو از {platform_name}{channel_suffix}"
                )
                file_size = downloaded_file.stat().st_size
                await admit_transfer(file_size)
                transfer_phase("در حال ارسال")

                if file_size > limit:
                    limit_str = human_bytes(limit)
                    size_str = human_bytes(file_size)
                    err_msg = f"❌ حجم ویدیو {size_str}ه، ولی توی این چت تا {limit_str} می‌تونم بفرستم."
                    if platform_key == "youtube":
                        err_msg += " لینک رو دوباره بفرست و «متناسب با سقف حجم» یا یه کیفیت پایین‌تر رو بزن."
                    await _notify_error(
                        status_msg,
                        err_msg,
                        bot=bot,
                        chat_id=chat_id,
                        fallback_msg=fallback_msg,
                    )
                    return

                caption, caption_overflow = _caption_and_overflow(
                    kind="video",
                    title=title,
                    uploader=uploader,
                    platform_icon=platform_icon,
                    channel_suffix=channel_suffix,
                    duration_str=duration_str,
                    size=file_size,
                    count=None,
                    bot_username=settings.bot_username,
                    description=description,
                )

                v_w: int | None = None
                v_h: int | None = None
                v_dur: int | None = None
                try:
                    v_info = await probe(downloaded_file)
                    v_w = v_info.width if v_info.width > 0 else None
                    v_h = v_info.height if v_info.height > 0 else None
                    v_dur = int(v_info.duration) if v_info.duration > 0 else None
                except Exception:
                    pass

                video_kb = await music_keyboard(
                    chat_id, user_id, "video", preview=await prepare_preview(downloaded_file, work_dir, settings),
                )
                await _edit_status(status_msg, f"<b>⬆️ ارسال ویدیو</b>\n<code>{render_activity_bar()}</code>\nدر حال ارسال به تلگرام…")
                sent_video = await bot.send_video(
                    chat_id=chat_id,
                    video=FSInputFile(downloaded_file),
                    caption=caption[:1024],
                    width=v_w,
                    height=v_h,
                    duration=v_dur,
                    supports_streaming=True,
                    reply_to_message_id=reply_to_id,
                    reply_markup=video_kb,
                )

                if sent_video and sent_video.video:
                    await store_panel(
                        chat_id=chat_id,
                        message_id=sent_video.message_id,
                        owner_id=user_id,
                        owner_name=str(ctx.get("user_name", "کاربر")),
                        reply_to_message_id=reply_to_id,
                        kind=MediaKind.VIDEO.value,
                        file_id=sent_video.video.file_id,
                        file_size=sent_video.video.file_size or 0,
                    )
                if caption_overflow:
                    await _send_caption_overflow(
                        bot,
                        chat_id=chat_id,
                        text=caption_overflow,
                        reply_to_message_id=sent_video.message_id if sent_video else reply_to_id,
                    )

            elif action == "audio":

                async def _do_audio() -> Path:
                    return await download_audio(
                        url,
                        work_dir,
                        max_bytes=limit,
                        cookie_file=cookie_file_str,
                    )

                downloaded_file = await watch_download(status_msg, lambda: run_media_job(
                    settings, _do_audio, stage="download_audio", timeout=settings.media_download_timeout,
                ), f"🎵 دانلود صدا از {platform_name}{channel_suffix}"
                )
                file_size = downloaded_file.stat().st_size
                await admit_transfer(file_size)

                if file_size > limit:
                    limit_str = human_bytes(limit)
                    size_str = human_bytes(file_size)
                    err_msg = (
                        f"{registry.text('error')} حجم فایل صوتی ({size_str}) "
                        f"بیشتر از سقف مجاز ({limit_str}) است."
                    )
                    await _notify_error(
                        status_msg,
                        err_msg,
                        bot=bot,
                        chat_id=chat_id,
                        fallback_msg=fallback_msg,
                    )
                    return

                dur_secs = ctx.get("duration_seconds")
                dur_int = (
                    int(dur_secs) if isinstance(dur_secs, (int, float)) and dur_secs > 0 else None
                )

                # Fetch and embed lyrics if available
                lyrics = await fetch_lyrics(title, str(uploader), duration_seconds=dur_int)
                if lyrics:
                    embed_lyrics_to_mp3(downloaded_file, lyrics)
                file_size = downloaded_file.stat().st_size
                await admit_transfer(file_size)
                if file_size > limit:
                    raise ConversionError("حجم فایل بیشتر از سقف ارسال است.")

                caption, caption_overflow = _caption_and_overflow(
                    kind="audio",
                    title=title,
                    uploader=uploader,
                    platform_icon=platform_icon,
                    channel_suffix=channel_suffix,
                    duration_str=duration_str,
                    size=file_size,
                    count=None,
                    bot_username=settings.bot_username,
                    description=description,
                )

                audio_kb = await music_keyboard(chat_id, user_id, "audio", title=title, artist=str(uploader), lyrics=lyrics or "")
                await _edit_status(status_msg, f"<b>⬆️ ارسال آهنگ</b>\n<code>{render_activity_bar()}</code>\nدر حال ارسال به تلگرام…")
                sent_audio = await bot.send_audio(
                    chat_id=chat_id,
                    audio=FSInputFile(downloaded_file),
                    title=title[:64],
                    performer=uploader[:64] or None,
                    caption=caption[:1024],
                    reply_to_message_id=reply_to_id,
                    reply_markup=audio_kb,
                )

                if sent_audio and sent_audio.audio:
                    await store_panel(
                        chat_id=chat_id,
                        message_id=sent_audio.message_id,
                        owner_id=user_id,
                        owner_name=str(ctx.get("user_name", "کاربر")),
                        reply_to_message_id=reply_to_id,
                        kind=MediaKind.AUDIO.value,
                        file_id=sent_audio.audio.file_id,
                        file_size=sent_audio.audio.file_size or 0,
                    )
                if caption_overflow:
                    await _send_caption_overflow(
                        bot,
                        chat_id=chat_id,
                        text=caption_overflow,
                        reply_to_message_id=sent_audio.message_id if sent_audio else reply_to_id,
                    )

            elif action == "gallery":
                await _edit_status(status_msg, "<b>⏳ آماده‌سازی گالری</b>\nمنتظر شروع دانلود…")

                async def _do_gallery() -> list[Path]:
                    await _edit_status(status_msg, f"<b>⬇️ دانلود گالری</b>\n<code>{render_activity_bar()}</code>\nدر حال دریافت فایل‌ها از مبدأ…")

                    async def fetch() -> list[Path]:
                        return await download_gallery(
                            url, work_dir, cookie_file=cookie_file_str,
                            timeout=settings.media_download_timeout - 30, max_bytes=limit,
                        )

                    if status_msg is None:
                        return await fetch()
                    async with TransferProgress(
                        status_msg, f"🖼 دانلود گالری از {platform_name}{channel_suffix}",
                        sample=lambda: _gallery_downloaded_bytes(work_dir / "gallery"),
                    ):
                        return await fetch()

                gallery_files = await run_media_job(
                    settings, _do_gallery, stage="download_gallery", timeout=settings.media_download_timeout,
                )
                if not gallery_files:
                    raise ConversionError("عکسی پیدا نکردم که بتونم دانلود کنم.")

                gallery_sizes = {f: f.stat().st_size for f in gallery_files}
                if chat_id < 0 and any(size > limit for size in gallery_sizes.values()):
                    raise GroupFileSizeError()
                file_size = sum(gallery_sizes.values())
                valid_gallery = [f for f in gallery_files if gallery_sizes[f] <= limit]
                if not valid_gallery:
                    limit_str = human_bytes(limit)
                    raise ConversionError(f"فایل‌های گالری از سقف این چت ({limit_str}) بزرگ‌ترن.")
                gallery_files = valid_gallery
                upload_size = sum(gallery_sizes[f] for f in gallery_files)
                for path in gallery_files:
                    await admit_transfer(gallery_sizes[path])
                gallery_caption, gallery_overflow = _gallery_caption_plain(
                    description=description,
                    platform_icon=platform_icon,
                    uploader=uploader,
                    uploader_id=str(ctx.get("uploader_id") or ""),
                    uploader_url=str(ctx.get("uploader_url") or ""),
                    count=len(gallery_files),
                    size=upload_size,
                    bot_username=settings.bot_username,
                )
                gallery_source_name, gallery_source_url = _source_name_and_url(
                    uploader,
                    str(ctx.get("uploader_id") or ""),
                    str(ctx.get("uploader_url") or ""),
                )
                gallery_entities = _caption_link_entities(
                    gallery_caption,
                    gallery_source_name,
                    gallery_source_url,
                )
                log.info(
                    "gallery_caption_built",
                    files=len(gallery_files),
                    description_len=len(description),
                    caption_len=len(gallery_caption),
                    overflow_len=len(gallery_overflow),
                )
                total = len(gallery_files)

                async def show_gallery_upload(done: int) -> None:
                    sent_size = sum(gallery_sizes[f] for f in gallery_files[:done])
                    await _edit_status(status_msg, (
                        "<b>⬆️ ارسال گالری</b>\n"
                        f"<code>{render_progress_bar(done * 100 // total)}</code>\n"
                        f"{fa_digits(str(done))} از {fa_digits(str(total))} فایل تحویل تلگرام شد.\n"
                        f"حجم: <code>{human_bytes(sent_size)} / {human_bytes(upload_size)}</code>"
                    ))

                if len(gallery_files) == 1:
                    await show_gallery_upload(0)
                    single_file = gallery_files[0]
                    if _is_video_file(single_file):
                        v_w = None
                        v_h = None
                        v_dur = None
                        try:
                            v_info = await probe(single_file)
                            v_w = v_info.width if v_info.width > 0 else None
                            v_h = v_info.height if v_info.height > 0 else None
                            v_dur = int(v_info.duration) if v_info.duration > 0 else None
                        except Exception:
                            pass

                        video_kb = await music_keyboard(
                            chat_id, user_id, "video", preview=await prepare_preview(single_file, work_dir, settings),
                        )
                        sent_v = await bot.send_video(
                            chat_id=chat_id,
                            video=FSInputFile(single_file),
                            caption=gallery_caption[:1024],
                            caption_entities=gallery_entities,
                            parse_mode=None,
                            width=v_w,
                            height=v_h,
                            duration=v_dur,
                            supports_streaming=True,
                            reply_to_message_id=reply_to_id,
                            reply_markup=video_kb,
                        )
                        if sent_v and sent_v.video:
                            await store_panel(
                                chat_id=chat_id,
                                message_id=sent_v.message_id,
                                owner_id=user_id,
                                owner_name=str(ctx.get("user_name", "کاربر")),
                                reply_to_message_id=reply_to_id,
                                kind=MediaKind.VIDEO.value,
                                file_id=sent_v.video.file_id,
                                file_size=sent_v.video.file_size or 0,
                            )
                    else:
                        photo_kb = build_photo_actions_kb(registry, chat_id)
                        sent_p = await bot.send_photo(
                            chat_id=chat_id,
                            photo=FSInputFile(single_file),
                            caption=gallery_caption[:1024],
                            caption_entities=gallery_entities,
                            parse_mode=None,
                            reply_to_message_id=reply_to_id,
                            reply_markup=photo_kb.as_markup() if photo_kb else None,
                        )
                        if sent_p and sent_p.photo:
                            await store_panel(
                                chat_id=chat_id,
                                message_id=sent_p.message_id,
                                owner_id=user_id,
                                owner_name=str(ctx.get("user_name", "کاربر")),
                                reply_to_message_id=reply_to_id,
                                kind=MediaKind.PHOTO.value,
                                file_id=sent_p.photo[-1].file_id,
                                file_size=sent_p.photo[-1].file_size or 0,
                            )
                    if gallery_overflow:
                        await _send_caption_overflow(
                            bot,
                            chat_id=chat_id,
                            text=gallery_overflow,
                            reply_to_message_id=reply_to_id,
                        )
                else:
                    for chunk_idx in range(0, len(gallery_files), 10):
                        await show_gallery_upload(chunk_idx)
                        chunk = gallery_files[chunk_idx : chunk_idx + 10]
                        media_group: list[Any] = []
                        for i, p in enumerate(chunk):
                            cap: str | None = None
                            cap_entities: list[MessageEntity] | None = None
                            if chunk_idx == 0 and i == 0:
                                cap = gallery_caption[:1024]
                                cap_entities = gallery_entities
                            if _is_video_file(p):
                                v_w = None
                                v_h = None
                                v_dur = None
                                try:
                                    v_info = await probe(p)
                                    v_w = v_info.width if v_info.width > 0 else None
                                    v_h = v_info.height if v_info.height > 0 else None
                                    v_dur = int(v_info.duration) if v_info.duration > 0 else None
                                except Exception:
                                    pass
                                media_group.append(
                                    InputMediaVideo(
                                        media=FSInputFile(p),
                                        caption=cap,
                                        caption_entities=cap_entities,
                                        parse_mode=None,
                                        width=v_w,
                                        height=v_h,
                                        duration=v_dur,
                                        supports_streaming=True,
                                    )
                                )
                            else:
                                media_group.append(
                                    InputMediaPhoto(
                                        media=FSInputFile(p),
                                        caption=cap,
                                        caption_entities=cap_entities,
                                        parse_mode=None,
                                    )
                                )
                        if len(media_group) == 1:
                            single_item = chunk[0]
                            if _is_video_file(single_item):
                                v_w = None
                                v_h = None
                                v_dur = None
                                try:
                                    v_info = await probe(single_item)
                                    v_w = v_info.width if v_info.width > 0 else None
                                    v_h = v_info.height if v_info.height > 0 else None
                                    v_dur = int(v_info.duration) if v_info.duration > 0 else None
                                except Exception:
                                    pass
                                await bot.send_video(
                                    chat_id=chat_id,
                                    video=FSInputFile(single_item),
                                    caption=gallery_caption[:1024] if chunk_idx == 0 else None,
                                    caption_entities=gallery_entities if chunk_idx == 0 else None,
                                    parse_mode=None,
                                    width=v_w,
                                    height=v_h,
                                    duration=v_dur,
                                    supports_streaming=True,
                                    reply_to_message_id=reply_to_id,
                                    reply_markup=await music_keyboard(
                                        chat_id, user_id, "video",
                                        preview=await prepare_preview(single_item, work_dir, settings),
                                    ),
                                )
                            else:
                                await bot.send_photo(
                                    chat_id=chat_id,
                                    photo=FSInputFile(single_item),
                                    caption=gallery_caption[:1024] if chunk_idx == 0 else None,
                                    caption_entities=gallery_entities if chunk_idx == 0 else None,
                                    parse_mode=None,
                                    reply_to_message_id=reply_to_id,
                                )
                        else:
                            album = await bot.send_media_group(
                                chat_id=chat_id,
                                media=media_group,
                                reply_to_message_id=reply_to_id,
                            )
                            # sendMediaGroup does not accept inline keyboards.
                            # The companion message keeps the album intact and addresses each video.
                            if album:
                                rows = []
                                for index, (sent, path) in enumerate(zip(album, chunk), 1):
                                    if sent.video:
                                        keys = await music_keyboard(
                                            chat_id, user_id, "video", source_message=sent,
                                            preview=await prepare_preview(path, work_dir, settings),
                                            label=f" {fa_digits(str(index))}",
                                        )
                                        rows.extend(keys.inline_keyboard)
                                if rows:
                                    try:
                                        await album[-1].reply(
                                            "🎵 آهنگ و متن آهنگِ ویدیوهای آلبوم",
                                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                                        )
                                    except Exception as exc:
                                        log.warning("gallery_music_keyboard_failed", error_type=type(exc).__name__)
                        if chunk_idx == 0 and gallery_overflow:
                            await _send_caption_overflow(
                                bot,
                                chat_id=chat_id,
                                text=gallery_overflow,
                                reply_to_message_id=reply_to_id,
                            )
                        await asyncio.sleep(0.3)

            elif action == "spotify_track":
                uploader = ctx.get("uploader") or "Spotify"
                thumb_url = ctx.get("thumbnail_url")

                async def _do_spotify() -> Path:
                    return await download_spotify_track(
                        title=title,
                        artist=str(uploader),
                        thumbnail_url=thumb_url,
                        work_dir=work_dir,
                        max_bytes=limit,
                    )

                downloaded_file = await watch_download(status_msg, lambda: run_media_job(
                    settings, _do_spotify, stage="download_spotify", timeout=settings.media_download_timeout,
                ), f"🟢 دانلود آهنگ از {platform_name}{channel_suffix}"
                )
                file_size = downloaded_file.stat().st_size

                # Fetch and embed lyrics if available
                lyrics = await fetch_lyrics(title, str(uploader))
                if lyrics:
                    embed_lyrics_to_mp3(downloaded_file, lyrics)

                file_size = downloaded_file.stat().st_size
                await admit_transfer(file_size)
                if file_size > limit:
                    raise ConversionError("حجم فایل بیشتر از سقف ارسال است.")

                caption = (
                    f"{size_caption(file_size)}\n"
                    f"{registry.text('spotify')} <b>{html.quote(title)}</b>\n"
                    f"{registry.text('user')} <b>خواننده:</b> {html.quote(str(uploader))}\n\n"
                    f"دانلود شده با @{settings.bot_username} {registry.text('paw')}"
                )
                audio_kb = await music_keyboard(chat_id, user_id, "audio", title=title, artist=str(uploader), lyrics=lyrics or "")
                await _edit_status(status_msg, f"<b>⬆️ ارسال آهنگ</b>\n<code>{render_activity_bar()}</code>\nدر حال ارسال به تلگرام…")
                sent_audio = await bot.send_audio(
                    chat_id=chat_id,
                    audio=FSInputFile(downloaded_file),
                    title=title[:64],
                    performer=str(uploader)[:64],
                    caption=caption[:1024],
                    reply_to_message_id=reply_to_id,
                    reply_markup=audio_kb,
                )

                if sent_audio and sent_audio.audio:
                    await store_panel(
                        chat_id=chat_id,
                        message_id=sent_audio.message_id,
                        owner_id=user_id,
                        owner_name=str(ctx.get("user_name", "کاربر")),
                        reply_to_message_id=reply_to_id,
                        kind=MediaKind.AUDIO.value,
                        file_id=sent_audio.audio.file_id,
                        file_size=sent_audio.audio.file_size or 0,
                    )

            elif action in ("pl_zip", "pl_audio_all", "pl_audio_first5", "pl_video_all"):
                items = list(ctx.get("playlist_items") or [])
                if not items:
                    raise ConversionError("توی این پلی‌لیست ترکی برای دانلود پیدا نکردم.")

                is_zip = action == "pl_zip"
                items_to_download = items[:5] if action == "pl_audio_first5" else items[:100]
                total_items = len(items_to_download)
                sent_count = 0
                total_bytes = 0

                tracks_dir = work_dir / "tracks"
                tracks_dir.mkdir(parents=True, exist_ok=True)
                clean_title = re.sub(r'[\\/*?:"<>|]', "", title)[:30].strip() or "album"
                zip_path = work_dir / f"{clean_title}.zip"

                # Concurrent worker semaphore (6 parallel workers for blazing throughput)
                sem = asyncio.Semaphore(6)

                async def _worker(
                    idx: int, it: dict[str, Any]
                ) -> tuple[int, dict[str, Any], Path | None]:
                    it_title = str(it.get("title") or f"Track {idx}")
                    it_artist = str(it.get("artist") or it.get("uploader") or "")
                    it_url = str(it.get("url") or "")
                    track_dir = tracks_dir / f"t_{idx}"
                    track_dir.mkdir(parents=True, exist_ok=True)

                    async with sem:
                        try:
                            item_timeout = settings.media_download_timeout
                            if platform_key == "spotify":
                                p = await asyncio.wait_for(
                                    download_spotify_track(
                                        title=it_title,
                                        artist=it_artist,
                                        thumbnail_url=ctx.get("thumbnail_url"),
                                        work_dir=track_dir,
                                        max_bytes=limit,
                                    ),
                                    timeout=item_timeout,
                                )
                                return idx, it, p
                            elif action == "pl_video_all":
                                if it_url:
                                    p = await asyncio.wait_for(
                                        download_video(
                                            it_url,
                                            track_dir,
                                            max_bytes=limit,
                                        ),
                                        timeout=item_timeout,
                                    )
                                    return idx, it, p
                            else:
                                if it_url:
                                    try:
                                        p = await asyncio.wait_for(
                                            download_audio(
                                                it_url,
                                                track_dir,
                                                max_bytes=limit,
                                            ),
                                            timeout=item_timeout,
                                        )
                                    except GroupFileSizeError:
                                        raise
                                    except Exception:
                                        p = await asyncio.wait_for(
                                            download_video(
                                                it_url,
                                                track_dir,
                                                max_bytes=limit,
                                            ),
                                            timeout=item_timeout,
                                        )
                                    return idx, it, p
                        except GroupFileSizeError:
                            return idx, {**it, "group_size_blocked": True}, None
                        except Exception as exc:
                            log.warning(
                                "parallel_track_dl_failed", idx=idx, title=it_title, error=str(exc)
                            )
                            return idx, it, None
                    return idx, it, None

                tasks = [
                    asyncio.create_task(_worker(idx, it))
                    for idx, it in enumerate(items_to_download, 1)
                ]

                last_edit_time = 0.0
                group_size_blocked = False
                # Stream results as workers finish
                for fut in asyncio.as_completed(tasks):
                    idx, it, file_path = await fut
                    group_size_blocked |= bool(it.get("group_size_blocked"))
                    it_title = str(it.get("title") or f"Track {idx}")
                    it_artist = str(it.get("artist") or it.get("uploader") or "")

                    if file_path and file_path.is_file():
                        f_size = file_path.stat().st_size
                        if f_size > limit:
                            group_size_blocked |= chat_id < 0
                            continue
                        await admit_transfer(f_size)
                        total_bytes += f_size
                        sent_count += 1

                        if is_zip:
                            arcname = f"{idx:02d} - {it_artist} - {it_title}{file_path.suffix}"
                            await asyncio.to_thread(_add_to_zip, zip_path, file_path, arcname)
                        else:
                            try:
                                if action == "pl_video_all":
                                    caption_v = (
                                        f"{size_caption(f_size)}\n{registry.text('video')} <b>{html.quote(it_title)}</b>"
                                    )
                                    v_w = None
                                    v_h = None
                                    v_dur = None
                                    try:
                                        v_info = await probe(file_path)
                                        v_w = v_info.width if v_info.width > 0 else None
                                        v_h = v_info.height if v_info.height > 0 else None
                                        v_dur = (
                                            int(v_info.duration) if v_info.duration > 0 else None
                                        )
                                    except Exception:
                                        pass
                                    await bot.send_video(
                                        chat_id=chat_id,
                                        video=FSInputFile(file_path),
                                        caption=caption_v,
                                        width=v_w,
                                        height=v_h,
                                        duration=v_dur,
                                        supports_streaming=True,
                                        reply_to_message_id=reply_to_id,
                                        reply_markup=await music_keyboard(
                                            chat_id, user_id, "video",
                                            preview=await prepare_preview(file_path, work_dir, settings),
                                        ),
                                    )
                                else:
                                    await bot.send_audio(
                                        chat_id=chat_id,
                                        audio=FSInputFile(file_path),
                                        caption=size_caption(f_size),
                                        title=it_title[:64],
                                        performer=it_artist[:64],
                                        reply_to_message_id=reply_to_id,
                                        reply_markup=await music_keyboard(
                                            chat_id, user_id, "audio", title=it_title, artist=it_artist,
                                        ),
                                    )
                                await asyncio.sleep(0.4)
                            except Exception as send_exc:
                                log.warning(
                                    "track_send_failed", title=it_title, error=str(send_exc)
                                )

                    now = time.perf_counter()
                    if status_msg is not None and (
                        now - last_edit_time >= 1.5 or sent_count == total_items
                    ):
                        last_edit_time = now
                        cur_fa = fa_digits(str(sent_count))
                        tot_fa = fa_digits(str(total_items))
                        real_pct = int((sent_count / total_items) * 100)

                        header_text = (
                            f"📥 <b>در حال دانلود آلبوم از {platform_name}</b>"
                            f"{channel_suffix} • <code>{cur_fa}/{tot_fa}</code>"
                        )
                        track_text = f"🎵 <b>{html.quote(it_title)}</b>"
                        artist_text = f"👤 <i>{html.quote(it_artist)}</i>" if it_artist else None

                        try:
                            if isinstance(status_msg, ProgressController):
                                await status_msg.update_stage(
                                    stage_title=header_text,
                                    percent=real_pct,
                                    sub_title=track_text,
                                    extra_line=artist_text,
                                    detail="در حال آماده‌سازی و ارسال…",
                                    force=True,
                                )
                            else:
                                text_lines = [header_text, track_text]
                                if artist_text:
                                    text_lines.append(artist_text)
                                text_lines.append(f"\n<code>{render_progress_bar(real_pct)}</code>")
                                await status_msg.edit_text("\n".join(text_lines))
                        except Exception:
                            pass

                if sent_count == 0:
                    if group_size_blocked:
                        raise GroupFileSizeError()
                    if status_msg is not None:
                        err_pl_text = (
                            f"{registry.text('error')} "
                            "<b>امکان دریافت ترک‌های این پلی‌لیست وجود نداشت.</b>\n"
                            "ممکن است قطعات دارای محدودیت یا در این منطقه مسدود باشند."
                        )
                        await status_msg.edit_text(err_pl_text)
                        status_msg = None
                    return

                if is_zip and zip_path.is_file() and zip_path.stat().st_size > 0:
                    zip_size = zip_path.stat().st_size
                    total_bytes = zip_size
                    if zip_size > limit:
                        if chat_id < 0:
                            raise GroupFileSizeError()
                        limit_str = human_bytes(limit)
                        raise ConversionError(
                            "❌ حجم فایل ZIP آلبوم "
                            f"({human_bytes(zip_size)}) بیشتر از سقف مجاز ({limit_str}) است.\n"
                            "به‌جاش «ارسال دونه‌دونه ترک‌ها (MP3)» رو بزن."
                        )
                    await admit_transfer(zip_size)
                    caption = (
                        f"{registry.text('zip')} <b>آلبوم کامل: {html.quote(title)}</b>\n\n"
                        f"{registry.text('bullet')} تعداد: "
                        f"<code>{fa_digits(str(sent_count))}</code> ترک\n"
                        f"{registry.text('file')} حجم: <code>{human_bytes(zip_size)}</code>\n\n"
                        f"دانلود شده با @{settings.bot_username} {registry.text('paw')}"
                    )
                    await bot.send_document(
                        chat_id=chat_id,
                        document=FSInputFile(zip_path, filename=f"{clean_title}.zip"),
                        caption=caption[:1024],
                        reply_to_message_id=reply_to_id,
                    )

                file_size = total_bytes
                if group_size_blocked:
                    await _notify_error(status_msg, str(GroupFileSizeError()), bot=bot, chat_id=chat_id, fallback_msg=fallback_msg)
                    status_msg = None
                if status_msg is not None:
                    done_text = (
                        f"{registry.text('ok')} <b>دانلود آلبوم / پلی‌لیست به پایان رسید!</b>\n\n"
                        f"{registry.text('pack')} "
                        f"<code>{fa_digits(str(sent_count))}</code> ترک با موفقیت آماده شد."
                    )
                    await status_msg.edit_text(done_text)
                    status_msg = None

            else:
                return

            if cookie_record:
                await repo_cookie.record_usage(cookie_record.id, success=True)

            # Clean up status message
            try:
                if status_msg is not None:
                    await status_msg.delete()
            except Exception:
                pass

            elapsed_ms = int((time.perf_counter() - start_time) * 1000)
            await ConversionRepo(session).log_conversion(
                telegram_id=user_id,
                source_kind="url",
                target_id=f"dl_{platform_key}",
                in_bytes=file_size,
                out_bytes=file_size,
                duration_ms=elapsed_ms,
                status="success",
            )
            log.info("downloader_success", platform=platform_key, user_id=user_id, size=file_size)

        except asyncio.CancelledError:
            await _edit_status(status_msg, "⏹ دانلود متوقف شد.")
            raise
        except MewviaError as exc:
            if cookie_record:
                await repo_cookie.record_usage(cookie_record.id, success=False, error=str(exc))
                from app.admin.cookies_router import sync_active_cookie_to_disk

                await sync_active_cookie_to_disk(session)
            err = str(exc) if str(exc) and str(exc) != exc.code else error_text(exc.code)
            await _notify_error(
                status_msg,
                err,
                bot=bot,
                chat_id=chat_id,
                fallback_msg=fallback_msg,
            )
        except Exception as exc:
            if cookie_record:
                await repo_cookie.record_usage(cookie_record.id, success=False, error=str(exc))
                from app.admin.cookies_router import sync_active_cookie_to_disk

                await sync_active_cookie_to_disk(session)
            log.error("downloader_error", error_type=type(exc).__name__)
            if isinstance(exc, TelegramRetryAfter):
                err = "❌ ارسال انجام نشد؛ تلگرام موقتاً ارسال‌ها رو محدود کرده. کمی بعد امتحان کن."
            elif isinstance(exc, TelegramNetworkError):
                err = "❌ ارتباط ربات با سرویس تلگرام قطع شد یا برقرار نشد."
            elif isinstance(exc, TelegramAPIError):
                err = "❌ تلگرام درخواست ربات برای ارسال رسانه رو نپذیرفت."
            else:
                err = "❌ نتونستم فایل رو آماده کنم. یه بار دیگه امتحان کن."
            await _notify_error(
                status_msg,
                err,
                bot=bot,
                chat_id=chat_id,
                fallback_msg=fallback_msg,
            )


@transfer_scope
async def _handle_url_input(
    message: Message,
    url: str,
    bot: Bot,
    session: AsyncSession,
    settings: Settings,
) -> None:
    """Analyze the given URL and present options for YouTube/Playlists or auto-download directly."""
    registry = await ready_registry()
    text = f"⏳ <b>دارم لینک رو بررسی می‌کنم…</b>\n<code>{render_activity_bar()}</code>"
    status = await send_rich(message, text_blocks(text), text, reply=True)
    status_msg: Message | None = status if isinstance(status, Message) else None

    cookie_file_str: str | None = None
    platform_key, _, _ = detect_platform(url)
    if platform_key == "instagram":
        repo_cookie = InstagramCookieRepo(session)
        cookie_rec = await repo_cookie.get_next_cookie()
        if (
            cookie_rec
            and cookie_rec.cookie_text
            and cookie_rec.is_active
            and cookie_rec.status != "invalid"
        ):
            disk_cookie = find_cookie_file("instagram")
            if disk_cookie:
                cookie_file_str = str(disk_cookie)

    try:
        info = await probe_media_url(url, cookie_file=cookie_file_str)
    except MewviaError as exc:
        err = str(exc) if str(exc) and str(exc) != exc.code else error_text(exc.code)
        await _notify_error(status_msg, err, bot=bot, chat_id=message.chat.id, fallback_msg=message)
        return
    except Exception as exc:
        log.warning("downloader_probe_error", error_type=type(exc).__name__)
        err = ("❌ بررسی لینک زیادی طول کشید. دوباره امتحان کن." if isinstance(exc, TimeoutError)
               else "❌ نتونستم اطلاعات لینک رو بگیرم. یه بار دیگه امتحان کن.")
        await _notify_error(status_msg, err, bot=bot, chat_id=message.chat.id, fallback_msg=message)
        return

    user_id = message.from_user.id if message.from_user else 0

    # User preference: Only YouTube videos and all Playlists/Albums show selection cards.
    # All other single media (Instagram, TikTok, Twitter, Spotify, etc.) auto-download at once!
    is_interactive = info.is_playlist or (info.platform_key == "youtube")

    if is_interactive:
        token = create_token()
        await store_download_context(
            token,
            {
                "url": url,
                "platform_key": info.platform_key,
                "platform_name": info.platform_name,
                "platform_icon": info.platform_icon,
                "channel_suffix": _channel_suffix(info),
                "title": info.title,
                "uploader": info.uploader,
                "uploader_id": info.uploader_id,
                "uploader_url": info.uploader_url,
                "description": info.description,
                "thumbnail_url": info.thumbnail_url,
                "duration_str": info.duration_str,
                "reply_to_id": message.message_id,
                "user_id": user_id,
                "chat_id": message.chat.id,
                "user_name": message.from_user.first_name if message.from_user else "کاربر",
                "is_playlist": info.is_playlist,
                "playlist_count": info.playlist_count,
                "playlist_items": list(info.playlist_items),
            },
        )

        kb = KB(registry)

        if info.is_playlist:
            count_fa = fa_digits(str(info.playlist_count))
            kb.row(
                inline_button(
                    f"دانلود یکجا (فایل ZIP) [{count_fa} ترک]",
                    callback_data=DownloaderCB(action="pl_zip", token=token).pack(),
                    style=Style.CONFIRM,
                    emoji_slot="zip",
                    registry=registry,
                )
            )
            kb.row(
                inline_button(
                    "ارسال دونه‌دونه ترک‌ها (MP3)",
                    callback_data=DownloaderCB(action="pl_audio_all", token=token).pack(),
                    style=Style.PRIMARY,
                    emoji_slot="audio",
                    registry=registry,
                )
            )
            if info.platform_key != "spotify":
                kb.row(
                    inline_button(
                        f"دانلود تمام ویدیوها ({count_fa} عدد)",
                        callback_data=DownloaderCB(action="pl_video_all", token=token).pack(),
                        style=Style.NEUTRAL,
                        emoji_slot="video",
                        registry=registry,
                    )
                )
            if info.playlist_count > 5:
                kb.row(
                    inline_button(
                        "دانلود ۵ مورد اول (سریع)",
                        callback_data=DownloaderCB(action="pl_audio_first5", token=token).pack(),
                        style=Style.NEUTRAL,
                        emoji_slot="lightning",
                        registry=registry,
                    )
                )
        else:
            # YouTube single video
            kb.row(
                inline_button(
                    "متناسب با سقف حجم",
                    callback_data=DownloaderCB(action="video_fit", token=token).pack(),
                    style=Style.CONFIRM,
                    registry=registry,
                ),
                inline_button(
                    "کیفیت خودکار",
                    callback_data=DownloaderCB(action="video", token=token).pack(),
                    style=Style.PRIMARY,
                    emoji_slot="video",
                    registry=registry,
                ),
            )
            quality_buttons = [inline_button(
                f"{height}p" + (f" · ~{human_bytes(size)}" if size else ""),
                callback_data=DownloaderCB(action=f"video_{height}", token=token).pack(),
                style=Style.NEUTRAL, registry=registry,
            ) for height, size in info.video_qualities]
            for i in range(0, len(quality_buttons), 2):
                kb.row(*quality_buttons[i:i + 2])
            kb.row(
                inline_button(
                    "فقط صدا (MP3)",
                    callback_data=DownloaderCB(action="audio", token=token).pack(),
                    style=Style.CONFIRM,
                    emoji_slot="audio",
                    registry=registry,
                ),
            )

        kb.row(
            inline_button(
                t("common.cancel"),
                callback_data=DownloaderCB(action="cancel", token=token).pack(),
                style=Style.DESTRUCTIVE,
                emoji_slot="error",
                registry=registry,
            )
        )

        uploader_line = (
            f"{registry.text('user')} <b>سازنده:</b> {html.quote(info.uploader)}\n"
            if info.uploader
            else ""
        )
        duration_line = (
            f"{registry.text('clock')} <b>مدت زمان:</b> "
            f"<code>{fa_digits(info.duration_str)}</code>\n"
            if info.duration_seconds
            else ""
        )

        title_line = (
            f"{registry.text('text')} <b>عنوان:</b> {html.quote(info.title)}\n"
            if info.title
            else ""
        )

        if info.is_playlist:
            type_str = "پلی‌لیست / آلبوم"
            count_str = fa_digits(str(info.playlist_count))
            count_line = (
                f"{registry.text('bullet')} <b>تعداد ترک‌ها:</b> <code>{count_str}</code> عدد\n"
            )
            p_slot = (
                info.platform_key
                if info.platform_key in ("youtube", "spotify", "soundcloud", "instagram")
                else "download"
            )
            card_text = (
                f"{registry.text(p_slot)} <b>دانلود {type_str} از {info.platform_name}</b>"
                f"{_channel_suffix(info)}\n\n"
                f"{title_line}"
                f"{uploader_line}"
                f"{count_line}\n"
                "دوست داری چطوری دانلودش کنی؟"
            )
        else:
            card_text = (
                f"{registry.text('youtube')} <b>دانلود از یوتیوب</b>{_channel_suffix(info)}\n\n"
                f"{title_line}"
                f"{uploader_line}"
                f"{duration_line}\n"
                f"سقف ارسال توی این چت: <b>{human_bytes(upload_limit(settings, message.chat.id))}</b>\n"
                "کیفیت دلخواهت رو بزن. برای ویدیوهای حجیم، «متناسب با سقف حجم» رو امتحان کن."
            )

        sent_card: Message | None = None
        if status_msg:
            edited = await status_msg.edit_text(card_text, reply_markup=kb.as_markup())
            sent_card = edited if isinstance(edited, Message) else status_msg
        else:
            sent_card = await message.reply(card_text, reply_markup=kb.as_markup())

        # In groups, register ownership so only sender can tap quality / action buttons!
        if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and sent_card is not None:
            from app.middlewares.group_guard import store_panel

            user_name = message.from_user.first_name if message.from_user else "کاربر"
            await store_panel(
                message.chat.id,
                sent_card.message_id,
                owner_id=user_id,
                owner_name=user_name,
                reply_to_message_id=message.message_id,
            )
        return

    # Direct auto-download without questioning for all other platforms
    user_id = message.from_user.id if message.from_user else 0
    if not await check_daily_quota(session, user_id, message):
        return

    if info.platform_key == "spotify":
        action = "spotify_track"
    elif info.is_gallery:
        action = "gallery"
    elif info.is_audio_only:
        action = "audio"
    else:
        action = "video"

    progress: ProgressController | Message | None = None
    channel_suffix = _channel_suffix(info)
    try:
        progress = await ProgressController.start(
            bot=bot,
            chat_id=message.chat.id,
            reply_to_id=message.message_id,
            initial_stage=(
                f"{info.platform_icon} <b>در حال دانلود از {info.platform_name}</b>"
                f"{channel_suffix}"
            ),
            session=session,
            replace_msg=status_msg,
        )
    except Exception as p_exc:
        log.warning("progress_controller_start_failed", error=str(p_exc))
        progress = status_msg

    ctx: dict[str, Any] = {
        "url": url,
        "platform_key": info.platform_key,
        "platform_name": info.platform_name,
        "platform_icon": info.platform_icon,
        "channel_suffix": channel_suffix,
        "title": info.title,
        "uploader": info.uploader,
        "uploader_id": info.uploader_id,
        "uploader_url": info.uploader_url,
        "description": info.description,
        "thumbnail_url": info.thumbnail_url,
        "duration_str": info.duration_str,
        "reply_to_id": message.message_id,
        "is_playlist": False,
        "playlist_count": 0,
        "playlist_items": [],
        "user_name": message.from_user.first_name if message.from_user else "کاربر",
    }

    await _perform_download(
        chat_id=message.chat.id,
        user_id=user_id,
        reply_to_id=message.message_id,
        action=action,
        ctx=ctx,
        status_msg=progress,
        bot=bot,
        session=session,
        settings=settings,
        fallback_msg=message,
    )


@router.message(Command("dl"))
async def cmd_download_url(
    message: Message,
    command: CommandObject,
    bot: Bot,
    session: AsyncSession,
    settings: Settings,
) -> None:
    """Download media from command: `/dl <url>`."""
    arg_url = (command.args or "").strip()
    url = extract_first_url(arg_url)
    if not url:
        await message.reply(
            "لینک رو این‌طوری بفرست:\n"
            "<code>/dl https://instagram.com/reel/...</code>"
        )
        return
    if is_bare_file_url(url):
        await transfer_file(message, url, bot, settings)
        return
    await _handle_url_input(message, url, bot, session, settings)


@router.message(Command("cookie", "cookies"), IsAdmin(), F.chat.type == ChatType.PRIVATE)
async def cmd_cookie_info(message: Message, session: AsyncSession) -> None:
    """Show Instagram cookies management dashboard for admins."""
    from app.admin.cookies_router import ready_registry, render_cookies_dashboard

    registry = await ready_registry()
    text, kb = await render_cookies_dashboard(session, registry)
    await message.reply(text, reply_markup=kb.as_markup())


@router.message(Command("ytcookie"), IsAdmin(), F.chat.type == ChatType.PRIVATE)
async def cmd_youtube_cookie(message: Message) -> None:
    """Explain how to register YouTube cookies that bypass the bot check."""
    await message.reply(
        "🎬 <b>کوکی یوتیوب</b>\n\n"
        "یوتیوب گاهی دانلود از IP سرور را «نیازمند ورود» می‌کند. برای رفع یک‌باره:\n\n"
        "۱. در مرورگر دسکتاپ وارد <b>youtube.com</b> شو (بهتر است یک اکانت جدا بسازی).\n"
        "۲. افزونهٔ «Get cookies.txt LOCALLY» را نصب کن.\n"
        "۳. در youtube.com خروجی <b>Netscape</b> بگیر.\n"
        "۴. فایل را با نام <code>youtube.txt</code> همین‌جا بفرست.\n\n"
        "ربات آن را خصوصی ذخیره می‌کند و از همان لحظه برای جست‌وجو و دانلود یوتیوب استفاده می‌شود."
    )


def _is_cookie_file_upload(message: Message) -> bool:
    if (
        message.animation
        or message.video
        or message.photo
        or message.sticker
        or message.video_note
        or message.audio
        or message.voice
    ):
        return False
    doc = message.document
    if not doc or not doc.file_name:
        return False
    file_name = doc.file_name.lower()
    valid_keywords = ("cookie", "insta", "instagram", "youtube", "yt")
    return file_name.endswith((".txt", ".json")) and any(k in file_name for k in valid_keywords)


@router.message(
    F.chat.type == "private",
    IsAdmin(),
    _is_cookie_file_upload,
)
async def upload_cookie_file(message: Message, bot: Bot, session: AsyncSession, settings: Settings) -> None:
    """Allow admins to upload cookies.txt directly to add to the account pool."""
    doc = message.document
    if not doc or not doc.file_name:
        return
    file_name = doc.file_name.lower()
    valid_keywords = ("cookie", "insta", "instagram", "youtube", "yt")
    if not (file_name.endswith(".txt") and any(k in file_name for k in valid_keywords)):
        return

    file_info = await bot.get_file(doc.file_id)
    if not file_info.file_path:
        await message.reply("❌ خطا در دریافت فایل از تلگرام.")
        return

    buf = io.BytesIO()
    await bot.download_file(file_info.file_path, destination=buf)
    raw_text = buf.getvalue().decode("utf-8", errors="ignore")

    if "youtube" in file_name or file_name.startswith("yt"):
        text = raw_text.lstrip("\ufeff")
        if "# Netscape HTTP Cookie File" not in text and "\t" not in text:
            await message.reply(
                "⚠️ <b>فایل کوکی معتبر نیست</b>\n"
                "خروجی باید از نوع <b>Netscape</b> باشد (فایل <code>.txt</code> با خطوط تب‌دار)."
            )
            return
        target = settings.cookie_dir / "youtube.txt"
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        os.chmod(target, 0o600)
        await message.reply(
            "✅ <b>کوکی یوتیوب ذخیره شد</b>\n"
            "از این به بعد جست‌وجو و دانلود یوتیوب با این کوکی انجام می‌شود.\n"
            "اگر کوکی منقضی شد، فایل تازه را دوباره بفرست."
        )
        return

    from app.admin.cookies_router import (
        ready_registry,
        render_cookies_dashboard,
        sync_active_cookie_to_disk,
    )
    from app.media.cookie_checker import (
        check_instagram_cookie_health_sync,
        parse_and_normalize_cookies,
    )

    netscape_text, cookie_dict = parse_and_normalize_cookies(raw_text)
    account_id = cookie_dict.get("ds_user_id")
    repo = InstagramCookieRepo(session)
    count = await repo.count()
    label = f"اکانت {count + 1}" if not account_id else f"اکانت {account_id[:8]}"

    is_valid, _, err = await asyncio.to_thread(check_instagram_cookie_health_sync, cookie_dict)
    status_str = "valid" if is_valid else "invalid"

    cookie = await repo.add(
        label=label,
        cookie_text=netscape_text,
        account_id=account_id,
        status=status_str,
    )
    if not is_valid:
        cookie.error_message = err

    await sync_active_cookie_to_disk(session)
    await session.flush()

    registry = await ready_registry()
    _, kb = await render_cookies_dashboard(session, registry)
    status_badge = "🟢 سالم و فعال در چرخه" if is_valid else f"⚠️ نیاز به بررسی ({err})"
    await message.reply(
        f"🍪 <b>اکانت «{html.quote(label)}» با موفقیت اضافه شد!</b>\n\n"
        f"وضعیت اولیه: {status_badge}\n"
        "این کوکی در دیتابیس ثبت شد و به صورت خودکار برای دانلودهای اینستاگرام استفاده می‌شود.",
        reply_markup=kb.as_markup(),
    )


class ContainsMediaUrlFilter(BaseFilter):
    """Match supported media sites and direct file links in groups."""

    async def __call__(self, message: Message) -> bool | dict[str, Any]:
        text = (message.text or "").strip()
        if not text or text.startswith("/"):
            return False
        url = extract_first_url(text)
        if not url:
            return False

        if not is_safe_remote_url(url):
            return False

        is_group = message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
        # Ignore unrelated web pages in groups, but allow recognizable file URLs.
        if is_group and not (is_bare_file_url(url) or is_supported_media_url(url)):
            return False

        return {"extracted_url": url}


@router.message(
    StateFilter(None),
    ContainsMediaUrlFilter(),
)
async def auto_detect_url_message(
    message: Message,
    extracted_url: str,
    bot: Bot,
    session: AsyncSession,
    settings: Settings,
) -> None:
    """Automatically handle eligible URLs in private chats and groups."""
    if (message.chat.type == ChatType.PRIVATE and settings is not None
            and settings.file_link_base_url
            and detect_platform(extracted_url)[0] not in SUPPORTED_PLATFORMS):
        await offer_link_choice(message, extracted_url)
        return
    if is_bare_file_url(extracted_url):
        await transfer_file(message, extracted_url, bot, settings)
        return
    await _handle_url_input(message, extracted_url, bot, session, settings)


@router.callback_query(DownloaderCB.filter(F.action == "cancel"))
async def cancel_download(query: CallbackQuery, callback_data: DownloaderCB) -> None:
    if not isinstance(query.message, Message):
        await query.answer(t("common.stale_button"), show_alert=True)
        return

    ctx = await get_download_context(callback_data.token)
    user_id = query.from_user.id if query.from_user else 0
    if ctx and _context_owner_mismatch(ctx, user_id, query.message.chat.id):
        await query.answer(
            "این دکمه فقط برای کسیه که لینک رو فرستاده.", show_alert=True
        )
        return

    if not await _edit_status(query.message, "دانلود لغو شد."):
        try:
            await query.message.answer("دانلود لغو شد.")
        except Exception as exc:
            log.debug("cancel_reply_failed", error=str(exc))
    await query.answer()


@router.callback_query(DownloaderCB.filter())
@transfer_scope
async def execute_download(
    query: CallbackQuery,
    callback_data: DownloaderCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings,
) -> None:
    action = callback_data.action
    token = callback_data.token

    if not isinstance(query.message, Message):
        await query.answer(t("common.stale_button"), show_alert=True)
        return

    msg = query.message
    ctx = await get_download_context(token)
    if not ctx:
        await query.answer(
            "وقت این درخواست تموم شده. لینک رو دوباره بفرست.", show_alert=True
        )
        return

    user_id = query.from_user.id if query.from_user else 0
    if _context_owner_mismatch(ctx, user_id, msg.chat.id):
        # A forwarded / shared selection card must not let another account
        # spend the original requester's download (or trigger it at all).
        await query.answer("این دکمه فقط برای کسیه که لینک رو فرستاده.", show_alert=True)
        return

    if not await check_daily_quota(session, user_id, query):
        return

    await query.answer()
    is_pl = action.startswith("pl_")
    platform_name = str(ctx.get("platform_name") or "رسانه")
    channel_suffix = str(ctx.get("channel_suffix") or "")
    icon = str(ctx.get("platform_icon") or "📥")
    stage_text = (
        f"{icon} <b>در حال دانلود {'آلبوم' if is_pl else 'فایل'} از {platform_name}</b>"
        f"{channel_suffix}"
    )
    progress: ProgressController | Message | None = None
    try:
        progress = await ProgressController.start(
            bot=bot,
            chat_id=msg.chat.id,
            reply_to_id=ctx.get("reply_to_id"),
            initial_stage=stage_text,
            session=session,
            replace_msg=msg,
        )
    except Exception as p_exc:
        log.warning("progress_controller_start_failed", error=str(p_exc))
        progress = (
            msg
            if await _edit_status(msg, stage_text)
            else None
        )

    await _perform_download(
        chat_id=msg.chat.id,
        user_id=user_id,
        reply_to_id=ctx.get("reply_to_id"),
        action=action,
        ctx=ctx,
        status_msg=progress,
        bot=bot,
        session=session,
        settings=settings,
        fallback_msg=msg,
    )


feature = register(
    Feature(
        name="downloader",
        router=router,
        order=90,
    )
)
