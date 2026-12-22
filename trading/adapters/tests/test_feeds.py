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
    is_crypto_feed_symbol,
    looks_like_prediction_market,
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


def test_event_slugs_are_not_crypto_feed_symbols() -> None:
    assert is_crypto_feed_symbol("BTC-USD") is True
    assert is_crypto_feed_symbol("ETH-USDT") is True
    assert is_crypto_feed_symbol("SOL") is True
    slug = "WILL-CHINA-INVADE-TAIWAN-BEFORE-2027"
    assert is_crypto_feed_symbol(slug) is False
    assert is_crypto_feed_symbol(f"{slug}-USDT") is False
    assert looks_like_prediction_market(slug) is True
    assert looks_like_prediction_market("KXETHD-25MAR") is True
    assert looks_like_prediction_market("BTC-USD") is False


@pytest.mark.asyncio
@respx.mock
async def test_get_crypto_quote_skips_prediction_market_slugs() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    # If the guard fails, these would fire and the test would see OKX traffic.
    okx_route = respx.get(OKX_PUBLIC_TICKER).mock(
        return_value=httpx.Response(
            200,
            json={
                "code": "0",
                "data": [
                    {
                        "instId": "WILL-CHINA-INVADE-TAIWAN-BEFORE-2027-USDT",
                        "last": "1",
                        "bidPx": "1",
                        "askPx": "1",
                    }
                ],
            },
        )
    )
    cb_route = respx.get(url__regex=r"https://api\.exchange\.coinbase\.com/.*").mock(
        return_value=httpx.Response(200, json={"bid": "1", "ask": "1", "price": "1"})
    )
    respx.get(POLYMARKET_GAMMA_MARKETS).mock(
        return_value=httpx.Response(
            200,
            json=[{"slug": "will-china-invade-taiwan-before-2027", "outcomePrices": '["0.22","0.78"]'}],
        )
    )
    slug = "will-china-invade-taiwan-before-2027"
    assert await feeds.get_crypto_quote(slug) is None
    assert await feeds.get_crypto_quote(f"{slug}-USDT") is None
    assert okx_route.call_count == 0
    assert cb_route.call_count == 0
    # get_quote should route to Polymarket, never crypto.
    quote = await feeds.get_quote(slug)
    assert quote is not None
    assert quote.asset_class == AssetClass.BINARY_EVENT
    assert okx_route.call_count == 0
    assert cb_route.call_count == 0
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
async def test_equity_yahoo_default_skips_stooq(monkeypatch) -> None:
    """Stooq is opt-in; default path goes straight to Yahoo to avoid 404 spam."""
    monkeypatch.delenv("STOOQ_ENABLED", raising=False)
    feeds = LiveMarketFeeds(enabled=True)
    stooq = respx.get(url__regex=r"https://stooq\.com/.*").mock(
        return_value=httpx.Response(404)
    )
    respx.get(url__regex=r"https://query1\.finance\.yahoo\.com/.*").mock(
        return_value=httpx.Response(
            200,
            json={
                "chart": {
                    "result": [
                        {
                            "meta": {"regularMarketPrice": 505.25},
                            "indicators": {"quote": [{"close": [505.25]}]},
                        }
                    ]
                }
            },
        )
    )
    quote = await feeds.get_equity_quote("VOO")
    assert quote is not None
    assert quote.last == Decimal("505.25")
    assert stooq.call_count == 0
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_equity_stooq_opt_in(monkeypatch) -> None:
    monkeypatch.setenv("STOOQ_ENABLED", "true")
    feeds = LiveMarketFeeds(enabled=True)
    csv = "Symbol,Date,Time,Open,High,Low,Close,Volume\nvoo.us,2026-03-18,22:00:00,500,510,499,505.25,12345\n"
    respx.get(url__regex=r"https://stooq\.com/.*").mock(
        return_value=httpx.Response(200, text=csv)
    )
    quote = await feeds.get_equity_quote("VOO")
    assert quote is not None
    assert quote.last == Decimal("505.25")
    assert feeds.health["equity"].ok is True
    await feeds.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_polymarket_quote_preserves_lowercase_slug() -> None:
    feeds = LiveMarketFeeds(enabled=True)
    slug = "will-john-mcentee-win-the-2028-republican-presidential-nomination"
    route = respx.get(POLYMARKET_GAMMA_MARKETS).mock(
        return_value=httpx.Response(
            200,
            json=[{"slug": slug, "outcomePrices": '["0.42","0.58"]'}],
        )
    )
    quote = await feeds.get_quote(slug, asset_hint="binary_event")
    assert quote is not None
    assert quote.last == Decimal("0.42")
    assert quote.symbol == slug
    # Lookup must use original lowercase slug, not UPPERCASE.
    assert route.calls
    req = route.calls.last.request
    assert f"slug={slug}" in str(req.url) or slug in str(req.url)
    assert slug.upper() not in str(req.url).replace("%2D", "-")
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
