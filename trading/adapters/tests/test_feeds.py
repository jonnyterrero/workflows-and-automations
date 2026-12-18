"""Mocked live public feed fetchers + graceful fallback."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
import respx
from trading_core.models import AssetClass

from trading_adapters.feeds import (
    COINBASE_PUBLIC_TICKER,
    OKX_PUBLIC_TICKER,
    POLYMARKET_GAMMA_MARKETS,
    LiveMarketFeeds,
)
from trading_adapters.paper import PaperAdapter


@pytest.mark.asyncio
async def test_feeds_disabled_returns_none() -> None:
    feeds = LiveMarketFeeds(enabled=False)
    assert await feeds.get_crypto_quote("BTC-USD") is None
    assert await feeds.get_equity_quote("VOO") is None
    assert await feeds.get_kalshi_markets() == []
    assert await feeds.get_polymarket_markets() == []
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_okx_crypto_ticker_success() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    respx.get(OKX_PUBLIC_TICKER).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "0",
                "data": [
                    {
                        "instId": "BTC-USDT",
                        "last": "97000.1",
                        "bidPx": "96990",
                        "askPx": "97010",
                        "vol24h": "1000",
                    }
                ],
            },
        )
    )
    quote = await feeds.get_crypto_quote("BTC-USD")
    assert quote is not None
    assert quote.last == Decimal("97000.1")
    assert quote.asset_class == AssetClass.CRYPTO
    assert feeds.health["okx"].ok is True
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_okx_failure_falls_back_to_coinbase() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    respx.get(OKX_PUBLIC_TICKER).mock(return_value=httpx.Response(500))
    respx.get(COINBASE_PUBLIC_TICKER.format(product="ETH-USD")).mock(
        return_value=httpx.Response(
            200,
            json={"bid": "3500", "ask": "3502", "price": "3501"},
        )
    )
    quote = await feeds.get_crypto_quote("ETH-USD")
    assert quote is not None
    assert quote.last == Decimal("3501")
    assert feeds.health["coinbase"].ok is True
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_equity_stooq_and_network_error_fallback() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    csv = "Symbol,Date,Time,Open,High,Low,Close,Volume\nvoo.us,2026-03-18,22:00:00,500,510,499,505.25,12345\n"
    respx.get(url__regex=r"https://stooq\.com/.*").mock(
        return_value=httpx.Response(200, text=csv)
    )
    quote = await feeds.get_equity_quote("VOO")
    assert quote is not None
    assert quote.last == Decimal("505.25")
    assert feeds.health["equity"].ok is True

    # Timeout / error → None (PaperAdapter falls back to simulated)
    respx.get(url__regex=r"https://stooq\.com/.*").mock(
        side_effect=httpx.ConnectTimeout("boom")
    )
    respx.get(url__regex=r"https://query1\.finance\.yahoo\.com/.*").mock(
        side_effect=httpx.ConnectTimeout("boom")
    )
    assert await feeds.get_equity_quote("QQQM") is None
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_polymarket_gamma_read_only() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    respx.get(POLYMARKET_GAMMA_MARKETS).mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "slug": "demo-market",
                    "outcomePrices": '["0.42","0.58"]',
                }
            ],
        )
    )
    markets = await feeds.get_polymarket_markets(limit=5)
    assert len(markets) == 1
    quote = await feeds.get_polymarket_quote("demo-market")
    assert quote is not None
    assert quote.last == Decimal("0.42")
    assert quote.asset_class == AssetClass.BINARY_EVENT
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_paper_adapter_uses_live_then_falls_back() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    respx.get(OKX_PUBLIC_TICKER).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "0",
                "data": [
                    {
                        "instId": "BTC-USDT",
                        "last": "100000",
                        "bidPx": "99990",
                        "askPx": "100010",
                    }
                ],
            },
        )
    )
    adapter = PaperAdapter(feeds=feeds)
    live = await adapter.get_quote("BTC-USD")
    assert live.last == Decimal("100000")
    assert adapter.live_quote_hits == 1

    # Force feed failure → simulated cache/default
    respx.get(OKX_PUBLIC_TICKER).mock(side_effect=httpx.ReadTimeout("t"))
    respx.get(COINBASE_PUBLIC_TICKER.format(product="BTC-USD")).mock(
        side_effect=httpx.ReadTimeout("t")
    )
    # Clear cached live quote to force fallback path after miss
    adapter._quotes.pop("BTC-USD", None)
    # Re-seed simulated default
    adapter.set_quote(PaperAdapter._default_quotes()["BTC-USD"])
    fallback = await adapter.get_quote("BTC-USD")
    assert fallback.last is not None
    assert adapter.live_quote_fallbacks >= 1
    await adapter.aclose()
