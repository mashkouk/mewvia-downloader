"""Live Iranian-market prices (Toman) via TGJU + Wallex, with BaBazar fallback.

Triggers in any chat when a message is just a currency name (e.g. «دلار» or
«قیمت یورو چنده؟»), plus the ``/price [symbol]`` command.
"""

from __future__ import annotations

import asyncio
import io
import re
import time
from contextlib import suppress
from pathlib import Path
from html import unescape
from typing import Any

import aiohttp
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message

from app.core.logging import get_logger
from app.core.units import fa_to_en_digits

log = get_logger(__name__)
router = Router(name="prices")

_TGJU_CATEGORIES = (28070, 91818, 28068, 91820, 92055, 28076, 6811, 6808, 6805)
_TTL_SECONDS = 60
_tgju_cache: dict[str, Any] = {"at": 0.0, "items": {}}
_wallex_cache: dict[str, Any] = {"at": 0.0, "items": {}}
_babazar_cache: dict[str, Any] = {"at": 0.0, "items": {}}
_sources_healthy: bool = True
_samples: dict[str, list[tuple[float, float]]] = {}
_klines_cache: dict[str, tuple[float, list[float]]] = {}
_TAG_RE = re.compile(r"<[^>]+>")
_SLUG_RE = re.compile(r"profile/([^\"/]+)")

# key -> (display name, emoji, aliases). TGJU items are keyed by profile slug,
# crypto items by their Wallex base symbol.
_TGJU_DEFS: dict[str, tuple[str, str, list[str]]] = {
    "price_dollar_rl": ("دلار آمریکا", "💵", ["دلار", "دلار امریکا", "دلار آمریکا", "دلار آزاد", "usd"]),
    "price_eur": ("یورو", "💶", ["یورو", "eur"]),
    "price_aed": ("درهم امارات", "💴", ["درهم", "درهم امارات", "aed"]),
    "price_gbp": ("پوند انگلیس", "💷", ["پوند", "پوند انگلیس", "gbp"]),
    "price_try": ("لیر ترکیه", "💱", ["لیر", "لیر ترکیه", "try"]),
    "price_chf": ("فرانک سوئیس", "💱", ["فرانک", "فرانک سوئیس", "فرانک سوییس", "chf"]),
    "price_cny": ("یوان چین", "💱", ["یوان", "یوان چین", "cny"]),
    "price_jpy": ("ین ژاپن", "💱", ["ین", "ین ژاپن", "jpy"]),
    "price_krw": ("وون کره جنوبی", "💱", ["وون", "وون کره", "krw"]),
    "price_cad": ("دلار کانادا", "💱", ["دلار کانادا", "cad"]),
    "price_aud": ("دلار استرالیا", "💱", ["دلار استرالیا", "aud"]),
    "price_nzd": ("دلار نیوزیلند", "💱", ["دلار نیوزیلند", "nzd"]),
    "price_sgd": ("دلار سنگاپور", "💱", ["دلار سنگاپور", "sgd"]),
    "price_inr": ("روپیه هند", "💱", ["روپیه هند", "روپیه", "inr"]),
    "price_pkr": ("روپیه پاکستان", "💱", ["روپیه پاکستان", "pkr"]),
    "price_iqd": ("دینار عراق", "💱", ["دینار عراق", "دینار", "iqd"]),
    "price_syp": ("لیر سوریه", "💱", ["لیر سوریه", "syp"]),
    "price_afn": ("افغانی", "💱", ["افغانی", "afn"]),
    "price_dkk": ("کرون دانمارک", "💱", ["کرون دانمارک", "dkk"]),
    "price_sek": ("کرون سوئد", "💱", ["کرون سوئد", "sek"]),
    "price_nok": ("کرون نروژ", "💱", ["کرون نروژ", "nok"]),
    "price_qar": ("ریال قطر", "💱", ["ریال قطر", "qar"]),
    "price_omr": ("ریال عمان", "💱", ["ریال عمان", "omr"]),
    "price_kwd": ("دینار کویت", "💱", ["دینار کویت", "kwd"]),
    "price_bhd": ("دینار بحرین", "💱", ["دینار بحرین", "bhd"]),
    "price_myr": ("رینگیت مالزی", "💱", ["رینگیت", "رینگیت مالزی", "myr"]),
    "price_thb": ("بات تایلند", "💱", ["بات", "بات تایلند", "thb"]),
    "price_hkd": ("دلار هنگ کنگ", "💱", ["دلار هنگ کنگ", "hkd"]),
    "price_rub": ("روبل روسیه", "💱", ["روبل", "روبل روسیه", "rub"]),
    "price_azn": ("منات آذربایجان", "💱", ["منات", "منات آذربایجان", "azn"]),
    "price_amd": ("درام ارمنستان", "💱", ["درام", "درام ارمنستان", "amd"]),
    "price_gel": ("لاری گرجستان", "💱", ["لاری", "لاری گرجستان", "gel"]),
    "price_kzt": ("تنگه قزاقستان", "💱", ["تنگه", "kzt"]),
    "price_sar": ("ریال عربستان", "💱", ["ریال عربستان", "ریال سعودی", "ریال", "sar"]),
    "geram18": ("طلای ۱۸ عیار", "🥇", ["طلا", "طلای 18", "طلای ۱۸", "طلای هجده", "گرم طلا", "طلای 18 عیار", "طلای ۱۸ عیار"]),
    "geram24": ("طلای ۲۴ عیار", "🥇", ["طلای 24", "طلای ۲۴", "طلای 24 عیار", "طلای ۲۴ عیار"]),
    "mesghal": ("مثقال طلا", "🥇", ["مثقال", "مثقال طلا"]),
    "sekee": ("سکه امامی", "🪙", ["سکه", "سکه امامی"]),
    "sekeb": ("سکه بهار آزادی", "🪙", ["سکه بهار آزادی", "بهار آزادی"]),
    "nim": ("نیم سکه", "🪙", ["نیم سکه"]),
    "rob": ("ربع سکه", "🪙", ["ربع سکه"]),
    "gerami": ("سکه گرمی", "🪙", ["سکه گرمی"]),
    "silver_999": ("نقره ۹۹۹", "🥈", ["نقره", "نقره 999", "نقره ۹۹۹"]),
    "ons": ("انس طلا", "🥇", ["انس طلا", "اونس طلا", "انس", "xau"]),
    "silver": ("انس نقره", "🥈", ["انس نقره", "اونس نقره", "xag"]),
    "platinum": ("پلاتین", "💠", ["پلاتین", "pt"]),
    "palladium": ("پالادیوم", "💠", ["پالادیوم", "pd"]),
    "energy-brent-oil": ("نفت برنت", "🛢️", ["نفت", "نفت برنت", "برنت", "brent"]),
    "energy-crude-oil": ("نفت خام آمریکا", "🛢️", ["نفت خام", "نفت آمریکا", "wti"]),
    "energy_natural_gas": ("گاز طبیعی", "🔥", ["گاز طبیعی", "گاز", "natgas"]),
    "basemetal-london-copper": ("مس", "🟠", ["مس", "مس لندن", "copper"]),
    "basemetal-aluminum": ("آلومینیوم", "💱", ["آلومینیوم", "آلومینیم", "aluminum"]),
    "basemetal-zinc": ("روی", "💱", ["روی", "zinc"]),
    "basemetal-nickel": ("نیکل", "💱", ["نیکل", "nickel"]),
    "basemetal-lead": ("سرب", "💱", ["سرب", "lead"]),
    "basemetal-tin": ("قلع", "💱", ["قلع", "tin"]),
    "basemetal-iron-ore": ("سنگ آهن", "⛰️", ["سنگ آهن", "iron ore"]),
    "basemetal-steel": ("فولاد", "🏭", ["فولاد", "steel"]),
    "commodities-us-sugar": ("شکر", "💱", ["شکر", "sugar"]),
    "commodities-us-cotton": ("پنبه", "💱", ["پنبه", "cotton"]),
    "commodities-us-coffee": ("قهوه", "☕", ["قهوه", "coffee"]),
    "commodities-us-cocoa": ("کاکائو", "🍫", ["کاکائو", "cocoa"]),
    "commodities-lumber": ("الوار", "🌲", ["الوار", "lumber"]),
    "commodities-tea": ("چای", "🍵", ["چای", "tea"]),
    "commodities-orange-juice": ("آب پرتقال", "🍊", ["آب پرتقال", "orange juice"]),
}

