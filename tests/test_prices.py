"""Crypto price command formatting and handlers (offline, network mocked)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.features import prices

ROWS = [
    {"symbol": "BTC", "price": 47169.57, "change24": 3.948, "high24": 49588.0, "low24": 44952.53},
    {"symbol": "TON", "price": 5.4321, "change24": -1.25, "high24": 5.6, "low24": 5.3},
    {"symbol": "DOGE", "price": 0.32124, "change24": 0.5, "high24": 0.34, "low24": 0.31},
]


def test_format_price_precision() -> None:
    assert prices._fmt_price(47169.57) == "47,169.57"
    assert prices._fmt_price(5.4321) == "5.4321"
    assert prices._fmt_price(0.32124) == "0.3212"
    assert prices._fmt_price(1.5) == "1.50"


def test_format_prices_lists_symbols_changes_and_source() -> None:
    text = prices.format_prices(ROWS, now=datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc))

    assert "قیمت ارزها" in text
    assert "<code>BTC</code>" in text and "$47,169.57" in text
    assert "▲ <code>+3.95%</code>" in text
    assert "▼ <code>-1.25%</code>" in text
    assert "10:30:00" in text and "Binance" in text
    assert "دانلود با" not in text


@pytest.mark.asyncio
async def test_price_command_single_symbol_detail(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tickers", AsyncMock(return_value=list(ROWS)))
    message = SimpleNamespace(reply=AsyncMock())

    await prices.price_command(message, SimpleNamespace(args="btc"))

    text = message.reply.await_args.args[0]
    assert "BTC/USDT" in text
    assert "$47,169.57" in text
    assert "بیشترین ۲۴ ساعت" in text


@pytest.mark.asyncio
async def test_price_command_unknown_symbol_lists_supported(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tickers", AsyncMock(return_value=list(ROWS)))
    message = SimpleNamespace(reply=AsyncMock())

    await prices.price_command(message, SimpleNamespace(args="XXX"))

    text = message.reply.await_args.args[0]
    assert "پشتیبانی نمی‌شود" in text
    assert "BTC" in text


@pytest.mark.asyncio
async def test_price_command_fetch_failure_is_friendly(monkeypatch) -> None:
    monkeypatch.setattr(prices, "_get_tickers", AsyncMock(side_effect=RuntimeError("down")))
    message = SimpleNamespace(reply=AsyncMock())

    await prices.price_command(message, SimpleNamespace(args=""))

    assert "ناموفق بود" in message.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_price_refresh_edits_message(monkeypatch) -> None:
    get_tickers = AsyncMock(return_value=list(ROWS))
    monkeypatch.setattr(prices, "_get_tickers", get_tickers)
    edited = SimpleNamespace(edit_text=AsyncMock())
    query = SimpleNamespace(data="price:refresh", answer=AsyncMock(), message=edited)

    await prices.price_refresh(query)

    get_tickers.assert_awaited_once_with(force=True)
    edited.edit_text.assert_awaited_once()
    assert "قیمت ارزها" in edited.edit_text.await_args.args[0]
