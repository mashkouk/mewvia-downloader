"""Owner-only private controls for bot access and usage statistics."""

from contextlib import suppress
import re
from time import monotonic

from aiogram import F, Router, html
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.config import Settings
from app.core.units import fa_digits, fa_to_en_digits, human_bytes
from app.db import access
from app.features.bot_api_settings import BotAPIOwner
from app.media.user_transfer import ACTIVE_LIMIT, QUEUE_LIMIT, queue_counts, upload_limit
from app.runtime_settings import LIMITS, save_runtime_settings
from app.ui.rich import edit_rich, send_rich, text_blocks

router = Router(name="owner_access")
router.message.filter(BotAPIOwner())
router.callback_query.filter(BotAPIOwner())
PAGE = 8
_CAP_LABELS = {"private": "پی‌وی", "group": "گروه", "mirror": "میرور"}
_PROMPT_PREFIX = "✏️ تنظیمات مالک · "


def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def settings_panel(settings: Settings):
    mirror = html.quote(settings.file_link_base_url) if settings.file_link_base_url else "غیرفعال"
    mirror_cap = "نامحدود (فقط فضای دیسک)" if not settings.max_mirror_mb else human_bytes(settings.mirror_limit)
    return (
        "<b>⚙️ تنظیمات مالک</b>\n\n"
        f"سقف ارسال پی‌وی: <b>{human_bytes(upload_limit(settings, 1))}</b>\n"
        f"سقف ارسال گروه: <b>{human_bytes(upload_limit(settings, -1))}</b>\n"
        f"سقف میرور لینک: <b>{mirror_cap}</b>\n"
        f"سقف میرور فایل تلگرام: <b>{mirror_cap}</b>\n"
        f"نشانی میرور: {mirror}\n\n"
        "برای عوض کردن هر تنظیم، دکمه‌ش رو بزن.",
        InlineKeyboardMarkup(inline_keyboard=[
            [button(f"سقف {label}", f"access:cap:{key}") for key, label in _CAP_LABELS.items()],
            *([[button("🔗 آدرس میرور", "access:input:url")]] if settings.file_link_base_url else []),
            [button("📊 آمار و دسترسی", "access:home"), button("⚙️ تنظیم Bot API", "bot_api:open")],
            [button("📥 وضعیت صف", "access:queue")],
            [button("‹ منو", "menu:home")],
        ]),
    )


@router.callback_query(F.data == "access:queue")
async def show_queue(query: CallbackQuery) -> None:
    await query.answer()
    if not isinstance(query.message, Message):
        return
    active, waiting = queue_counts()
    text = (f"<b>📥 صف فایل‌های بالای ۵۰ مگ</b>\n\n"
            f"در حال انتقال: {active} از {ACTIVE_LIMIT}\nمنتظر: {waiting} از {QUEUE_LIMIT}\n\n"
            "فایل‌های سبک توی این صف نمی‌مونن.")
    await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [button("🔄 تازه‌سازی", "access:queue"), button("‹ تنظیمات مالک", "access:settings")],
    ]))


@router.callback_query(F.data == "access:settings")
async def show_settings(query: CallbackQuery, settings: Settings, state: FSMContext) -> None:
    await query.answer()
    await state.clear()
    if isinstance(query.message, Message):
        text, kb = settings_panel(settings)
        await edit_rich(query.message, text_blocks(text), text, markup=kb)


def _preset_caps(key: str, settings: Settings) -> tuple[int, ...]:
    if key != "mirror" and not settings.uses_local_api:
        return (10, 20, 30, 40, 50)
    return (50, 100, 250, 500, 1000, 2000)