# TGJU global items are quoted in USD: slug -> (unit label, divisor to USD)
_GLOBAL_USD: dict[str, tuple[str, float]] = {
    "ons": ("هر اونس تروی", 1), "silver": ("هر اونس تروی", 1),
    "platinum": ("هر اونس تروی", 1), "palladium": ("هر اونس تروی", 1),
    "energy-brent-oil": ("هر بشکه", 1), "energy-crude-oil": ("هر بشکه", 1),
    "energy_natural_gas": ("هر میلیون BTU", 1),
    "basemetal-london-copper": ("هر تن", 1), "basemetal-aluminum": ("هر تن", 1),
    "basemetal-zinc": ("هر تن", 1), "basemetal-nickel": ("هر تن", 1),
    "basemetal-lead": ("هر تن", 1), "basemetal-tin": ("هر تن", 1),
    "basemetal-iron-ore": ("هر تن", 1), "basemetal-steel": ("هر تن", 1),
    "commodities-us-sugar": ("هر پوند", 100), "commodities-us-cotton": ("هر پوند", 100),
    "commodities-us-coffee": ("هر پوند", 100), "commodities-us-cocoa": ("هر پوند", 100),
    "commodities-lumber": ("هر واحد", 1), "commodities-tea": ("هر کیلوگرم", 100),
    "commodities-orange-juice": ("هر پوند", 100),
}
_STEEL_DEFS: dict[str, tuple[str, str, list[str]]] = {
    "steel_rebar12": ("میلگرد ۱۲", "🏗️", ["آهن", "میلگرد", "میلگرد ۱۲", "rebar"]),
    "steel_beam16": ("تیرآهن ۱۶", "🏗️", ["تیرآهن", "تیرآهن ۱۶", "beam"]),
    "steel_sheet3": ("ورق سیاه ۳ میل", "🏗️", ["ورق", "ورق سیاه", "ورق سیاه ۳ میل"]),
}
_STEEL_PAGES = {
    "steel_rebar12": ("https://alanchand.com/steel-price/rebar", "میلگرد ۱۲"),
    "steel_beam16": ("https://alanchand.com/steel-price/beam", "تیرآهن ۱۶"),
    "steel_sheet3": ("https://alanchand.com/steel-price/black-sheet", "ورق سیاه ۳ میل"),
}
_steel_cache: dict[str, Any] = {"at": 0.0, "items": {}}
_WALLEX_DEFS: dict[str, tuple[str, str, list[str]]] = {
    "BTC": ("بیت‌کوین", "₿", ["بیت کوین", "بیتکوین", "btc"]),
    "ETH": ("اتریوم", "Ξ", ["اتریوم", "eth"]),
    "USDT": ("تتر", "₮", ["تتر", "usdt"]),
    "TON": ("تن کوین", "💎", ["تن کوین", "تون کوین", "ton", "گرام", "ارز گرام", "ارز تون"]),
    "SOL": ("سولانا", "◎", ["سولانا", "sol"]),
    "XRP": ("ریپل", "✕", ["ریپل", "xrp"]),
    "DOGE": ("دوج کوین", "Ð", ["دوج کوین", "دوج", "doge"]),
    "BNB": ("بایننس کوین", "💱", ["بایننس کوین", "bnb"]),
    "TRX": ("ترون", "💱", ["ترون", "trx"]),
    "ADA": ("کاردانو", "💱", ["کاردانو", "ada"]),
    "LTC": ("لایت کوین", "💱", ["لایت کوین", "ltc"]),
}
_MAIN_KEYS = ["price_dollar_rl", "price_eur", "price_gbp", "price_aed", "price_sar",
              "geram18", "sekee", "BTC", "USDT"]
_BANNER = Path(__file__).resolve().parents[2] / "assets" / "price-banner.jpg"
_BANNERS_DIR = _BANNER.parent / "prices"
_BASE_BANNER = _BANNER.parent / "price-base.jpg"
_HISTORY_CACHE: dict[str, tuple[float, list[float]]] = {}
_RENDER_CACHE: dict[str, tuple[float, bytes]] = {}

# BaBazar (https://babazar.ir/api/markets) is used as a live fallback source
# whenever TGJU's list-data API or Wallex fails. Its IRT prices are in Toman
# and its USD prices are global quotes (e.g. XAUUSD). BaBazar has no free-market
# USD/IRR symbol, so «دلار آزاد» still comes from TGJU (API or profile page).
_BABAZAR_TO_KEY: dict[str, str] = {
    "GOLD18": "geram18", "GOLD24": "geram24", "MESGHAL": "mesghal",
    "EMAMI": "sekee", "BAHAR": "sekeb", "NIM": "nim", "ROB": "rob", "GERAMI": "gerami",
    "SILVER999": "silver_999",
    "XAUUSD": "ons", "XAGUSD": "silver", "XPTUSD": "platinum", "XPDUSD": "palladium",
    "BRENTUSD": "energy-brent-oil", "WTIUSD": "energy-crude-oil", "NATGASUSD": "energy_natural_gas",
    "COPPERUSD": "basemetal-london-copper", "ALUMINUMUSD": "basemetal-aluminum",
    "ZINCUSD": "basemetal-zinc", "NICKELUSD": "basemetal-nickel",
    "LEADUSD": "basemetal-lead", "TINUSD": "basemetal-tin",
    "USDT": "USDT", "BTC": "BTC", "ETH": "ETH", "SOL": "SOL", "XRP": "XRP",
    "DOGE": "DOGE", "BNB": "BNB", "TRX": "TRX", "ADA": "ADA", "LTC": "LTC",
}
_KEY_TO_BABAZAR: dict[str, str] = {v: k for k, v in _BABAZAR_TO_KEY.items()}


def _normalize(text: str) -> str:
    out = text.strip().lower().replace("ي", "ی").replace("ك", "ک").replace("‌", " ")
    out = out.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    out = re.sub(r"[؟?!.,;:«»\"'`~|/\\\-_()\[\]{}<>*+#@%]", " ", out)
    return re.sub(r"\s+", " ", out).strip()


def _build_alias_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for slug, (_name, _emoji, aliases) in _TGJU_DEFS.items():
        index[_normalize(slug.removeprefix("price_"))] = slug
        for alias in aliases:
            index[_normalize(alias)] = slug
    for base, (_name, _emoji, aliases) in _WALLEX_DEFS.items():
        index[_normalize(base)] = base
        for alias in aliases:
            index[_normalize(alias)] = base
    for steel_key, (_name, _emoji, aliases) in _STEEL_DEFS.items():
        for alias in aliases:
            index[_normalize(alias)] = steel_key
    return index


_ALIASES = _build_alias_index()


def _match_key(text: str) -> str | None:
    core = _normalize(text or "")
    if not core or core.startswith("/"):
        return None
    for prefix in ("قیمت ", "نرخ "):
        if core.startswith(prefix):
            core = core[len(prefix):].strip()
            break
    for suffix in (" امروز چنده", " چنده", " چند است", " چند", " امروز"):
        if core.endswith(suffix):
            core = core[:-len(suffix)].strip()
            break
    return _ALIASES.get(core)


_AMOUNT_RE = re.compile(r"^\s*([0-9۰-۹٠-٩][0-9۰-۹٠-۹٠-٩٬,٫./]*)\s+(.+)$")


def _parse_amount(raw: str) -> float | None:
    text = raw.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")).translate(
        str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    text = text.replace("٬", "").replace(",", "").replace("٫", ".")
    if text.count("/") == 1 and "." not in text:
        text = text.replace("/", ".")
    try:
        value = float(text)
    except ValueError:
        return None
    return value if 0 < value <= 1e12 else None


def _match_amount(text: str) -> tuple[float, str] | None:
    """Match «100 دلار» / «۵ طلا» / «دلار ۱۰۰» -> (amount, currency key)."""
    raw = (text or "").strip()
    match = _AMOUNT_RE.match(raw)
    if match:
        amount = _parse_amount(match.group(1))
        key = _match_key(match.group(2)) if amount is not None else None
        if amount is not None and key:
            return amount, key
    tail = re.match(r"^(.+?)\s+([0-9۰-۹٠-٩][0-9۰-۹٠-۹٠-٩٬,٫./]*)$", raw)
    if tail:
        amount = _parse_amount(tail.group(2))
        key = _match_key(tail.group(1)) if amount is not None else None
        if amount is not None and key:
            return amount, key
    return None


