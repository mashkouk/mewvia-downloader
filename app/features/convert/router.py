"""Media conversion (GIF / stickers), ported from upstream mewvia-downloader.

Send a photo, sticker, animation or video note in private chat (or reply to
media with ``/convert``) and pick a target format. Videos and documents keep
their existing mirror-link flow, so they are only converted via ``/convert``.
"""

from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import BaseFilter, Command, StateFilter
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputSticker, Message, User
from sqlalchemy.ext.asyncio import AsyncSession

from app.callbacks.convert import ConvertCB
from app.config import Settings
from app.core.logging import get_logger
from app.core.quota import check_daily_quota
from app.core.units import human_bytes
from app.db.repo import ConversionRepo
from app.media.kinds import MediaKind, detect_media_kind, resolve_media_message, resolve_panel_media
from app.media.pipeline import convert
from app.media.specs import TARGET_GIF, TARGET_WEBM_STICKER, TARGET_WEBP, allowed_targets_for, get_target
from app.middlewares.group_guard import store_panel
from app.ui.progress import ProgressController
from app.ui.texts import t

log = get_logger(__name__)

router = Router(name="convert")


def _convert_keyboard(kind: MediaKind) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"{spec.icon} {t(spec.label_key)}",
                callback_data=ConvertCB(kind=kind.value, target=spec.id).pack(),
            )
        ]
        for spec in allowed_targets_for(kind)
    ]
    rows.append([InlineKeyboardButton(text="✖️ لغو", callback_data="menu:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _prompt(
    message: Message, kind: MediaKind, file_id: str, file_size: int, owner: User | None = None
) -> None:
    sent_msg = await message.reply(t("convert.choose_target"), reply_markup=_convert_keyboard(kind))
    owner_user = owner or message.from_user
    if sent_msg is None:
        log.warning("convert_prompt_send_failed", user=owner_user.id if owner_user else 0)
        return
    await store_panel(
        chat_id=message.chat.id,
        message_id=sent_msg.message_id,
        owner_id=owner_user.id if owner_user else 0,
        owner_name=owner_user.first_name if owner_user else "کاربر",
        reply_to_message_id=message.message_id,
        kind=kind.value,
        file_id=file_id,
        file_size=file_size,
    )


@router.message(
    F.chat.type == ChatType.PRIVATE,
    StateFilter(None),
    F.sticker | F.animation | F.video_note | F.photo,
)
async def handle_incoming_media(message: Message, settings: Settings) -> None:
    detected = detect_media_kind(message)
    if not detected:
        return
    kind, _media_obj, file_id, file_size = detected
    if kind in (MediaKind.AUDIO, MediaKind.VOICE, MediaKind.STICKER_ANIMATED):
        return
    if file_size > settings.download_limit:
        await message.reply(f"⚠️ حجم فایل از سقف مجاز ({human_bytes(settings.download_limit)}) بیشتر است.")
        return
    if not allowed_targets_for(kind):
        await message.reply("⚠️ این نوع مدیا قابل تبدیل نیست.")
        return
    await _prompt(message, kind, file_id, file_size)


@router.message(Command("convert"))
async def convert_command(message: Message) -> None:
    resolved = resolve_media_message(message)
    if not resolved:
        await message.reply("🎞️ یه مدیا رو ریپلای کن و «تبدیل» یا دستور /convert رو بفرست تا به گیف یا استیکر تبدیلش کنم.")
        return
    (_kind, _obj, file_id, file_size), target_msg = resolved
    kind = _kind
    if kind in (MediaKind.AUDIO, MediaKind.VOICE, MediaKind.STICKER_ANIMATED):
        await message.reply("⚠️ این نوع مدیا قابل تبدیل نیست.")
        return
    # The panel belongs to whoever issued /convert, not to the media sender:
    # in groups the replied-to message is usually someone else's media.
    await _prompt(target_msg, kind, file_id, file_size, owner=message.from_user)


async def _send_pack_sticker(
    bot: Bot, chat_id: int, reply_to_id: int | None, user_id: int, file_path: Path, target_id: str
) -> bool:
    """Put the converted sticker into the user's own bot sticker set and send it from there.

    A sticker sent standalone belongs to no set, so Telegram clients offer no
    way to save it; the same sticker inside a set can be added to the user's
    own packs. Returns False (caller falls back to a plain send) on any error.
    """
    try:
        me = await bot.me()
        bot_name = ((me.username or "leechermashkoukbot") if me else "leechermashkoukbot").lower()
    except Exception:  # noqa: BLE001
        bot_name = "leechermashkoukbot"
    set_name = f"mewvia_{user_id}_by_{bot_name}"
    input_sticker = InputSticker(
        sticker=FSInputFile(file_path),
        emoji_list=["🎞️"],
        format="video" if target_id == TARGET_WEBM_STICKER.id else "static",
    )
    try:
        existing = None
        try:
            existing = await bot.get_sticker_set(set_name)
        except Exception:  # noqa: BLE001
            existing = None
        if existing:
            await bot.add_sticker_to_set(user_id=user_id, name=set_name, sticker=input_sticker)
        else:
            await bot.create_new_sticker_set(
                user_id=user_id,
                name=set_name,
                title="Mewvia Stickers",
                stickers=[input_sticker],
            )
        sticker_set = await bot.get_sticker_set(set_name)
        file_id = sticker_set.stickers[-1].file_id
        await bot.send_sticker(
            chat_id=chat_id, sticker=file_id, reply_to_message_id=reply_to_id
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("pack_sticker_failed", user=user_id, error=str(exc)[:300])
        return False


class _BareConvertWordFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        if not message.text:
            return False
        core = message.text.strip().lower().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
        core = re.sub(r"[؟?!.,;:«»\"'`~|/\\\-_()\[\]{}<>*+#@%]", " ", core)
        core = re.sub(r"\s+", " ", core).strip()
        return core in ("تبدیل", "تبدیل کن", "تبدیل کنید", "تبدیلش کن")


@router.message(_BareConvertWordFilter())
async def convert_word(message: Message) -> None:
    await convert_command(message)


@router.callback_query(ConvertCB.filter())
async def process_conversion(
    query: CallbackQuery,
    callback_data: ConvertCB,
    bot: Bot,
    session: AsyncSession,
    settings: Settings,
) -> None:
    target_spec = get_target(callback_data.target)
    if not target_spec:
        await query.answer(t("common.stale_button"), show_alert=True)
        return
    try:
        MediaKind(callback_data.kind)
    except ValueError:
        await query.answer(t("common.stale_button"), show_alert=True)
        return
    if not isinstance(query.message, Message):
        await query.answer(t("common.stale_button"), show_alert=True)
        return

    msg = query.message
    resolved = await resolve_panel_media(query)
    if not resolved:
        await query.answer(t("common.stale_button"), show_alert=True)
        return
    kind, file_id, file_size, reply_to_id = resolved
    user_id = query.from_user.id

    if not await check_daily_quota(session, user_id, msg):
        return
    await query.answer()

    progress: ProgressController | Message | None = None
    try:
        progress = await ProgressController.start(
            bot=bot,
            chat_id=msg.chat.id,
            reply_to_id=reply_to_id or msg.message_id,
            initial_stage="در حال تبدیل فرمت مدیا…",
            session=session,
            replace_msg=msg if msg.text is not None else None,
        )
    except Exception as p_exc:  # noqa: BLE001
        log.warning("progress_controller_convert_start_failed", error=str(p_exc))
        try:
            edited = await msg.edit_text(t("common.processing"), reply_markup=None)
            progress = edited if isinstance(edited, Message) else None
        except Exception:  # noqa: BLE001
            progress = None
    status_msg = progress

    start_time = time.perf_counter()
    conv_repo = ConversionRepo(session)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=settings.tmp_dir) as tmp_dir_str:
        work_dir = Path(tmp_dir_str)
        ext = ".bin"
        if kind in (MediaKind.PHOTO, MediaKind.DOCUMENT_IMAGE):
            ext = ".png"
        elif kind in (MediaKind.VIDEO, MediaKind.ANIMATION, MediaKind.VIDEO_NOTE, MediaKind.DOCUMENT_VIDEO):
            ext = ".mp4"
        elif kind == MediaKind.STICKER_VIDEO:
            ext = ".webm"
        elif kind == MediaKind.STICKER_STATIC:
            ext = ".webp"
        src_file = work_dir / f"input_media{ext}"

        try:
            await bot.download(file_id, destination=src_file)
            output = await convert(src_file, kind, target_spec, work_dir)
            elapsed_ms = int((time.perf_counter() - start_time) * 1000)
            input_file_obj = FSInputFile(output.path)
            if target_spec.id in (TARGET_WEBP.id, TARGET_WEBM_STICKER.id):
                packed = await _send_pack_sticker(
                    bot, msg.chat.id, reply_to_id, user_id, output.path, target_spec.id
                )
                if not packed:
                    await bot.send_sticker(
                        chat_id=msg.chat.id, sticker=input_file_obj, reply_to_message_id=reply_to_id
                    )
            elif target_spec.id == TARGET_GIF.id:
                await bot.send_animation(
                    chat_id=msg.chat.id, animation=input_file_obj, reply_to_message_id=reply_to_id
                )
            else:
                await bot.send_document(
                    chat_id=msg.chat.id, document=input_file_obj, reply_to_message_id=reply_to_id
                )
            if status_msg is not None:
                try:
                    await status_msg.delete()
                except Exception:  # noqa: BLE001
                    pass
            await conv_repo.log_conversion(
                telegram_id=user_id,
                source_kind=kind.value,
                target_id=target_spec.id,
                in_bytes=file_size,
                out_bytes=output.info.file_size,
                duration_ms=elapsed_ms,
                status="success",
            )
            log.info("conversion_success", user=user_id, kind=kind.value, target=target_spec.id, duration_ms=elapsed_ms)
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.perf_counter() - start_time) * 1000)
            reason = str(exc)[:300] or "خطای نامشخص"
            if status_msg is not None:
                try:
                    await status_msg.edit_text(f"❌ تبدیل ناموفق بود:\n{reason}")
                except Exception as edit_exc:  # noqa: BLE001
                    log.debug("convert_error_edit_failed", error=str(edit_exc))
            await conv_repo.log_conversion(
                telegram_id=user_id,
                source_kind=kind.value,
                target_id=target_spec.id,
                in_bytes=file_size,
                duration_ms=elapsed_ms,
                status="error",
                error_code=type(exc).__name__,
            )
            log.warning("conversion_failed", user=user_id, kind=kind.value, target=target_spec.id, error=str(exc)[:300])