@router.callback_query(F.data.regexp(r"^access:cap:(private|group|mirror)$"))
async def show_cap(query: CallbackQuery, settings: Settings, state: FSMContext) -> None:
    await query.answer()
    await state.clear()
    if not isinstance(query.message, Message):
        return
    key = query.data.rsplit(":", 1)[-1]
    picks = [button(f"{fa_digits(str(n))} MB", f"access:pick:{key}:{n}") for n in _preset_caps(key, settings)]
    rows = [picks[i:i + 3] for i in range(0, len(picks), 3)]
    rows += [[button("پیش‌فرض", f"access:pick:{key}:0"), button("مقدار دلخواه", f"access:input:{key}")],
             [button("‹ تنظیمات مالک", "access:settings")]]
    note = ("میرور مستقیم روی سرور ذخیره می‌شه؛ محدودیت ۲ گیگ تلگرام اینجا اعمال نمی‌شه و فقط فضای آزاد دیسک مهمه."
            if key == "mirror" else "سقف واقعی تلگرام همچنان اعمال می‌شه.")
    text = f"<b>سقف {_CAP_LABELS[key]}</b>\nیه مقدار انتخاب کن. {note}"
    await edit_rich(query.message, text_blocks(text), text, markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.regexp(r"^access:pick:(private|group|mirror):[0-9]{1,4}$"))
async def pick_cap(query: CallbackQuery, settings: Settings, state: FSMContext) -> None:
    _, _, key, raw = query.data.split(":")
    value = int(raw)
    if value not in (0, *_preset_caps(key, settings)):
        await query.answer("این مقدار توی گزینه‌ها نیست.", show_alert=True)
        return
    try:
        save_runtime_settings(settings, **{LIMITS[key][0]: value})
    except (OSError, ValueError):
        await query.answer("نتونستم تنظیم رو ذخیره کنم.", show_alert=True)
        return
    await show_settings(query, settings, state)


@router.callback_query(F.data.regexp(r"^access:input:(private|group|mirror|url)$"))
async def ask_setting(query: CallbackQuery, settings: Settings, state: FSMContext) -> None:
    key = query.data.rsplit(":", 1)[-1]
    if key == "url" and not settings.file_link_base_url:
        await query.answer("میرور هنوز روی سرور فعال نشده.", show_alert=True)
        return
    await query.answer()
    if not isinstance(query.message, Message):
        return
    await state.clear()
    if key == "url":
        prompt = "آدرس میرور\nروی همین پیام ریپلای کن و فقط آدرس رو بفرست؛ مثل https://files.example.com"
    elif key == "mirror":
        prompt = ("سقف میرور\nروی همین پیام ریپلای کن و فقط یه عدد بفرست (MB؛ صفر یعنی نامحدود، "
                  "فقط محدود به فضای دیسک سرور).")
    else:
        ceiling = fa_digits(str(LIMITS[key][1]))
        prompt = f"سقف {_CAP_LABELS[key]}\nروی همین پیام ریپلای کن و فقط یه عدد از ۰ تا {ceiling} بفرست (MB؛ صفر یعنی پیش‌فرض)."
    sent = await query.message.answer(_PROMPT_PREFIX + prompt, reply_markup=ForceReply(input_field_placeholder="مقدار جدید"))
    await state.set_data({"owner_input": key, "prompt_id": sent.message_id, "expires": monotonic() + 300})


@router.message(F.text, F.reply_to_message.text.startswith(_PROMPT_PREFIX),
                F.reply_to_message.from_user.id == F.bot.id)
async def receive_setting(message: Message, settings: Settings, state: FSMContext) -> None:
    nav = InlineKeyboardMarkup(inline_keyboard=[[button("‹ تنظیمات مالک", "access:settings")]])
    data = await state.get_data()
    key = data.get("owner_input")
    if not key or data.get("prompt_id") != message.reply_to_message.message_id or monotonic() >= data["expires"]:
        await message.answer("وقت این پیام تموم شده. دوباره از تنظیمات مالک شروع کن.", reply_markup=nav)
        return
    value = message.text.strip()
    try:
        if key == "url":
            save_runtime_settings(settings, file_link_base_url=value)
        else:
            digits = fa_to_en_digits(value)
            max_digits = 10 if key == "mirror" else 4
            if not re.fullmatch(rf"[0-9]{{1,{max_digits}}}", digits):
                raise ValueError
            save_runtime_settings(settings, **{LIMITS[key][0]: int(digits)})
    except ValueError:
        await message.answer("این مقدار درست نیست. روی پیام درخواست دوباره ریپلای کن یا برگرد به تنظیمات.", reply_markup=nav)
        return
    except OSError:
        await message.answer("نتونستم تنظیم رو ذخیره کنم.", reply_markup=nav)
        return
    await state.clear()
    text, kb = settings_panel(settings)
    text = "✅ ذخیره شد.\n\n" + text
    await send_rich(message, text_blocks(text), text, markup=kb)