def _is_bare_price_request(text: str) -> bool:
    """True for a bare «قیمت» (optionally «قیمت چنده/امروز») with no currency named.

    Such messages run the plain /price command (the main list) instead of a
    single-currency answer.
    """
    core = _normalize(text or "")
    if not core or core.startswith("/"):
        return False
    if _match_key(text) or _match_amount(text):
        return False
    for prefix in ("قیمت ", "نرخ "):
        if core.startswith(prefix):
            core = core[len(prefix):].strip()
            break
    for suffix in (" امروز چنده", " چنده", " چند است", " چند", " امروز"):
        if core.endswith(suffix):
            core = core[:-len(suffix)].strip()
            break
    if core in ("چنده", "چند", "چند است", "امروز"):
        core = ""
    return core in ("", "قیمت", "نرخ")


# All numeric values in the currency section use ASCII digits and standard
# , / . separators; Persian text labels stay untouched.
def _num(value: float) -> str:
    return f"{float(value):,.0f}"


def _usd(value: float) -> str:
    return f"{float(value):,.2f}"


def _amount(value: float) -> str:
    value = float(value)
    if value.is_integer():
        return _num(value)
    return f"{value:,f}".rstrip("0").rstrip(".")


def _pct_text(change: float) -> str:
    icon = "📈" if change >= 0 else "📉"
    return f"{icon} <b>{float(change):+.2f}%</b>"


def _en_text(text: str) -> str:
    """Keep every number in price replies ASCII, including labels and dates."""
    return fa_to_en_digits(text).replace("٬", ",").replace("٫", ".").replace("٪", "%")


def _bold_text(text: str) -> str:
    """Bold the whole price reply without nesting <b> tags.

    Inline <code> is stripped first: Telegram renders <code> monospace and
    does not visually bold it inside <b>, so numbers would look unbolded.
    """
    inner = text.replace('<b>', '').replace('</b>', '')
    inner = inner.replace('<code>', '').replace('</code>', '')
    return f"<b>{inner}</b>"


def _strip_tags(value: Any) -> str:
    return unescape(_TAG_RE.sub("", str(value or ""))).strip()


def _parse_number(value: Any) -> float | None:
    text = _strip_tags(value).replace(",", "").replace("٬", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def _parse_tgju_rows(payload: Any) -> dict[str, dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for row in (payload or {}).get("data") or []:
        if not isinstance(row, list) or len(row) < 3:
            continue
        slug_match = _SLUG_RE.search(str(row[0]))
        price = _parse_number(row[1])
        if not slug_match or price is None:
            continue
        items[slug_match.group(1)] = {
            "name": _strip_tags(row[0]),
            "price_rial": price,
            "date": _strip_tags(row[2]) if len(row) > 2 else "",
            "high_rial": _parse_number(row[5]) if len(row) > 5 else None,
            "low_rial": _parse_number(row[6]) if len(row) > 6 else None,
        }
    return items


async def _fetch_tgju_profile_price(session: aiohttp.ClientSession, slug: str) -> dict[str, Any] | None:
    timeout = aiohttp.ClientTimeout(total=6, sock_connect=3, sock_read=3)
    for attempt in range(2):
        try:
            async with session.get(
                f"https://www.tgju.org/profile/{slug}",
                params={"_": int(time.time())},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=timeout,
            ) as response:
                response.raise_for_status()
                html = await response.text()
            text = re.sub(r"\s+", " ", unescape(_TAG_RE.sub(" ", html)))
            match = re.search(r"نرخ فعلی\s*:?\s*([0-9][0-9,]*)", text)
            if not match:
                return None
            return {
                "name": _TGJU_DEFS.get(slug, (slug, "", []))[0],
                "price_rial": float(match.group(1).replace(",", "")),
            }
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt:
                raise
    return None


async def _fetch_tgju_items() -> dict[str, dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=12, sock_connect=4, sock_read=6)
    items: dict[str, dict[str, Any]] = {}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async def fetch_profile(slug: str) -> dict[str, Any] | None:
            return await _fetch_tgju_profile_price(session, slug)

        # The free-market USD profile is fast (~0.8s) and authoritative even
        # when the list-data API is slow or CDN-cached; grab it first so
        # «دلار آزاد» and global USD conversions never depend on category calls.
        core = ["price_dollar_rl", "price_sar", "geram18", "sekee"]

        async def fetch_category(category: int) -> dict[str, dict[str, Any]]:
            async with session.get(
                "https://api.tgju.org/v1/market/list-data",
                # The CDN serves a stale cached variant for the canonical URL
                # (date falls back to a bare day); a changing query value
                # bypasses it and returns the live tick.
                params={"category_ids": category, "extra_data": 1, "lang": "fa", "start": 0, "length": 200, "_": int(time.time())},
                timeout=aiohttp.ClientTimeout(total=5, sock_connect=2, sock_read=3),
            ) as response:
                response.raise_for_status()
                return _parse_tgju_rows(await response.json())

        core_results, cat_results = await asyncio.gather(
            asyncio.gather(*(fetch_profile(s) for s in core), return_exceptions=True),
            asyncio.wait_for(
                asyncio.gather(*(fetch_category(c) for c in _TGJU_CATEGORIES), return_exceptions=True),
                timeout=2.5,
            ),
            return_exceptions=True,
        )
        for slug, result in zip(core, core_results if isinstance(core_results, list) else []):
            if isinstance(result, dict) and result:
                items[slug] = result
        if isinstance(cat_results, list):
            for result in cat_results:
                if isinstance(result, dict):
                    items.update(result)
        elif isinstance(cat_results, BaseException):
            log.warning("tgju_categories_timeout", error=str(cat_results)[:120])

        # Fill missing main items from their profile pages when categories failed.
        extra_slugs = [
            s for s in ("price_eur", "price_gbp", "price_aed", "geram24", "mesghal",
                        "sekeb", "nim", "rob", "gerami", "ons", "silver")
            if s not in items
        ]
        if extra_slugs:
            extra_results = await asyncio.gather(
                *(fetch_profile(s) for s in extra_slugs), return_exceptions=True,
            )
            for slug, result in zip(extra_slugs, extra_results):
                if isinstance(result, dict) and result:
                    items[slug] = result
    if not items:
        raise RuntimeError("empty TGJU response")
    return items


async def _fetch_wallex_items() -> dict[str, dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            "https://api.wallex.ir/v1/markets", params={"_": int(time.time())}
        ) as response:
            response.raise_for_status()
            payload = await response.json()
    symbols = ((payload or {}).get("result") or {}).get("symbols") or {}
    items: dict[str, dict[str, Any]] = {}
    for base in _WALLEX_DEFS:
        stats = (symbols.get(f"{base}TMN") or {}).get("stats") or {}
        price = _parse_number(stats.get("lastPrice"))
        if price is None:
            continue
        change = stats.get("24h_ch")
        items[base] = {
            "name": _WALLEX_DEFS[base][0],
            "price_toman": price,
            "change24": float(change) if isinstance(change, (int, float)) else None,
            "high_toman": _parse_number(stats.get("24h_highPrice")),
            "low_toman": _parse_number(stats.get("24h_lowPrice")),
        }
    if not items:
        raise RuntimeError("empty Wallex response")
    return items


async def _get_tgju_items(*, force: bool = False) -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    if not force and _tgju_cache["items"] and now - float(_tgju_cache["at"]) < _TTL_SECONDS:
        return dict(_tgju_cache["items"])
    items = await _fetch_tgju_items()
    _tgju_cache.update(at=now, items=items)
    return items


async def _get_wallex_items(*, force: bool = False) -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    if not force and _wallex_cache["items"] and now - float(_wallex_cache["at"]) < _TTL_SECONDS:
        return dict(_wallex_cache["items"])
    items = await _fetch_wallex_items()
    _wallex_cache.update(at=now, items=items)
    return items


async def _fetch_babazar_items() -> dict[str, dict[str, Any]]:
    """Fetch live prices from BaBazar's public JSON API (11 pages of 100)."""
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}) as session:
        async def fetch_page(page: int) -> list[dict[str, Any]]:
            async with session.get(
                "https://babazar.ir/api/markets",
                params={"limit": 100, "page": page},
                headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            ) as response:
                response.raise_for_status()
                payload = await response.json()
            return payload.get("items") or []

        results = await asyncio.gather(*(fetch_page(p) for p in range(1, 12)), return_exceptions=True)
    items: dict[str, dict[str, Any]] = {}
    for result in results:
        if not isinstance(result, list):
            continue
        for row in result:
            key = _BABAZAR_TO_KEY.get(str(row.get("symbol") or ""))
            if not key or key in items:
                continue
            currency = str(row.get("currency") or "").upper()
            price = _parse_number(row.get("price"))
            if price is None or price <= 0:
                continue
            if currency in ("IRT", "TOMAN", "IRR"):
                toman, usd = price, None
            elif currency == "USD":
                toman, usd = None, price
            else:
                continue
            change = row.get("change24h")
            items[key] = {
                "symbol": row.get("symbol"),
                "toman": toman,
                "usd": usd,
                "change24": float(change) if isinstance(change, (int, float)) else None,
            }
    if not items:
        raise RuntimeError("empty BaBazar response")
    return items


