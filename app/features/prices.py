"""Public crypto prices via Binance: ``/price [symbol]`` in private chats and groups."""

from __future__ import annotations

import json
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

import aiohttp
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.core.logging import get_logger

log = get_logger(__name__)
router = Router(name="prices")

SYMBOLS = ["BTC", "ETH", "TON", "BNB", "SOL", "XRP", "DOGE", "TRX"]
_TTL_SECONDS = 60
_cache: dict[str, Any] = {"at": 0.0, "rows": []}


def _fmt_price(price: float) -> str:
    if price >= 1000:
        return f"{price:,.2f}"
    text = f"{price:,.4f}"
    if "." in text:
        text = text.rstrip("0")
        if text.endswith("."):
            text += "00"
        elif len(text.rsplit(".", 1)[1]) == 1:
            text += "0"
    return text


def _pct_text(change: float) -> str:
    arrow = "▲" if change >= 0 else "▼"
    return f"{arrow} <code>{change:+.2f}%</code>"


def _refresh_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 به‌روزرسانی", callback_data="price:refresh"),
    ]])


def format_prices(rows: list[dict[str, float]], *, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    lines = ["💰 <b>قیمت ارزها</b> · تتر (USDT)", ""]
    for row in rows:
        lines.append(
            f"🔸 <code>{row['symbol']}</code>  <code>${_fmt_price(row['price'])}</code>  {_pct_text(row['change24'])}"
        )
    lines += ["", f"🕒 به‌روزرسانی: <code>{now.strftime('%H:%M:%S')}</code> · منبع: Binance"]
    return "\n".join(lines)


def format_single_price(row: dict[str, float]) -> str:
    lines = [
        f"💰 <b>{row['symbol']}/USDT</b>",
        "",
        f"قیمت: <code>${_fmt_price(row['price'])}</code>",
        f"تغییر ۲۴ ساعته: {_pct_text(row['change24'])}",
    ]
    if row.get("high24"):
        lines.append(f"بیشترین ۲۴ ساعت: <code>${_fmt_price(row['high24'])}</code>")
    if row.get("low24"):
        lines.append(f"کمترین ۲۴ ساعت: <code>${_fmt_price(row['low24'])}</code>")
    return "\n".join(lines)


async def _fetch_tickers() -> list[dict[str, float]]:
    pairs = [f"{symbol}USDT" for symbol in SYMBOLS]
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            "https://api.binance.com/api/v3/ticker/24hr",
            params={"symbols": json.dumps(pairs, separators=(",", ":"))},
        ) as response:
            response.raise_for_status()
            payload = await response.json()
    by_symbol = {str(item.get("symbol") or ""): item for item in payload if isinstance(item, dict)}
    rows: list[dict[str, float]] = []
    for symbol in SYMBOLS:
        item = by_symbol.get(f"{symbol}USDT")
        if not item:
            continue
        rows.append({
            "symbol": symbol,
            "price": float(item["lastPrice"]),
            "change24": float(item["priceChangePercent"]),
            "high24": float(item.get("highPrice") or 0),
            "low24": float(item.get("lowPrice") or 0),
        })
    if not rows:
        raise RuntimeError("empty ticker response")
    return rows


async def _get_tickers(*, force: bool = False) -> list[dict[str, float]]:
    now = time.monotonic()
    if not force and _cache["rows"] and now - float(_cache["at"]) < _TTL_SECONDS:
        return list(_cache["rows"])
    rows = await _fetch_tickers()
    _cache.update(at=now, rows=rows)
    return rows


async def _price_text(symbol_arg: str) -> str:
    rows = await _get_tickers()
    if not symbol_arg:
        return format_prices(rows)
    wanted = symbol_arg.upper().removeprefix("$").removesuffix("USDT")
    for row in rows:
        if row["symbol"] == wanted:
            return format_single_price(row)
    supported = " · ".join(SYMBOLS)
    return f"⚠️ <code>{symbol_arg}</code> پشتیبانی نمی‌شود.\nارزهای قابل جست‌وجو: <code>{supported}</code>"


@router.message(Command("price", "prices", "coin", "coins"))
async def price_command(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip().split()[0] if (command.args or "").strip() else ""
    try:
        text = await _price_text(arg)
    except Exception as exc:  # noqa: BLE001 - user-facing failure, keep it short
        log.warning("price_fetch_failed", error=str(exc)[:200])
        await message.reply("⚠️ دریافت قیمت‌ها ناموفق بود؛ چند لحظه دیگر دوباره تلاش کن.")
        return
    await message.reply(text, reply_markup=_refresh_keyboard())


@router.callback_query(F.data == "price:refresh")
async def price_refresh(query: CallbackQuery) -> None:
    await query.answer()
    try:
        rows = await _get_tickers(force=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("price_refresh_failed", error=str(exc)[:200])
        await query.answer("به‌روزرسانی قیمت‌ها ناموفق بود.", show_alert=True)
        return
    edit_text = getattr(query.message, "edit_text", None)
    if callable(edit_text):
        with suppress(TelegramBadRequest):
            await edit_text(format_prices(rows), reply_markup=_refresh_keyboard())
