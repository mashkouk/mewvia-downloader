"""Iranian-market (Toman) price triggers and /price command (offline, fetchers mocked)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features import prices

TGJU_ROWS = {
    "price_dollar_rl": {"name": "دلار", "price_rial": 2895000, "high_rial": 2910000, "low_rial": 2889000, "date": "۱ دی"},
    "price_eur": {"name": "یورو", "price_rial": 3107000, "high_rial": 3121100, "low_rial": 3103900, "date": "۱ دی"},
    "geram18": {"name": "طلای 18 عیار / 750", "price_rial": 250369000, "date": "۱ دی"},
}
WALLEX_ROWS = {
    "BTC": {"name": "بیت‌کوین", "price_toman": 13735244273.0, "change24": 3.11, "high_toman": 14490000000.0, "low_toman": 13231000000.0},
}


def test_currency_word_matching() -> None:
    assert prices._match_key("دلار") == "price_dollar_rl"
    assert prices._match_key("قیمت دلار؟") == "price_dollar_rl"
    assert prices._match_key("یورو چنده") == "price_eur"
    assert prices._match_key("درهم") == "price_aed"
    assert prices._match_key("btc") == "BTC"
    assert prices._match_key("بیت کوین") == "BTC"
    assert prices._match_key("طلای ۱۸") == "geram18"
    assert prices._match_key("سکه") == "sekee"
    assert prices._match_key("سلام دنیا") is None
    assert prices._match_key("https://x.com/some/status/1") is None
    assert prices._match_key("/start") is None


def test_parse_tgju_rows() -> None:
    payload = {"data": [[
        '<a href="profile/price_dollar_rl">دلار</a>',
        '<span dir="ltr">2,895,000</span>',
        "۱ دی", "0", "-",
        '<span dir="ltr">2,910,000</span>',
        '<span dir="ltr">2,889,000</span>',
    ]]}
    items = prices._parse_tgju_rows(payload)

    assert items["price_dollar_rl"]["price_rial"] == 2895000
    assert items["price_dollar_rl"]["high_rial"] == 2910000
    assert items["price_dollar_rl"]["name"] == "دلار"


def test_format_single_tgju_in_toman() -> None:
    view = prices._item_view("price_dollar_rl", TGJU_ROWS, {})

    text = prices.format_single(view)

    assert "دلار" in text
    assert "۲۸۹٬۵۰۰ تومان" in text
    assert "۲٬۸۹۵٬۰۰۰ ریال" in text
    assert "TGJU" in text


@pytest.mark.asyncio
async def test_currency_word_handler_replies_with_toman_price(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(return_value=dict(TGJU_ROWS)))
    monkeypatch.setattr(prices, "_get_wallex_items", AsyncMock(return_value=dict(WALLEX_ROWS)))
    monkeypatch.setattr(prices, "_fetch_history", AsyncMock(return_value=[2800000.0, 2850000.0, 2895000.0]))
    message = SimpleNamespace(text="دلار", reply=AsyncMock(), reply_photo=AsyncMock())

    await prices.currency_word(message)

    text = message.reply_photo.await_args.kwargs["caption"]
    assert "۲۸۹٬۵۰۰ تومان" in text


@pytest.mark.asyncio
async def test_price_command_single_and_list(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(return_value=dict(TGJU_ROWS)))
    monkeypatch.setattr(prices, "_get_wallex_items", AsyncMock(return_value=dict(WALLEX_ROWS)))
    monkeypatch.setattr(prices, "_fetch_history", AsyncMock(return_value=[45000.0, 46000.0, 47169.0]))
    monkeypatch.setattr(prices, "_changes_for", AsyncMock(return_value=(3.11, 0.42)))

    single = SimpleNamespace(reply=AsyncMock(), reply_photo=AsyncMock())
    await prices.price_command(single, SimpleNamespace(args="btc"))
    assert "بیت‌کوین" in single.reply_photo.await_args.kwargs["caption"]
    assert "تغییر ۲۴ ساعته" in single.reply_photo.await_args.kwargs["caption"]
    assert "تغییر ساعتی" in single.reply_photo.await_args.kwargs["caption"]
    assert "تومان" in single.reply_photo.await_args.kwargs["caption"]

    listing = SimpleNamespace(reply=AsyncMock(), reply_photo=AsyncMock())
    await prices.price_command(listing, SimpleNamespace(args=""))
    text = listing.reply_photo.await_args.kwargs["caption"]
    assert "دلار" in text and "یورو" in text and "تومان" in text


@pytest.mark.asyncio
async def test_price_command_unknown_and_failure(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(return_value=dict(TGJU_ROWS)))
    unknown = SimpleNamespace(reply=AsyncMock())
    await prices.price_command(unknown, SimpleNamespace(args="xyz"))
    assert "پشتیبانی نمی‌شود" in unknown.reply.await_args.args[0]

    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(side_effect=RuntimeError("down")))
    failing = SimpleNamespace(reply=AsyncMock())
    await prices.price_command(failing, SimpleNamespace(args="دلار"))
    assert "ناموفق بود" in failing.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_price_refresh_edits_message(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(return_value=dict(TGJU_ROWS)))
    monkeypatch.setattr(prices, "_get_wallex_items", AsyncMock(return_value=dict(WALLEX_ROWS)))
    assert prices._BANNER.is_file()
    monkeypatch.setattr(prices, "_fetch_history", AsyncMock(return_value=[2800000.0, 2895000.0, 2900000.0]))
    monkeypatch.setattr(prices, "_changes_for", AsyncMock(return_value=(-0.2, 0.05)))
    edited = SimpleNamespace(
        photo=[object()], edit_caption=AsyncMock(), edit_text=AsyncMock(), edit_media=AsyncMock(),
    )
    query = SimpleNamespace(data="price:refresh:price_dollar_rl", answer=AsyncMock(), message=edited)

    await prices.price_refresh(query)

    edited.edit_media.assert_awaited_once()
    edited.edit_caption.assert_not_awaited()
    media = edited.edit_media.await_args.args[0]
    assert "تومان" in media.caption


def test_per_currency_banners_exist_with_generic_fallback() -> None:
    dollar = prices._banner_for("price_dollar_rl")
    assert dollar.name == "price_dollar_rl.jpg"
    assert dollar.is_file()
    assert prices._banner_for("BTC").name == "BTC.jpg"
    assert prices._banner_for("no-such-key").name == "price-banner.jpg"


def test_parse_history_closes_reverses_descending_rows() -> None:
    payload = {"data": [
        ["2,889,000", "2,889,000", "2,910,000", "2,895,000", "x", "0.2%", "2026/12/22", "1405/10/01"],
        ["2,880,000", "2,880,000", "2,913,000", "2,900,900", "x", "0.97%", "2026/12/21", "1405/09/30"],
    ]}
    assert prices._parse_history_closes(payload) == [2900900.0, 2895000.0]


@pytest.mark.asyncio
async def test_history_for_appends_live_point(monkeypatch) -> None:
    prices._HISTORY_CACHE.clear()
    monkeypatch.setattr(prices, "_fetch_history", AsyncMock(return_value=[100.0, 110.0]))
    view = {"toman": 12.0, "rial": 120.0}
    assert await prices._history_for("price_dollar_rl", view) == [100.0, 110.0, 120.0]
    assert await prices._history_for("price_dollar_rl", {"toman": 11.0, "rial": 110.0}) == [100.0, 110.0]


def test_render_live_photo_returns_jpeg() -> None:
    assert prices._FONT_BOLD.is_file() and prices._FONT_REGULAR.is_file()
    data = prices._render_live_photo(
        "price_dollar_rl", {"name": "دلار آمریکا", "toman": 289500.0}, [2800000.0, 2850000.0, 2895000.0],
    )
    assert data[:2] == b"\xff\xd8"
    assert len(data) > 5000


def test_format_single_shows_24h_before_hourly() -> None:
    view = prices._item_view("price_dollar_rl", TGJU_ROWS, {})
    text = prices.format_single(view, -0.2, 0.05)
    assert text.index("تغییر ۲۴ ساعته") < text.index("تغییر ساعتی")
    assert "-۰.۲۰" in text and "+۰.۰۵" in text
    assert "🟢 بیشترین امروز" in text and "🔴 کمترین امروز" in text


def test_hourly_change_from_samples() -> None:
    import time as _time

    now = _time.monotonic()
    prices._samples["price_dollar_rl"] = [(now - 3600, 100.0), (now, 110.0)]
    try:
        assert prices._hourly_change("price_dollar_rl", 110.0) == pytest.approx(10.0)
        assert prices._hourly_change("price_dollar_rl", 105.0) == pytest.approx(5.0)
        prices._samples["price_dollar_rl"] = [(now - 7200, 100.0), (now, 110.0)]
        assert prices._hourly_change("price_dollar_rl", 110.0) is None
    finally:
        prices._samples.pop("price_dollar_rl", None)


def test_parse_klines_closes() -> None:
    assert prices._parse_klines_closes({"c": ["100.5", "bad", "102"]}) == [100.5, 102.0]


def test_match_amount_parses_quantities() -> None:
    assert prices._match_amount("100 دلار") == (100.0, "price_dollar_rl")
    assert prices._match_amount("۵ طلا") == (5.0, "geram18")
    assert prices._match_amount("2.5 بیت کوین") == (2.5, "BTC")
    assert prices._match_amount("۱۰۰۰ یورو چنده") == (1000.0, "price_eur")
    assert prices._match_amount("دلار ۱۰۰") == (100.0, "price_dollar_rl")
    assert prices._match_amount("دلار") is None
    assert prices._match_amount("100") is None
    assert prices._match_amount("0 دلار") is None


def test_format_amount_single_calculates_total() -> None:
    view = prices._item_view("price_dollar_rl", TGJU_ROWS, {})
    text = prices.format_amount_single(view, 100.0, -0.2, None)

    assert "۲۸٬۹۵۰٬۰۰۰ تومان" in text
    assert "۲۸۹٬۵۰۰٬۰۰۰ ریال" in text
    assert "🧮" in text


@pytest.mark.asyncio
async def test_amount_word_handler_replies_with_total(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(return_value=dict(TGJU_ROWS)))
    monkeypatch.setattr(prices, "_fetch_history", AsyncMock(return_value=[2800000.0, 2850000.0, 2895000.0]))
    message = SimpleNamespace(text="100 دلار", reply=AsyncMock(), reply_photo=AsyncMock())

    await prices.currency_word(message)

    caption = message.reply_photo.await_args.kwargs["caption"]
    assert "۲۸٬۹۵۰٬۰۰۰ تومان" in caption


def test_render_usdt_photo_uses_fallback_glyph_font() -> None:
    assert "₮" in prices._EMBLEM_FALLBACK_CHARS
    data = prices._render_live_photo("USDT", {"name": "تتر", "toman": 291200.0}, [280000.0, 285000.0, 291200.0])
    assert data[:2] == b"\xff\xd8"


def test_commodity_word_matching() -> None:
    assert prices._match_key("نفت") == "energy-brent-oil"
    assert prices._match_key("مس") == "basemetal-london-copper"
    assert prices._match_key("آهن") == "steel_rebar12"
    assert prices._match_key("میلگرد") == "steel_rebar12"
    assert prices._match_key("انس طلا") == "ons"
    assert prices._match_key("نقره") == "silver_999"


def test_global_item_view_converts_usd_to_toman() -> None:
    tgju = {
        "price_dollar_rl": {"name": "دلار", "price_rial": 2895000},
        "energy-brent-oil": {"name": "نفت برنت", "price_rial": 90.729, "high_rial": 93.0, "low_rial": 89.0, "date": "۱ دی"},
    }
    view = prices._item_view("energy-brent-oil", tgju, {})
    assert view["usd"] == pytest.approx(90.729)
    assert view["toman"] == pytest.approx(90.729 * 289500)
    text = prices.format_single(view)
    assert "قیمت دلاری" in text and "هر بشکه" in text


def test_parse_steel_row() -> None:
    text = "میلگرد ۱۲ ۱۱۰,۸۲۰ ۰.۰۰٪ ۱۰۶,۳۶۰ ۱۳۵,۹۵۰ ۱,۱۸۲,۴۴۹"
    parsed = prices._parse_steel_row(text, "میلگرد ۱۲")
    assert parsed["toman"] == 110820
    assert parsed["low_toman"] == 106360
    assert parsed["high_toman"] == 135950


def test_gram_alias_matches_ton() -> None:
    assert prices._match_key("گرام") == "TON"
    assert prices._match_key("ارز تون") == "TON"
    assert prices._match_amount("100 گرام") == (100.0, "TON")


def test_parse_binance_ticker_converts_to_toman() -> None:
    raw = prices._parse_binance_ticker(
        {"lastPrice": "1.6", "priceChangePercent": "-0.187", "highPrice": "1.614", "lowPrice": "1.585"},
        289500.0,
    )
    assert raw["price_toman"] == pytest.approx(463200.0)
    assert raw["change24"] == pytest.approx(-0.187)
    assert raw["source"] == "Binance"


@pytest.mark.asyncio
async def test_ton_resolves_via_binance_fallback(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_wallex_items", AsyncMock(return_value={}))
    monkeypatch.setattr(prices, "_fetch_binance_ton", AsyncMock(return_value={
        "name": "تن کوین", "price_toman": 463200.0, "change24": -0.187,
        "high_toman": 467000.0, "low_toman": 458000.0, "source": "Binance",
    }))
    view = await prices._resolve_view("TON")
    assert view is not None
    assert view["toman"] == pytest.approx(463200.0)
    assert view["source"] == "Binance"


@pytest.mark.asyncio
async def test_ton_history_uses_binance_klines(monkeypatch) -> None:
    prices._HISTORY_CACHE.pop("TONUSDT", None)
    monkeypatch.setattr(prices, "_fetch_binance_klines_closes", AsyncMock(return_value=[1.5, 1.55, 1.6]))
    monkeypatch.setattr(prices, "_get_tgju_items", AsyncMock(return_value={
        "price_dollar_rl": {"price_rial": 2895000},
    }))
    points = await prices._history_for("TON", {"toman": 463200.0})
    assert points == [1.5, 1.55, 1.6]