async def _get_babazar_items(*, force: bool = False) -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    if not force and _babazar_cache["items"] and now - float(_babazar_cache["at"]) < _TTL_SECONDS:
        return dict(_babazar_cache["items"])
    items = await _fetch_babazar_items()
    _babazar_cache.update(at=now, items=items)
    return items


def _dollar_toman(tgju: dict[str, Any], babazar: dict[str, Any]) -> float:
    rial = (tgju.get("price_dollar_rl") or {}).get("price_rial")
    if rial:
        return float(rial) / 10
    usdt = (babazar.get("USDT") or {}).get("toman")
    return float(usdt) if usdt else 0.0


def _babazar_view(key: str, babazar: dict[str, Any], dollar_toman: float) -> dict[str, Any] | None:
    raw = babazar.get(key)
    if not raw:
        return None
    definition = _TGJU_DEFS.get(key) or _WALLEX_DEFS.get(key)
    name, emoji = (definition[0], definition[1]) if definition else (str(raw.get("symbol") or key), "💱")
    if raw.get("usd") is not None:
        if not dollar_toman:
            return None
        toman = float(raw["usd"]) * dollar_toman
        usd: float | None = float(raw["usd"])
    elif raw.get("toman") is not None:
        toman = float(raw["toman"])
        usd = toman / dollar_toman if dollar_toman else None
    else:
        return None
    view: dict[str, Any] = {
        "key": key,
        "name": name,
        "emoji": emoji,
        "toman": toman,
        "rial": toman * 10,
        "change24": raw.get("change24"),
        "date": "",
        "source": "با بازار",
    }
    if key in _GLOBAL_USD:
        view["usd"] = usd
        view["unit"] = _GLOBAL_USD[key][0]
    return view


def _item_view(key: str, tgju: dict[str, Any], wallex: dict[str, Any]) -> dict[str, Any] | None:
    if key in _TGJU_DEFS:
        raw = tgju.get(key)
        if not raw:
            return None
        name, emoji, _aliases = _TGJU_DEFS[key]
        if key in _GLOBAL_USD:
            unit, divisor = _GLOBAL_USD[key]
            dollar_toman = float((tgju.get("price_dollar_rl") or {}).get("price_rial") or 0) / 10
            usd = float(raw["price_rial"]) / divisor
            rate = dollar_toman or 1.0
            return {
                "key": key,
                "name": name,
                "emoji": emoji,
                "toman": usd * rate,
                "rial": usd * rate * 10,
                "usd": usd,
                "unit": unit,
                "high_toman": (float(raw["high_rial"]) / divisor * rate) if raw.get("high_rial") else None,
                "low_toman": (float(raw["low_rial"]) / divisor * rate) if raw.get("low_rial") else None,
                "change24": None,
                "date": raw.get("date") or "",
                "source": "TGJU",
            }
        return {
            "key": key,
            "name": name,
            "emoji": emoji,
            "toman": float(raw["price_rial"]) / 10,
            "rial": float(raw["price_rial"]),
            "high_toman": (float(raw["high_rial"]) / 10) if raw.get("high_rial") else None,
            "low_toman": (float(raw["low_rial"]) / 10) if raw.get("low_rial") else None,
            "change24": None,
            "date": raw.get("date") or "",
            "source": "TGJU",
        }
    raw = wallex.get(key)
    if not raw:
        return None
    _name, emoji, _aliases = _WALLEX_DEFS[key]
    return {
        "key": key,
        "name": raw.get("name") or _name,
        "emoji": emoji,
        "toman": float(raw["price_toman"]),
        "rial": float(raw["price_toman"]) * 10,
        "high_toman": raw.get("high_toman"),
        "low_toman": raw.get("low_toman"),
        "change24": raw.get("change24"),
        "date": "",
        "source": raw.get("source") or "والکس",
    }


def format_single(
    view: dict[str, Any], change24: float | None = None, change1h: float | None = None,
) -> str:
    lines = [
        f"{view['emoji']} <b>{view['name']}</b>",
        "",
        f"💰 قیمت: <code>{_num(view['toman'])} تومان</code>",
        f"🏷️ معادل ریالی: <code>{_num(view['rial'])} ریال</code>",
    ]
    if view.get("usd"):
        lines.append(f"🌍 قیمت دلاری: <code>${_usd(view['usd'])}</code> {view.get('unit', '')}".rstrip())
    change24 = change24 if change24 is not None else view.get("change24")
    if change24 is not None:
        lines.append("")
        lines.append(f"⏳ تغییر ۲۴ ساعته: {_pct_text(change24)}")
    if change1h is not None:
        lines.append(f"🕐 تغییر ساعتی: {_pct_text(change1h)}")
    if view.get("high_toman"):
        lines.append(f"🟢 بیشترین امروز: <code>{_num(view['high_toman'])} تومان</code>")
    if view.get("low_toman"):
        lines.append(f"🔴 کمترین امروز: <code>{_num(view['low_toman'])} تومان</code>")
    if view.get("date"):
        lines.append(f"🕒 آخرین نرخ ثبت‌شده: <code>{fa_to_en_digits(str(view['date']))}</code>")
    lines.append(f"📡 منبع: {view['source']}")
    return _bold_text(_en_text("\n".join(lines)))


def format_amount_single(
    view: dict[str, Any], amount: float, change24: float | None = None, change1h: float | None = None,
) -> str:
    lines = [
        f"{view['emoji']} <b>{view['name']}</b> × <code>{_amount(amount)}</code>",
        "",
        f"💰 قیمت واحد: <code>{_num(view['toman'])} تومان</code>",
        f"🧮 ارزش {_amount(amount)} {view['name']}: <code>{_num(amount * float(view['toman']))} تومان</code>",
        f"🏷️ معادل ریالی: <code>{_num(amount * float(view['rial']))} ریال</code>",
    ]
    if view.get("usd"):
        lines.append(f"🌍 قیمت دلاری واحد: <code>${_usd(view['usd'])}</code> {view.get('unit', '')}".rstrip())
    change24 = change24 if change24 is not None else view.get("change24")
    if change24 is not None:
        lines.append("")
        lines.append(f"⏳ تغییر ۲۴ ساعته: {_pct_text(change24)}")
    if change1h is not None:
        lines.append(f"🕐 تغییر ساعتی: {_pct_text(change1h)}")
    if view.get("high_toman"):
        lines.append(f"🟢 بیشترین امروز: <code>{_num(view['high_toman'])} تومان</code>")
    if view.get("low_toman"):
        lines.append(f"🔴 کمترین امروز: <code>{_num(view['low_toman'])} تومان</code>")
    if view.get("date"):
        lines.append(f"🕒 آخرین نرخ ثبت‌شده: <code>{fa_to_en_digits(str(view['date']))}</code>")
    lines.append(f"📡 منبع: {view['source']}")
    return _bold_text(_en_text("\n".join(lines)))


def format_main_list(views: list[dict[str, Any]]) -> str:
    lines = ["💰 <b>قیمت‌های بازار ایران</b>", ""]
    for view in views:
        lines.append(f"{view['emoji']} {view['name']}: <code>{_num(view['toman'])} تومان</code>")
    lines += ["", "💡 برای هر ارز کافی است فقط اسمش را بنویسی؛ مثل «دلار»."]
    return _bold_text(_en_text("\n".join(lines)))