@router.message(Command("limits", "mirrorurl"))
async def change_settings(message: Message, command: CommandObject, settings: Settings) -> None:
    args = (command.args or "").strip()
    if not args:
        text, kb = settings_panel(settings)
        await message.answer(text, reply_markup=kb)
        return
    try:
        if command.command == "limits":
            fields = fa_to_en_digits(args).split()
            if (len(fields) != 3
                    or any(not re.fullmatch(r"[0-9]{1,4}", n) for n in fields[:2])
                    or not re.fullmatch(r"[0-9]{1,10}", fields[2])):
                raise ValueError
            save_runtime_settings(settings, **{key: int(n) for (key, _), n in zip(LIMITS.values(), fields, strict=True)})
        else:
            save_runtime_settings(settings, file_link_base_url=args)
    except ValueError:
        error = ("سقف‌ها باید به‌ترتیب پی‌وی ۰ تا ۲۰۰۰، گروه ۰ تا ۲۰۰۰ و میرور ۰ تا ۱۰۰۰۰۰۰۰۰۰ MB "
                 "(۰ = نامحدود) باشن."
                 if command.command == "limits" else "میرور باید فعال باشه و نشانی HTTP(S) بدون مسیر یا اطلاعات ورود باشه.")
        await message.answer(error)
        return
    except OSError:
        await message.answer("تنظیمات ذخیره نشد. دسترسی پوشهٔ داده روی سرور رو بررسی کن.")
        return
    text, kb = settings_panel(settings)
    await message.answer(f"✅ ذخیره شد.\n\n{text}", reply_markup=kb)


def rich_table(headers, entries):
    return {"type": "table", "is_bordered": True, "is_striped": True, "is_compact": True,
            "cells": [[{"text": cell, "is_header": index == 0, "align": "right" if col == 0 else "center"}
                       for col, cell in enumerate(row)] for index, row in enumerate([headers, *entries])]}


