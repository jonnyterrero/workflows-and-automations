"""Intel Engine: Gamma + Kalshi parsing, deltas, Trade Helpers, /intel API."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from trading_core.ledger import Ledger
from trading_core.models import ExecutionMode

from trading_worker.api import create_app
from trading_worker.intel import (
    KALSHI_EVENTS_URL,
    KALSHI_PUBLIC_URL,
    POLYMARKET_GAMMA_URL,
    IntelEngine,
    apply_probability_deltas,
    classify_category,
    generate_trade_helpers,
    is_kalshi_combo_market,
    is_tradable_binary_price,
    parse_kalshi_market,
    parse_polymarket_market,
)
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_kalshi import Stage0KalshiStrategy
from trading_worker.strategies.stage0_polymarket_us import Stage0PolymarketUSStrategy

SAMPLE_POLYMARKET = [
    {
        "id": "pm-1",
        "slug": "fed-rate-cut-march",
        "question": "Will the Fed cut rates in March?",
        "outcomePrices": '["0.42","0.58"]',
        "bestBid": "0.41",
        "bestAsk": "0.43",
        "volume24hr": "250000",
        "liquidity": "80000",
    },
    {
        "id": "pm-2",
        "slug": "btc-100k",
        "question": "Will Bitcoin hit $100k this year?",
        "outcomePrices": ["0.55", "0.45"],
        "volume24hr": "120000",
        "liquidity": "40000",
    },
]

SAMPLE_KALSHI = {
    "markets": [
        {
            "ticker": "KXETHD-25MAR",
            "event_ticker": "KXETHD",
            "title": "ETH above $4000?",
            "yes_bid": 38,
            "yes_ask": 40,
            "last_price": 39,
            "volume_24h": 5000,
            "open_interest": 12000,
            "status": "open",
        },
        {
            "ticker": "KXFED-25APR",
            "event_ticker": "KXFED",
            "title": "Fed funds rate decision",
            "yes_bid": 0.22,
            "yes_ask": 0.24,
            "volume": 9000,
            "open_interest": 20000,
            "status": "open",
        },
    ]
}


def test_classify_category() -> None:
    assert classify_category("Will the Fed cut rates?") == "macro"
    assert classify_category("Bitcoin above 100k") == "crypto"
    assert classify_category("Who wins the Super Bowl") == "sports"
    assert classify_category("Senate majority") == "politics"
    assert classify_category("Random novelty market") == "other"


def test_parse_polymarket_and_kalshi() -> None:
    now = datetime.now(UTC)
    pm = parse_polymarket_market(SAMPLE_POLYMARKET[0], captured_at=now)
    assert pm is not None
    assert pm.venue == "polymarket"
    assert pm.slug == "fed-rate-cut-march"
    assert pm.category == "macro"
    assert pm.yes_price == Decimal("0.42")
    assert pm.spread == Decimal("0.02")
    assert pm.volume_24h == Decimal("250000")

    kx = parse_kalshi_market(SAMPLE_KALSHI["markets"][0], captured_at=now)
    assert kx is not None
    assert kx.venue == "kalshi"
    assert kx.ticker == "KXETHD-25MAR"
    assert kx.category == "crypto"
    assert kx.yes_price == Decimal("0.39")
    assert kx.spread == Decimal("0.02")


def test_deltas_and_trade_helpers() -> None:
    now = datetime.now(UTC)
    rows = [
        parse_polymarket_market(SAMPLE_POLYMARKET[0], captured_at=now),
        parse_kalshi_market(SAMPLE_KALSHI["markets"][0], captured_at=now),
    ]
    assert all(r is not None for r in rows)
    records = [r for r in rows if r is not None]
    apply_probability_deltas(
        records,
        {("polymarket", "pm-1"): Decimal("0.30"), ("kalshi", "KXETHD-25MAR"): Decimal("0.50")},
    )
    assert records[0].delta_prob == Decimal("0.12")
    assert records[1].delta_prob == Decimal("-0.11")

    signals = generate_trade_helpers(records)
    assert len(signals) >= 1
    assert signals[0].venue in ("polymarket", "kalshi")
    assert signals[0].suggested_side in ("yes", "no")
    assert "Paper" in signals[0].risk_note or "paper" in signals[0].risk_note.lower()


def _mock_kalshi_http() -> None:
    """Events endpoint preferred; /markets used as fallback / supplement."""
    respx.get(KALSHI_EVENTS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "events": [
                    {
                        "title": "ETH above $4000?",
                        "markets": SAMPLE_KALSHI["markets"],
                    }
                ]
            },
        )
    )
    respx.get(KALSHI_PUBLIC_URL).mock(return_value=httpx.Response(200, json=SAMPLE_KALSHI))


@respx.mock
@pytest.mark.asyncio
async def test_intel_engine_refresh_mocked_http() -> None:
    respx.get(POLYMARKET_GAMMA_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_POLYMARKET)
    )
    _mock_kalshi_http()

    engine = IntelEngine(enabled=True, timeout_seconds=2.0)
    result = await engine.refresh()
    await engine.aclose()

    assert result.polymarket_count == 2
    assert result.kalshi_count == 2
    assert len(result.snapshots) == 4
    assert not result.errors
    assert result.liquid_symbols("polymarket")
    assert result.liquid_symbols("kalshi")


@respx.mock
@pytest.mark.asyncio
async def test_intel_engine_graceful_timeout() -> None:
    respx.get(POLYMARKET_GAMMA_URL).mock(side_effect=httpx.TimeoutException("boom"))
    _mock_kalshi_http()

    engine = IntelEngine(enabled=True, timeout_seconds=1.0)
    result = await engine.refresh()
    await engine.aclose()

    assert result.polymarket_count == 0
    assert result.kalshi_count == 2
    assert any("polymarket" in e for e in result.errors)


@pytest.mark.asyncio
async def test_ledger_intel_snapshots_and_deltas(tmp_path) -> None:
    led = Ledger(f"sqlite+aiosqlite:///{tmp_path / 'intel.db'}")
    await led.create_tables()
    now = datetime.now(UTC)
    batch1 = "batch-1"
    await led.save_intel_snapshots(
        batch1,
        [
            {
                "venue": "polymarket",
                "market_id": "pm-1",
                "slug": "fed-rate-cut-march",
                "ticker": None,
                "question": "Will the Fed cut rates in March?",
                "category": "macro",
                "yes_price": "0.40",
                "no_price": "0.60",
                "spread": "0.02",
                "volume_24h": "10000",
                "liquidity": "20000",
                "delta_prob": None,
                "captured_at": now,
            }
        ],
    )
    prior = await led.get_latest_intel_yes_prices()
    assert prior[("polymarket", "pm-1")] == Decimal("0.40")

    batch2 = "batch-2"
    await led.save_intel_snapshots(
        batch2,
        [
            {
                "venue": "polymarket",
                "market_id": "pm-1",
                "slug": "fed-rate-cut-march",
                "ticker": None,
                "question": "Will the Fed cut rates in March?",
                "category": "macro",
                "yes_price": "0.48",
                "no_price": "0.52",
                "spread": "0.02",
                "volume_24h": "12000",
                "liquidity": "25000",
                "delta_prob": "0.08",
                "captured_at": now,
            }
        ],
    )
    latest = await led.list_latest_intel_snapshots()
    assert len(latest) == 1
    assert latest[0]["batch_id"] == batch2
    assert Decimal(latest[0]["yes_price"]) == Decimal("0.48")
    movers = await led.list_intel_movers()
    assert Decimal(movers[0]["delta_prob"]) == Decimal("0.08")
    await led.dispose()


@pytest.mark.asyncio
async def test_strategy_live_market_selection(monkeypatch) -> None:
    monkeypatch.setenv("LIVE_FEEDS_ENABLED", "true")
    pm = Stage0PolymarketUSStrategy(mode=ExecutionMode.PAPER)
    kx = Stage0KalshiStrategy(mode=ExecutionMode.PAPER)
    pm.apply_live_intel(["fed-rate-cut-march", "btc-100k"])
    kx.apply_live_intel(["KXETHD-25MAR"])
    assert pm._resolve_candidates(adapter=None) == ["fed-rate-cut-march", "btc-100k"]  # type: ignore[arg-type]
    assert kx._resolve_candidates(adapter=None) == ["KXETHD-25MAR"]  # type: ignore[arg-type]

    monkeypatch.setenv("LIVE_FEEDS_ENABLED", "false")
    assert pm._resolve_candidates(adapter=None) == ["PMUS-DEMO"]  # type: ignore[arg-type]
    assert kx._resolve_candidates(adapter=None) == ["KXETHD-DEMO"]  # type: ignore[arg-type]


def test_parse_kalshi_dollars_and_filter_combos() -> None:
    now = datetime.now(UTC)
    dollars = parse_kalshi_market(
        {
            "ticker": "KXBTCD-26APR",
            "event_ticker": "KXBTCD",
            "title": "BTC above 100k?",
            "yes_bid_dollars": "0.4500",
            "yes_ask_dollars": "0.4700",
            "last_price_dollars": "0.4600",
            "volume_24h": 8000,
            "open_interest": 15000,
            "status": "open",
        },
        captured_at=now,
    )
    assert dollars is not None
    assert dollars.yes_price == Decimal("0.46")
    assert dollars.spread == Decimal("0.02")

    combo = {
        "ticker": "KXMVE-FOO-1",
        "event_ticker": "KXMVE-FOO",
        "mve_collection_ticker": "KXMVECOL",
        "title": "combo",
        "yes_bid_dollars": "0.10",
        "yes_ask_dollars": "0.20",
        "last_price_dollars": "0.15",
    }
    assert is_kalshi_combo_market(combo) is True
    assert parse_kalshi_market(combo, captured_at=now) is None

    zeroed = parse_kalshi_market(
        {
            "ticker": "KXZERO-1",
            "event_ticker": "KXZERO",
            "title": "zero book",
            "yes_bid_dollars": "0",
            "yes_ask_dollars": "0",
            "last_price_dollars": "0",
        },
        captured_at=now,
    )
    assert zeroed is None


def test_parse_polymarket_skips_extreme_binary_prices() -> None:
    now = datetime.now(UTC)
    assert is_tradable_binary_price(Decimal("0.0045")) is False
    assert is_tradable_binary_price(Decimal("0.995")) is False
    assert is_tradable_binary_price(Decimal("0.42")) is True

    extreme = parse_polymarket_market(
        {
            "id": "666861",
            "slug": "near-zero-tail",
            "question": "Will something extremely unlikely happen?",
            "outcomePrices": '["0.0045","0.9955"]',
            "bestBid": "0.004",
            "bestAsk": "0.005",
            "volume24hr": "1000",
            "liquidity": "500",
        },
        captured_at=now,
    )
    assert extreme is None

    rich = parse_polymarket_market(
        {
            "id": "999",
            "slug": "near-certain",
            "question": "Will the sun rise?",
            "outcomePrices": '["0.995","0.005"]',
            "volume24hr": "1000",
            "liquidity": "500",
        },
        captured_at=now,
    )
    assert rich is None


@respx.mock
@pytest.mark.asyncio
async def test_intel_endpoint(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LIVE_FEEDS_ENABLED", "true")
    monkeypatch.setenv("EXECUTION_MODE", "paper")
    respx.get(POLYMARKET_GAMMA_URL).mock(
        return_value=httpx.Response(200, json=SAMPLE_POLYMARKET)
    )
    _mock_kalshi_http()

    led = Ledger(f"sqlite+aiosqlite:///{tmp_path / 'api-intel.db'}")
    state = WorkerState()
    worker = AutonomousWorker(
        ledger=led,
        state=state,
        strategies=[
            Stage0KalshiStrategy(mode=ExecutionMode.PAPER),
            Stage0PolymarketUSStrategy(mode=ExecutionMode.PAPER),
        ],
        intel=IntelEngine(enabled=True),
    )
    await worker.setup()
    await worker.refresh_intel()

    app = create_app(state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/intel")
        assert resp.status_code == 200
        body = resp.json()
        assert body["enabled"] is True
        assert len(body["snapshots"]) >= 2
        assert len(body["polymarket"]) >= 1
        assert len(body["kalshi"]) >= 1
        assert isinstance(body["signals"], list)
        dash = await client.get("/")
        assert dash.status_code == 200
        assert "Live Prediction Intel" in dash.text

    await worker.intel.aclose()
    await led.dispose()