_CRYPTO_HISTORY_SLUGS = {
    "BTC": "crypto-bitcoin", "ETH": "crypto-ethereum", "TON": "crypto-toncoin",
    "SOL": "crypto-solana", "XRP": "crypto-ripple", "DOGE": "crypto-dogecoin",
    "BNB": "crypto-binance-coin", "TRX": "crypto-tron", "ADA": "crypto-cardano", "LTC": "crypto-litecoin",
}
# key -> (emblem text, code label, accent, emblem fg)
_EMBLEMS: dict[str, tuple[str, str, str, str]] = {
    "price_dollar_rl": ("$", "USD", "#34c759", "#ffffff"), "price_eur": ("€", "EUR", "#4f7cff", "#ffffff"),
    "price_aed": ("AED", "AED", "#00b39b", "#ffffff"), "price_gbp": ("£", "GBP", "#9b5cff", "#ffffff"),
    "price_try": ("₺", "TRY", "#e63c3c", "#ffffff"), "price_chf": ("CHF", "CHF", "#e63946", "#ffffff"),
    "price_cny": ("¥", "CNY", "#d90429", "#ffd60a"), "price_jpy": ("¥", "JPY", "#e63946", "#ffffff"),
    "price_krw": ("₩", "KRW", "#3a5ccc", "#ffffff"), "price_cad": ("$", "CAD", "#ff5964", "#ffffff"),
    "price_aud": ("$", "AUD", "#2ec4b6", "#ffffff"), "price_nzd": ("$", "NZD", "#4a6fa5", "#ffffff"),
    "price_sgd": ("$", "SGD", "#00a896", "#ffffff"), "price_inr": ("₹", "INR", "#ff8c42", "#ffffff"),
    "price_pkr": ("Rs", "PKR", "#2a9d8f", "#ffffff"), "price_iqd": ("IQD", "IQD", "#c9a227", "#ffffff"),
    "price_syp": ("SYP", "SYP", "#8a7a5a", "#ffffff"), "price_afn": ("AFN", "AFN", "#7fb069", "#ffffff"),
    "price_dkk": ("kr", "DKK", "#c8102e", "#ffffff"), "price_sek": ("kr", "SEK", "#005293", "#ffffff"),
    "price_nok": ("kr", "NOK", "#ba0c2f", "#ffffff"), "price_qar": ("QAR", "QAR", "#8d1b3d", "#ffd9e2"),
    "price_omr": ("OMR", "OMR", "#c8102e", "#ffffff"), "price_kwd": ("KWD", "KWD", "#007a3d", "#ffffff"),
    "price_bhd": ("BHD", "BHD", "#ce1126", "#ffffff"), "price_myr": ("MYR", "MYR", "#cc0001", "#ffe45e"),
    "price_thb": ("฿", "THB", "#2d2a9f", "#ffffff"), "price_hkd": ("HK$", "HKD", "#b03a2e", "#ffffff"),
    "price_rub": ("₽", "RUB", "#5b8cff", "#ffffff"), "price_azn": ("AZN", "AZN", "#00aeef", "#ffffff"),
    "price_amd": ("AMD", "AMD", "#d90012", "#ffffff"), "price_gel": ("GEL", "GEL", "#e30613", "#ffffff"),
    "price_kzt": ("₸", "KZT", "#00afca", "#ffffff"), "price_sar": ("SAR", "SAR", "#006c35", "#ffffff"),
    "geram18": ("Au", "18K", "#d4a428", "#4a3200"), "geram24": ("Au", "24K", "#d4a428", "#4a3200"),
    "mesghal": ("Au", "Au", "#d4a428", "#4a3200"), "sekee": ("SEKEH", "SEKEH", "#d4a428", "#4a3200"),
    "sekeb": ("BAHAR", "BAHAR", "#d4a428", "#4a3200"), "nim": ("NIM", "NIM", "#d4a428", "#4a3200"),
    "rob": ("ROB", "ROB", "#d4a428", "#4a3200"), "gerami": ("GERAMI", "GERAMI", "#d4a428", "#4a3200"),
    "silver_999": ("Ag", "Ag", "#aab4c0", "#2c3644"),
    "BTC": ("B", "BTC", "#f7931a", "#ffffff"), "ETH": ("Ξ", "ETH", "#627eea", "#ffffff"),
    "USDT": ("₮", "USDT", "#26a17b", "#ffffff"), "TON": ("✈", "TON", "#0098ea", "#ffffff"),
    "SOL": ("◎", "SOL", "#9945ff", "#ffffff"), "XRP": ("✕", "XRP", "#3d3d3d", "#ffffff"),
    "DOGE": ("Ð", "DOGE", "#c2a633", "#ffffff"), "BNB": ("BNB", "BNB", "#f0b90b", "#3a2c00"),
    "TRX": ("TRX", "TRX", "#ff060a", "#ffffff"), "ADA": ("ADA", "ADA", "#0033ad", "#ffffff"),
    "LTC": ("Ł", "LTC", "#345d9d", "#ffffff"),
}


_EMBLEMS.update({
    "ons": ("Au", "XAU", "#d4a428", "#4a3200"), "silver": ("Ag", "XAG", "#aab4c0", "#2c3644"),
    "platinum": ("Pt", "PT", "#7dd3d8", "#173a3e"), "palladium": ("Pd", "PD", "#cfd6dd", "#333333"),
    "energy-brent-oil": ("Brent", "BRENT", "#1f3a5f", "#ffffff"), "energy-crude-oil": ("WTI", "WTI", "#264653", "#ffffff"),
    "energy_natural_gas": ("NG", "NG", "#3a86ff", "#ffffff"),
    "basemetal-london-copper": ("Cu", "LME", "#b87333", "#ffffff"), "basemetal-aluminum": ("Al", "ALU", "#8fa3b8", "#ffffff"),
    "basemetal-zinc": ("Zn", "ZN", "#7d8590", "#ffffff"), "basemetal-nickel": ("Ni", "NI", "#9aa5b1", "#ffffff"),
    "basemetal-lead": ("Pb", "PB", "#5d6d7e", "#ffffff"), "basemegal-tin": ("Sn", "SN", "#95a5a6", "#ffffff"),
    "basemetal-tin": ("Sn", "SN", "#95a5a6", "#ffffff"), "basemetal-iron-ore": ("Fe", "IRON", "#8a5a44", "#ffffff"),
    "basemetal-steel": ("Fe", "STEEL", "#8a8f98", "#ffffff"),
    "commodities-us-sugar": ("Su", "SUGAR", "#e8e3d9", "#6b5d3f"), "commodities-us-cotton": ("Ct", "COTTON", "#f2ede4", "#6b6250"),
    "commodities-us-coffee": ("Cf", "COFFEE", "#6f4e37", "#ffffff"), "commodities-us-cocoa": ("Cc", "COCOA", "#5d3a1a", "#ffffff"),
    "commodities-lumber": ("Lm", "LUMBER", "#8a6d3b", "#ffffff"), "commodities-tea": ("Te", "TEA", "#7fb069", "#ffffff"),
    "commodities-orange-juice": ("OJ", "OJ", "#ff8c42", "#ffffff"),
    "steel_rebar12": ("Fe", "REBAR", "#8a8f98", "#ffffff"), "steel_beam16": ("Bm", "BEAM", "#8a8f98", "#ffffff"),
    "steel_sheet3": ("Sh", "SHEET", "#8a8f98", "#ffffff"),
})


def _parse_history_closes(payload: Any) -> list[float]:
    closes: list[float] = []
    for row in (payload or {}).get("data") or []:
        if isinstance(row, list) and len(row) > 3:
            value = _parse_number(row[3])
            if value:
                closes.append(value)
    return list(reversed(closes))


async def _fetch_history(slug: str) -> list[float]:
    """Last 30 daily closes for a TGJU slug, oldest first."""
    timeout = aiohttp.ClientTimeout(total=8, sock_connect=4, sock_read=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            f"https://api.tgju.org/v1/market/indicator/summary-table-data/{slug}",
            params={"lang": "fa", "order_dir": "desc", "start": 0, "length": 30},
        ) as response:
            response.raise_for_status()
            closes = _parse_history_closes(await response.json())
    if len(closes) < 3:
        raise RuntimeError(f"short history for {slug}")
    return closes


async def _history_for(key: str, view: dict[str, Any]) -> list[float]:
    if key == "TON":
        slug = "TONUSDT"
        now = time.monotonic()
        cached = _HISTORY_CACHE.get(slug)
        if cached and now - cached[0] < _TTL_SECONDS:
            points = list(cached[1])
        else:
            points = await _fetch_binance_klines_closes()
            _HISTORY_CACHE[slug] = (now, list(points))
        tgju = await _get_tgju_items()
        dollar_toman = float((tgju.get("price_dollar_rl") or {}).get("price_rial") or 0) / 10
        live = float(view["toman"]) / dollar_toman if dollar_toman else 0.0
        if live and points and points[-1] != live:
            points = [*points, live]
        return points
    if key in _TGJU_DEFS:
        slug = key
        live = float(view["usd"]) if view.get("usd") else float(view["rial"])
    elif key == "USDT":
        slug, live = "price_dollar_rl", float(view["toman"]) * 10
    elif key in _CRYPTO_HISTORY_SLUGS:
        slug = _CRYPTO_HISTORY_SLUGS[key]
        tgju = await _get_tgju_items()
        dollar_toman = float(tgju["price_dollar_rl"]["price_rial"]) / 10
        live = float(view["toman"]) / dollar_toman if dollar_toman else 0.0
    else:
        return []
    now = time.monotonic()
    cached = _HISTORY_CACHE.get(slug)
    if cached and now - cached[0] < _TTL_SECONDS:
        points = list(cached[1])
    else:
        points = await _fetch_history(slug)
        _HISTORY_CACHE[slug] = (now, list(points))
    if live and points and points[-1] != live:
        points = [*points, live]
    return points