async def screen(session, settings: Settings, kind: str = "home", page: int = 0, *, rich: bool = False):
    blocked = set((await session.execute(select(access.blocks.c.kind, access.blocks.c.id))).tuples())
    rows = []
    if kind == "home":
        metrics = list(zip(("گروه‌های عضو", "کاربران یکتای /start", "کاربران یکتای پی‌وی", "کاربران یکتای گروه",
                            "تعامل‌ها در پی‌وی", "تعامل‌ها در گروه‌ها"),
                           [fa_digits(str(n)) for n in (*await access.overview(session), *await access.usage_totals(session))]))
        title = "📊 آمار و دسترسی"
        note = "تعامل یعنی دستور، لینک یا دکمه‌ای که ربات پردازش کرده؛ نه تعداد دانلود موفق. شمارش تعامل‌ها از این آپدیت شروع شده."
        text = f"<b>{title}</b>\n\n" + "\n".join(f"{key}: <b>{value}</b>" for key, value in metrics) + f"\n\n{note}"
        blocks = [*text_blocks(title), rich_table(["شاخص", "تعداد"], metrics), {"type": "footer", "text": note}]
        for key, label in (("group", "گروه‌ها"), ("user", "کاربران")):
            off = (key, 0) in blocked
            if key == "group" and not settings.allow_groups:
                rows.append([button("گروه‌ها در تنظیمات سرور غیرفعال‌اند", "access:home")])
            else:
                rows.append([button(f"{'🟢 فعال‌کردن' if off else '🔴 غیرفعال‌کردن'} همهٔ {label}",
                                    f"access:set:{key}:0:{int(not off)}:0")])
        rows.extend([[button("👥 گروه‌ها", "access:list:group:0"), button("👤 کاربران", "access:list:user:0")],
                     [button("⚙️ تنظیمات مالک", "access:settings")],
                     [button("تازه‌سازی", "access:home"), button("‹ منو", "menu:home")]])
    else:
        table = access.groups if kind == "group" else access.users
        stmt = select(table.c.id, table.c.name).order_by(table.c.id).limit(PAGE + 1).offset(page * PAGE)
        if kind == "user":
            stmt = stmt.add_columns(table.c.username).where(table.c.id != settings.bot_api_owner_id)
        else:
            stmt = stmt.add_columns(table.c.active).order_by(None).order_by(table.c.active.desc(), table.c.id)
        entries = (await session.execute(stmt)).all()
        if not entries and page:
            return await screen(session, settings, kind, 0, rich=rich)
        text = "<b>👥 گروه‌های ثبت‌شده</b>" if kind == "group" else "<b>👤 کاربران ثبت‌شده</b>"
        note = "دکمه‌های زیر جدول دسترسی هر مورد رو تغییر می‌دن. وضعیت جدول جدا از تنظیم کلیه."
        blocks = text_blocks(text)
        text += f"\n{note}"
        values = await access.usage_for(session, kind, [entry.id for entry in entries[:PAGE]])
        metrics = []
        if not entries:
            text += "\nهنوز موردی ثبت نشده."
        for entry in entries[:PAGE]:
            ident, name = entry[:2]
            off = (kind, ident) in blocked
            name = " ".join(name.split())[:96] or str(ident)
            label = html.quote(name)
            display = name
            if kind == "user":
                username = entry.username or ""
                profile = f"https://t.me/{username}" if re.fullmatch(r"[A-Za-z0-9_]{1,32}", username) else f"tg://user?id={ident}"
                label = f'<a href="{profile}">{label}</a>'
                display = {"type": "url", "text": name, "url": profile}
            elif not entry.active:
                label += " (ربات عضو نیست)"
                display += " (خارج‌شده)"
            state = "🔴 بسته" if off else "🟢 باز"
            first, second = [fa_digits(str(n)) for n in values.get(ident, (0, 0))]
            metrics.append([display, first, second, state])
            count_text = f"پی‌وی {first} · گروه {second}" if kind == "user" else f"{first} تعامل · {second} کاربر"
            text += f"\n{label} · {state}\n{count_text}"
            rows.append([button(f"{'فعال‌کردن' if off else 'مسدودکردن'} · {name[:30]}",
                                f"access:set:{kind}:{ident}:{int(not off)}:{page}")])
        nav = []
        if page:
            nav.append(button("‹ قبلی", f"access:list:{kind}:{page - 1}"))
        if len(entries) > PAGE:
            nav.append(button("بعدی ›", f"access:list:{kind}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([button("‹ آمار و دسترسی", "access:home")])
        if metrics:
            blocks.append(rich_table(["کاربر", "پی‌وی", "گروه", "دسترسی"] if kind == "user" else
                                ["گروه", "تعامل", "کاربر یکتا", "دسترسی"], metrics))
        else:
            blocks.append({"type": "paragraph", "text": "هنوز موردی ثبت نشده."})
        blocks.append({"type": "footer", "text": note})
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return (text, kb, blocks) if rich else (text, kb)


@router.message(Command("access"))
async def show(message: Message, settings: Settings, session=None) -> None:
    if session is not None:
        text, kb = await screen(session, settings)
        await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^access:(?:home|list:(?:group|user):[0-9]{1,6}|set:(?:group|user):-?[0-9]{1,16}:[01]:[0-9]{1,6})$"))
async def navigate(query: CallbackQuery, settings: Settings, session=None) -> None:
    if session is None or not isinstance(query.message, Message):
        await query.answer()
        return
    _, action, *args = query.data.split(":")
    kind, page = "home", 0
    if action == "list":
        kind, page = args[0], int(args[1])
    elif action == "set":
        kind = args[0]
        ident, blocked, page = map(int, args[1:])
        if (kind == "user" and (ident == settings.bot_api_owner_id or ident < 0)) or (kind == "group" and ident > 0):
            await query.answer("این مورد قابل تغییر نیست.", show_alert=True)
            return
        await access.set_block(session, kind, ident, bool(blocked))
        await session.commit()
        if ident == 0:
            kind = "home"
    await query.answer("ذخیره شد" if action == "set" else None)
    text, kb = await screen(session, settings, kind, page)
    try:
        await query.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            await query.message.answer(text, reply_markup=kb)


@router.my_chat_member(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def membership(event: ChatMemberUpdated, session=None) -> None:
    if session is not None:
        new = event.new_chat_member
        active = new.status not in {"left", "kicked"} and getattr(new, "is_member", True)
        await access.record_group(session, event.chat, active)