def _emblem_for(key: str) -> tuple[str, str, str, str]:
    if key in _EMBLEMS:
        return _EMBLEMS[key]
    if key.startswith("price_"):
        code = key.removeprefix("price_").upper()
        return code, code, "#14b8a6", "#ffffff"
    return key, key, "#14b8a6", "#ffffff"


_FLAG_CODES: dict[str, str] = {
    "price_dollar_rl": "us", "price_eur": "eu", "price_aed": "ae", "price_gbp": "gb",
    "price_try": "tr", "price_chf": "ch", "price_cny": "cn", "price_jpy": "jp",
    "price_krw": "kr", "price_cad": "ca", "price_aud": "au", "price_nzd": "nz",
    "price_sgd": "sg", "price_inr": "in", "price_pkr": "pk", "price_iqd": "iq",
    "price_syp": "sy", "price_afn": "af", "price_dkk": "dk", "price_sek": "se",
    "price_nok": "no", "price_qar": "qa", "price_omr": "om", "price_kwd": "kw",
    "price_bhd": "bh", "price_myr": "my", "price_thb": "th", "price_hkd": "hk",
    "price_rub": "ru", "price_azn": "az", "price_amd": "am", "price_gel": "ge",
    "price_kzt": "kz", "price_sar": "sa",
}
_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_EMBLEM_FALLBACK_CHARS = set("฿₸Ξ₮✈◎✕")
_FONTS_DIR = Path(__file__).resolve().parents[2] / "assets" / "fonts"
_FONT_BOLD = _FONTS_DIR / "Vazirmatn-Bold.ttf"
_FONT_REGULAR = _FONTS_DIR / "Vazirmatn-Regular.ttf"
_FOOTER = "@leechermashkoukbot"


def _render_live_photo(key: str, view: dict[str, Any], history: list[float]) -> bytes:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    cache_key = f"{key}:{len(history)}:{history[-1] if history else 0}:{view.get('toman')}"
    now = time.monotonic()
    cached = _RENDER_CACHE.get(cache_key)
    if cached and now - cached[0] < _TTL_SECONDS:
        return cached[1]

    def font(size: int) -> Any:
        candidates = (_FONT_BOLD, _FONT_REGULAR, _FONT_PATH) if size >= 44 else (_FONT_REGULAR, _FONT_BOLD, _FONT_PATH)
        for path in candidates:
            try:
                return ImageFont.truetype(str(path), size, layout_engine=ImageFont.Layout.RAQM)
            except (OSError, ValueError):
                continue
        return ImageFont.load_default(size=size)

    width, height = 1600, 900
    symbol, code, accent, fg = _emblem_for(key)
    accent_rgb = tuple(int(accent[i:i + 2], 16) for i in (1, 3, 5))
    fg_rgb = tuple(int(fg[i:i + 2], 16) for i in (1, 3, 5))
    flag_code = _FLAG_CODES.get(key)
    flag_path = _BANNER.parent / "flags" / f"{flag_code}.png" if flag_code else None
    if flag_path is not None and flag_path.is_file():
        flag = Image.open(flag_path).convert("RGB")
        scale = max(width / flag.width, height / flag.height)
        flag = flag.resize((int(flag.width * scale) + 1, int(flag.height * scale) + 1), Image.LANCZOS)
        left = (flag.width - width) // 2
        top = (flag.height - height) // 2
        img = flag.crop((left, top, left + width, top + height)).filter(ImageFilter.GaussianBlur(16))
        dark = Image.new("RGBA", (width, height), (0, 0, 0, 46))
        img = Image.alpha_composite(img.convert("RGBA"), dark)
    else:
        img = Image.new("RGBA", (width, height))
        draw_bg = ImageDraw.Draw(img)
        for yy in range(height):
            t = yy / height
            col = tuple(int(accent_rgb[i] * (0.62 - 0.25 * t)) for i in range(3))
            draw_bg.line([(0, yy), (width, yy)], fill=col + (255,))

    card = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    cd = ImageDraw.Draw(card)
    cd.rounded_rectangle([70, 55, 1530, 795], radius=64, fill=(249, 250, 252, 242))
    img = Image.alpha_composite(img, card)
    draw = ImageDraw.Draw(img)

    # badge (top-left)
    cd2 = ImageDraw.Draw(img)
    cd2.rounded_rectangle([115, 102, 268, 178], radius=38, fill=(226, 230, 236, 255))
    cd2.text((191, 140), "IRT", font=font(42), fill=(96, 104, 118, 255), anchor="mm")

    # header: flag/emblem circle (right) + Persian name
    cx, cy, r = 1442, 140, 47
    if flag_path is not None and flag_path.is_file():
        flag = Image.open(flag_path).convert("RGB")
        scale = max(2 * r / flag.width, 2 * r / flag.height)
        flag = flag.resize((int(flag.width * scale) + 1, int(flag.height * scale) + 1), Image.LANCZOS)
        left = (flag.width - 2 * r) // 2
        top = (flag.height - 2 * r) // 2
        flag = flag.crop((left, top, left + 2 * r, top + 2 * r))
        mask = Image.new("L", (2 * r, 2 * r), 0)
        ImageDraw.Draw(mask).ellipse([0, 0, 2 * r, 2 * r], fill=255)
        img.paste(flag, (cx - r, cy - r), mask)
        draw = ImageDraw.Draw(img)
    else:
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=accent_rgb + (255,),
                     outline=tuple(int(v * 0.55) for v in accent_rgb) + (255,), width=3)
        if any(ch in _EMBLEM_FALLBACK_CHARS for ch in symbol):
            try:
                emblem_font = ImageFont.truetype(_FONT_PATH, 52, layout_engine=ImageFont.Layout.RAQM)
            except (OSError, ValueError):
                emblem_font = font(52)
        else:
            emblem_font = font(52)
        draw.text((cx, cy), symbol, font=emblem_font, fill=fg_rgb + (255,), anchor="mm")
    draw.text(
        (cx - r - 24, cy), str(view.get("name") or code), font=font(56),
        fill=(20, 28, 45, 255), anchor="rm", direction="rtl",
    )

    # price (huge, right-aligned, auto-fit) + تومان label to its left
    price_text = f"{float(view['toman']):,.0f}"
    price_right = 1442
    toman_font = font(62)
    toman_w = draw.textlength("تومان", font=toman_font, direction="rtl")
    max_price_w = price_right - 130 - toman_w - 26
    price_size = 148
    price_font = font(price_size)
    price_w = draw.textlength(price_text, font=price_font)
    while price_w > max_price_w and price_size > 40:
        price_size -= 8
        price_font = font(price_size)
        price_w = draw.textlength(price_text, font=price_font)
    draw.text((price_right, 302), price_text, font=price_font, fill=(16, 24, 40, 255), anchor="rm")
    draw.text((price_right - price_w - 26, 318), "تومان", font=toman_font, fill=(108, 116, 130, 255),
              anchor="rm", direction="rtl")

    # daily change from history (last two points) or the view's 24h change
    change = view.get("change24")
    if change is None and len(history) >= 2 and history[-2]:
        change = (history[-1] - history[-2]) / history[-2] * 100
    if change is not None:
        positive = change >= 0
        pill_bg = (226, 245, 233, 255) if positive else (253, 232, 232, 255)
        pill_fg = (23, 138, 76, 255) if positive else (198, 45, 55, 255)
        pill_text = f"{change:+.2f}%"
        pill_font = font(42)
        pill_w = draw.textlength(pill_text, font=pill_font) + 56
        pill_x1, pill_y0, pill_y1 = price_right, 382, 452
        draw.rounded_rectangle([pill_x1 - pill_w, pill_y0, pill_x1, pill_y1], radius=35, fill=pill_bg)
        draw.text((pill_x1 - pill_w // 2, (pill_y0 + pill_y1) // 2), pill_text,
                  font=pill_font, fill=pill_fg, anchor="mm")
        draw.ellipse([pill_x1 - pill_w - 92, pill_y0 + 8, pill_x1 - pill_w - 10, pill_y1 - 8],
                     outline=(198, 206, 216, 255), width=3)
        arrow_cx, arrow_cy = pill_x1 - pill_w - 51, (pill_y0 + pill_y1) // 2
        if positive:
            arrow_pts = [(arrow_cx, arrow_cy - 11), (arrow_cx + 13, arrow_cy + 9), (arrow_cx - 13, arrow_cy + 9)]
        else:
            arrow_pts = [(arrow_cx - 13, arrow_cy - 9), (arrow_cx + 13, arrow_cy - 9), (arrow_cx, arrow_cy + 11)]
        draw.polygon(arrow_pts, fill=pill_fg)

    # live sparkline with left axis labels (values shown in Toman)
    factor = 0.1 if key in _TGJU_DEFS else (float(view["toman"]) / history[-1] if history and history[-1] else 1.0)
    lo, hi = min(history), max(history)
    pad = (hi - lo) * 0.12 or hi * 0.01 or 1.0
    lo, hi = lo - pad, hi + pad
    axis_font = font(30)
    axis_labels = [f"{(lo + (hi - lo) * frac) * factor:,.0f}" for frac in (0.0, 0.5, 1.0)]
    label_w = max(draw.textlength(label, font=axis_font) for label in axis_labels)
    x0 = int(max(210, min(430, 96 + label_w)))
    x1 = 1465
    y0, y1 = 505, 735
    for frac, label in zip((0.0, 0.5, 1.0), axis_labels):
        yy = y1 - (y1 - y0) * frac
        draw.line([(x0, yy), (x1, yy)], fill=(214, 220, 228, 255), width=2)
        draw.text((x0 - 18, yy), label, font=axis_font, fill=(130, 138, 150, 255), anchor="rm")
    points = [
        (x0 + (x1 - x0) * i / (len(history) - 1), y1 - (y1 - y0) * (v - lo) / (hi - lo))
        for i, v in enumerate(history)
    ]
    trend_up = change >= 0 if change is not None else history[-1] >= history[0]
    line_color = (34, 160, 107) if trend_up else (229, 72, 77)
    area = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(area).polygon(points + [(points[-1][0], y1), (points[0][0], y1)], fill=line_color + (46,))
    img = Image.alpha_composite(img, area)
    draw = ImageDraw.Draw(img)
    draw.line(points, fill=line_color + (255,), width=6, joint="curve")
    lx, ly = points[-1]
    draw.ellipse([lx - 11, ly - 11, lx + 11, ly + 11], fill=line_color + (255,), outline=(255, 255, 255, 255), width=4)

    footer_font = font(40)
    draw.text((width // 2, 848), _FOOTER, font=footer_font, fill=(255, 255, 255, 255), anchor="mm")

    out = io.BytesIO()
    img.convert("RGB").save(out, format="JPEG", quality=90)
    data = out.getvalue()
    _RENDER_CACHE[cache_key] = (now, data)
    return data


def _banner_for(key: str) -> Path:
    specific = _BANNERS_DIR / f"{key}.jpg"
    return specific if specific.is_file() else _BANNER


async def _reply_price(message: Message, text: str, key: str, view: dict[str, Any] | None = None) -> None:
    keyboard = _refresh_keyboard(key)
    if view is not None and key != "all":
        try:
            history = await _history_for(key, view)
            if len(history) >= 3:
                data = await asyncio.to_thread(_render_live_photo, key, view, history)
                await message.reply_photo(
                    BufferedInputFile(data, filename="price.jpg"), caption=text, reply_markup=keyboard,
                )
                return
        except Exception as exc:  # noqa: BLE001 - fall back to the static banner
            log.warning("price_live_photo_failed", error=str(exc)[:200])
    banner = _banner_for(key)
    if banner.is_file():
        await message.reply_photo(FSInputFile(banner), caption=text, reply_markup=keyboard)
    else:
        await message.reply(text, reply_markup=keyboard)


def _refresh_keyboard(key: str = "all") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔄 به‌روزرسانی", callback_data=f"price:refresh:{key}"),
    ]])


def _record_sample(key: str, toman: float) -> None:
    now = time.monotonic()
    samples = [s for s in _samples.get(key, []) if now - s[0] <= 90_000]
    samples.append((now, float(toman)))
    _samples[key] = samples[-3600:]


def _hourly_change(key: str, current_toman: float) -> float | None:
    samples = _samples.get(key) or []
    if len(samples) < 2:
        return None
    now = time.monotonic()
    target = now - 3600
    ts, price = min(samples, key=lambda s: abs(s[0] - target))
    if price <= 0 or abs(ts - target) > 600:
        return None
    return (float(current_toman) - price) / price * 100


def _parse_klines_closes(payload: Any) -> list[float]:
    closes: list[float] = []
    for value in (payload or {}).get("c") or []:
        try:
            closes.append(float(value))
        except (TypeError, ValueError):
            continue
    return closes


async def _wallex_klines(symbol: str) -> list[float]:
    now_mono = time.monotonic()
    cached = _klines_cache.get(symbol)
    if cached and now_mono - cached[0] < _TTL_SECONDS:
        return list(cached[1])
    to_ts = int(time.time())
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            "https://api.wallex.ir/v1/klines",
            params={"symbol": f"{symbol}TMN", "resolution": "60", "from": to_ts - 25 * 3600, "to": to_ts},
        ) as response:
            response.raise_for_status()
            closes = _parse_klines_closes(await response.json())
    _klines_cache[symbol] = (now_mono, list(closes))
    return closes


async def _changes_for(key: str, view: dict[str, Any]) -> tuple[float | None, float | None]:
    """Return (24h %, 1h %) using the best source available for this item."""
    current = float(view["toman"])
    if view.get("source") == "با بازار":
        return view.get("change24"), _hourly_change(key, current)
    if key in _WALLEX_DEFS:
        change24 = view.get("change24")
        change1h = None
        try:
            closes = await _wallex_klines(key)
        except Exception as exc:  # noqa: BLE001
            log.warning("wallex_klines_failed", error=str(exc)[:200])
            closes = []
        if len(closes) >= 2 and closes[-2]:
            change1h = (closes[-1] - closes[-2]) / closes[-2] * 100
        if change24 is None and len(closes) >= 25 and closes[0]:
            change24 = (closes[-1] - closes[0]) / closes[0] * 100
        return change24, change1h
    change24 = None
    try:
        history = await _history_for(key, view)
        if len(history) >= 2 and history[-2]:
            change24 = (history[-1] - history[-2]) / history[-2] * 100
    except Exception as exc:  # noqa: BLE001
        log.warning("price_history_failed", error=str(exc)[:200])
    return change24, _hourly_change(key, current)


def _parse_steel_row(text: str, label: str) -> dict[str, Any] | None:
    idx = text.find(label)
    if idx < 0:
        return None
    raw_tokens = re.findall(r"[۰-۹0-9][۰-۹0-9,]*[۰-۹0-9]", text[idx + len(label): idx + len(label) + 300])
    tokens = [t for t in raw_tokens if "," in t or len(t.replace(",", "")) >= 4]
    if len(tokens) < 1:
        return None

    def num(token: str) -> float:
        return float(token.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")).replace(",", ""))

    price = num(tokens[0])
    return {
        "toman": price,
        "low_toman": num(tokens[1]) if len(tokens) > 1 else None,
        "high_toman": num(tokens[2]) if len(tokens) > 2 else None,
    }


async def _fetch_steel_items() -> dict[str, dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=20)
    items: dict[str, dict[str, Any]] = {}
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}) as session:
        async def fetch(key: str) -> None:
            url, label = _STEEL_PAGES[key]
            async with session.get(url) as response:
                response.raise_for_status()
                html = await response.text()
            text = re.sub(r"\s+", " ", unescape(_TAG_RE.sub(" ", html)))
            parsed = _parse_steel_row(text, label)
            if parsed:
                name, emoji, _aliases = _STEEL_DEFS[key]
                items[key] = {"name": name, "emoji": emoji, **parsed}

        await asyncio.gather(*(fetch(k) for k in _STEEL_PAGES), return_exceptions=True)
    if not items:
        raise RuntimeError("empty steel response")
    return items


async def _get_steel_items(*, force: bool = False) -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    if not force and _steel_cache["items"] and now - float(_steel_cache["at"]) < _TTL_SECONDS:
        return dict(_steel_cache["items"])
    items = await _fetch_steel_items()
    _steel_cache.update(at=now, items=items)
    return items


def _steel_view(key: str, steel: dict[str, Any]) -> dict[str, Any] | None:
    raw = steel.get(key)
    if not raw:
        return None
    return {
        "key": key,
        "name": raw["name"],
        "emoji": raw["emoji"],
        "toman": float(raw["toman"]),
        "rial": float(raw["toman"]) * 10,
        "high_toman": raw.get("high_toman"),
        "low_toman": raw.get("low_toman"),
        "change24": None,
        "date": "",
        "source": "الان‌چند",
        "unit": "هر کیلوگرم",
    }


def _parse_binance_ticker(payload: Any, dollar_toman: float) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or not dollar_toman:
        return None
    try:
        usd = float(payload["lastPrice"])
        change = float(payload.get("priceChangePercent") or 0)
        high = float(payload.get("highPrice") or 0)
        low = float(payload.get("lowPrice") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "name": "تن کوین",
        "price_toman": usd * dollar_toman,
        "change24": change,
        "high_toman": high * dollar_toman if high else None,
        "low_toman": low * dollar_toman if low else None,
        "source": "Binance",
    }


async def _fetch_binance_ton(
    tgju: dict[str, Any] | None = None, babazar: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """TON has no Wallex trades; take its USD price and convert at the free-market dollar rate."""
    if tgju is None or babazar is None:
        loaded_tgju, _wallex, loaded_babazar = await _load_sources()
        tgju = loaded_tgju if tgju is None else tgju
        babazar = loaded_babazar if babazar is None else babazar
    dollar_toman = _dollar_toman(tgju, babazar)
    if not dollar_toman:
        return None
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            "https://api.binance.com/api/v3/ticker/24hr", params={"symbol": "TONUSDT"},
        ) as response:
            response.raise_for_status()
            return _parse_binance_ticker(await response.json(), dollar_toman)


async def _fetch_binance_klines_closes(limit: int = 72) -> list[float]:
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            "https://api.binance.com/api/v3/klines",
            params={"symbol": "TONUSDT", "interval": "1h", "limit": limit},
        ) as response:
            response.raise_for_status()
            payload = await response.json()
    closes = [float(row[4]) for row in payload if isinstance(row, list) and len(row) > 4]
    if len(closes) < 3:
        raise RuntimeError("short Binance klines")
    return closes


async def _load_sources(*, force: bool = False) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Fetch TGJU, Wallex and BaBazar in parallel; a failed source yields {}."""
    global _sources_healthy
    results = await asyncio.gather(
        _get_tgju_items(force=force),
        _get_wallex_items(force=force),
        _get_babazar_items(force=force),
        return_exceptions=True,
    )
    sources: list[dict[str, Any]] = []
    _sources_healthy = True
    for name, result in zip(("tgju", "wallex", "babazar"), results):
        if isinstance(result, BaseException):
            log.warning("price_source_failed", source=name, error=str(result)[:200])
            sources.append({})
            _sources_healthy = False
        else:
            sources.append(result)
    return sources[0], sources[1], sources[2]


async def _resolve_view(key: str, *, force: bool = False) -> dict[str, Any] | None:
    view: dict[str, Any] | None = None
    if key in _STEEL_DEFS:
        view = _steel_view(key, await _get_steel_items(force=force))
    elif key in _TGJU_DEFS or key in _WALLEX_DEFS:
        tgju, wallex, babazar = await _load_sources(force=force)
        view = _item_view(key, tgju, wallex)
        if view is None and key == "TON":
            raw = await _fetch_binance_ton(tgju, babazar)
            if raw:
                view = _item_view(key, {}, {key: raw})
        if view is None:
            view = _babazar_view(key, babazar, _dollar_toman(tgju, babazar))
        if view is None and not _sources_healthy:
            raise RuntimeError("price sources unavailable")
    if view is not None:
        _record_sample(key, float(view["toman"]))
    return view


async def _main_views(*, force: bool = False) -> list[dict[str, Any]]:
    tgju, wallex, babazar = await _load_sources(force=force)
    by_key = {v["key"]: v for k in _MAIN_KEYS if (v := _item_view(k, tgju, wallex))}
    dollar = _dollar_toman(tgju, babazar)
    for key in _MAIN_KEYS:
        if key not in by_key and (view := _babazar_view(key, babazar, dollar)):
            by_key[key] = view
    if not by_key:
        raise RuntimeError("all price sources failed")
    return [by_key[k] for k in _MAIN_KEYS if k in by_key]


class _CurrencyWordFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return bool(
            message.text
            and (_match_key(message.text) or _match_amount(message.text) or _is_bare_price_request(message.text))
        )


@router.message(_CurrencyWordFilter())
async def currency_word(message: Message) -> None:
    amount_match = _match_amount(message.text or "")
    key = amount_match[1] if amount_match else _match_key(message.text or "")
    if key is None:
        if not _is_bare_price_request(message.text or ""):
            return
        try:
            views = await _main_views(force=True)
        except Exception as exc:  # noqa: BLE001 - user-facing failure, keep it short
            log.warning("price_fetch_failed", error=str(exc)[:200])
            await message.reply("⚠️ دریافت قیمت‌ها ناموفق بود؛ چند لحظه دیگر دوباره تلاش کن.")
            return
        await _reply_price(message, format_main_list(views), "all")
        return
    try:
        view = await _resolve_view(key, force=True)
    except Exception as exc:  # noqa: BLE001 - user-facing failure, keep it short
        log.warning("tgju_price_failed", error=str(exc)[:200])
        await message.reply("⚠️ دریافت قیمت ناموفق بود؛ چند لحظه دیگر دوباره تلاش کن.")
        return
    if view is None:
        await message.reply("⚠️ قیمت این مورد الان در دسترس نیست.")
        return
    change24, change1h = await _changes_for(key, view)
    if amount_match:
        text = format_amount_single(view, amount_match[0], change24, change1h)
    else:
        text = format_single(view, change24, change1h)
    await _reply_price(message, text, key, view)


@router.message(Command("price", "prices", "coin", "coins"))
async def price_command(message: Message, command: CommandObject) -> None:
    full_arg = (command.args or "").strip()
    arg = full_arg.split()[0] if full_arg else ""
    try:
        if arg:
            amount_match = _match_amount(full_arg)
            key = amount_match[1] if amount_match else _match_key(arg)
            if key is None:
                await message.reply("⚠️ این ارز پشتیبانی نمی‌شود.\nاسم فارسی ارز را بنویس؛ مثل «دلار» یا «یورو».")
                return
            view = await _resolve_view(key, force=True)
            if view is None:
                await message.reply("⚠️ قیمت این مورد الان در دسترس نیست.")
                return
            change24, change1h = await _changes_for(key, view)
            if amount_match:
                text = format_amount_single(view, amount_match[0], change24, change1h)
            else:
                text = format_single(view, change24, change1h)
            await _reply_price(message, text, key, view)
            return
        views = await _main_views(force=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("price_fetch_failed", error=str(exc)[:200])
        await message.reply("⚠️ دریافت قیمت‌ها ناموفق بود؛ چند لحظه دیگر دوباره تلاش کن.")
        return
    await _reply_price(message, format_main_list(views), "all")


@router.callback_query(F.data.startswith("price:refresh"))
async def price_refresh(query: CallbackQuery) -> None:
    await query.answer()
    key = (query.data or "").removeprefix("price:refresh").lstrip(":") or "all"
    try:
        if key == "all":
            text = format_main_list(await _main_views(force=True))
        else:
            view = await _resolve_view(key, force=True)
            if view is None:
                await query.answer("قیمت این مورد الان در دسترس نیست.", show_alert=True)
                return
            change24, change1h = await _changes_for(key, view)
            text = format_single(view, change24, change1h)
    except Exception as exc:  # noqa: BLE001
        log.warning("price_refresh_failed", error=str(exc)[:200])
        await query.answer("به‌روزرسانی قیمت‌ها ناموفق بود.", show_alert=True)
        return
    edit_media = getattr(query.message, "edit_media", None)
    edit_caption = getattr(query.message, "edit_caption", None)
    edit_text = getattr(query.message, "edit_text", None)
    live_photo: bytes | None = None
    if getattr(query.message, "photo", None) and callable(edit_media) and key != "all":
        try:
            history = await _history_for(key, view)  # type: ignore[possibly-undefined]
            if len(history) >= 3:
                live_photo = await asyncio.to_thread(_render_live_photo, key, view, history)
        except Exception as exc:  # noqa: BLE001
            log.warning("price_live_photo_failed", error=str(exc)[:200])
    if live_photo is not None and callable(edit_media):
        with suppress(TelegramBadRequest):
            await edit_media(
                InputMediaPhoto(media=BufferedInputFile(live_photo, filename="price.jpg"), caption=text),
                reply_markup=_refresh_keyboard(key),
            )
    elif getattr(query.message, "photo", None) and callable(edit_caption):
        with suppress(TelegramBadRequest):
            await edit_caption(text, reply_markup=_refresh_keyboard(key))
    elif callable(edit_text):
        with suppress(TelegramBadRequest):
            await edit_text(text, reply_markup=_refresh_keyboard(key))
