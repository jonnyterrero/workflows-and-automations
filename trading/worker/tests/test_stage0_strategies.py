"""Stage 0 Kalshi + OKX + Polymarket US + Public rebalance strategy unit tests."""

from __future__ import annotations

from collections import deque
from decimal import Decimal

import pytest
from trading_adapters.paper import PaperAdapter
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderSide,
    Venue,
    VenueQuote,
)
from trading_core.risk import SimplePortfolio

from trading_worker.strategies.stage0_kalshi import Stage0KalshiStrategy, evaluate_binary_edge
from trading_worker.strategies.stage0_okx_crypto import Stage0OkxCryptoStrategy, momentum_edge_pct
from trading_worker.strategies.stage0_polymarket_us import (
    Stage0PolymarketUSStrategy,
    evaluate_cross_venue_edge,
)
from trading_worker.strategies.stage0_polymarket_us import evaluate_binary_edge as evaluate_pm_edge
from trading_worker.strategies.stage0_public_rebalance import (
    Stage0PublicRebalanceStrategy,
    allocation_drift_pct,
)


def test_evaluate_binary_edge_passes_wide_misprice() -> None:
    result = evaluate_binary_edge(
        mid=Decimal("0.30"),
        spread=Decimal("0.02"),
        fee_bps=Decimal(7),
        min_edge_pct=Decimal(2),
    )
    assert result["passes"] is True
    assert result["net_edge_pct"] > Decimal(2)


def test_evaluate_binary_edge_fails_tight_mid() -> None:
    result = evaluate_binary_edge(
        mid=Decimal("0.50"),
        spread=Decimal("0.02"),
        fee_bps=Decimal(7),
        min_edge_pct=Decimal(2),
    )
    assert result["passes"] is False


def test_kalshi_sizing_rejects_penny_longshots_and_caps_contracts() -> None:
    strategy = Stage0KalshiStrategy(mode=ExecutionMode.PAPER)
    # $0.01 would previously mint ~2000 contracts under a $20 budget.
    assert strategy._size_contracts(Decimal("1000"), Decimal("0.01")) == Decimal(0)
    qty = strategy._size_contracts(Decimal("1000"), Decimal("0.05"))
    assert qty <= Decimal("200")
    assert qty * Decimal("0.05") <= Decimal("25")
    mid = strategy._size_contracts(Decimal("1000"), Decimal("0.40"))
    assert mid == Decimal("50")  # $20 budget / 0.40, under cap


def test_polymarket_sizing_rejects_penny_longshots() -> None:
    strategy = Stage0PolymarketUSStrategy(mode=ExecutionMode.PAPER)
    assert strategy._size_contracts(Decimal("1000"), Decimal("0.01")) == Decimal(0)
    assert strategy._size_contracts(Decimal("1000"), Decimal("0.10")) <= Decimal("200")


@pytest.mark.asyncio
async def test_kalshi_strategy_emits_intent_on_paper() -> None:
    adapter = PaperAdapter()
    # Widen mispricing so net edge clears floor
    adapter.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.28"),
            ask=Decimal("0.30"),
            last=Decimal("0.29"),
            yes_bid=Decimal("0.28"),
            yes_ask=Decimal("0.30"),
            no_bid=Decimal("0.70"),
            no_ask=Decimal("0.72"),
            fee_bps=Decimal(7),
        )
    )
    strategy = Stage0KalshiStrategy(mode=ExecutionMode.PAPER, symbols=["KXETHD-DEMO"])
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert len(intents) >= 1
    assert intents[0].asset_class == AssetClass.BINARY_EVENT
    assert intents[0].outcome is not None
    assert intents[0].expected_edge_pct >= Decimal(2)


def test_momentum_edge_helper() -> None:
    edge = momentum_edge_pct([Decimal(100), Decimal(110)])
    assert edge == Decimal(10)


@pytest.mark.asyncio
async def test_okx_crypto_momentum_signal() -> None:
    adapter = PaperAdapter()
    history = {
        "BTC-USDT": deque(
            [Decimal(90000), Decimal(91000), Decimal(92000), Decimal(93000), Decimal(95000)],
            maxlen=6,
        )
    }
    strategy = Stage0OkxCryptoStrategy(
        mode=ExecutionMode.PAPER,
        symbols=["BTC-USDT"],
        history=history,
        lookback=5,
        momentum_threshold_pct=Decimal("1.0"),
        dca_interval_ticks=999,  # disable DCA for this test
        min_edge_pct=Decimal(10),
    )
    # Append current price via on_tick quote (95050 mid-ish)
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert len(intents) >= 1
    assert intents[0].side == OrderSide.BUY
    assert intents[0].asset_class == AssetClass.CRYPTO
    assert intents[0].expected_edge_pct >= Decimal(10)


@pytest.mark.asyncio
async def test_okx_crypto_dca_emits_on_interval() -> None:
    adapter = PaperAdapter()
    strategy = Stage0OkxCryptoStrategy(
        mode=ExecutionMode.PAPER,
        symbols=["BTC-USDT"],
        lookback=10,
        dca_interval_ticks=1,
        min_edge_pct=Decimal(10),
        history={"BTC-USDT": deque(maxlen=11)},
    )
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert any("dca" in i.rationale for i in intents)


def test_polymarket_binary_edge_helper() -> None:
    result = evaluate_pm_edge(
        mid=Decimal("0.30"),
        spread=Decimal("0.02"),
        fee_bps=Decimal(0),
        min_edge_pct=Decimal(2),
    )
    assert result["passes"] is True


def test_cross_venue_edge_helper() -> None:
    result = evaluate_cross_venue_edge(
        kalshi_mid=Decimal("0.55"),
        polymarket_mid=Decimal("0.40"),
        min_edge_pct=Decimal(3),
    )
    assert result["passes"] is True
    assert result["cheaper"] == "polymarket_us"


@pytest.mark.asyncio
async def test_polymarket_us_strategy_emits_intent_on_paper() -> None:
    adapter = PaperAdapter()
    adapter.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="PMUS-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.28"),
            ask=Decimal("0.30"),
            last=Decimal("0.29"),
            yes_bid=Decimal("0.28"),
            yes_ask=Decimal("0.30"),
            no_bid=Decimal("0.70"),
            no_ask=Decimal("0.72"),
            fee_bps=Decimal(0),
        )
    )
    strategy = Stage0PolymarketUSStrategy(mode=ExecutionMode.PAPER, symbols=["PMUS-DEMO"])
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert len(intents) >= 1
    assert intents[0].asset_class == AssetClass.BINARY_EVENT
    assert intents[0].outcome is not None
    assert intents[0].expected_edge_pct >= Decimal(2)


@pytest.mark.asyncio
async def test_polymarket_cross_venue_scanner_paper() -> None:
    adapter = PaperAdapter()
    adapter.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="PMUS-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.40"),
            ask=Decimal("0.42"),
            yes_bid=Decimal("0.40"),
            yes_ask=Decimal("0.42"),
            no_bid=Decimal("0.58"),
            no_ask=Decimal("0.60"),
            fee_bps=Decimal(0),
        )
    )
    # Widen Kalshi mid away from PM so cross-venue edge clears.
    kalshi_peer = PaperAdapter()
    kalshi_peer.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.55"),
            ask=Decimal("0.57"),
            yes_bid=Decimal("0.55"),
            yes_ask=Decimal("0.57"),
            no_bid=Decimal("0.43"),
            no_ask=Decimal("0.45"),
            fee_bps=Decimal(7),
        )
    )
    strategy = Stage0PolymarketUSStrategy(
        mode=ExecutionMode.PAPER,
        symbols=["PMUS-DEMO"],
        min_edge_pct=Decimal("50"),  # suppress single-venue intents
        kalshi_adapter=kalshi_peer,
        cross_venue_enabled=True,
        cross_venue_pairs=[("KXETHD-DEMO", "PMUS-DEMO")],
        cross_venue_min_edge_pct=Decimal("3"),
    )
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert any("cross-venue" in i.rationale for i in intents)


def test_allocation_drift_helper() -> None:
    drift = allocation_drift_pct(
        current_weight_pct=Decimal("10"),
        target_weight_pct=Decimal("40"),
    )
    assert drift == Decimal("30")


@pytest.mark.asyncio
async def test_public_rebalance_emits_buy_on_drift() -> None:
    adapter = PaperAdapter()
    strategy = Stage0PublicRebalanceStrategy(
        mode=ExecutionMode.PAPER,
        target_allocations={"SPY": Decimal("0.40")},
        min_drift_pct=Decimal("1.0"),
        protected_symbols=frozenset({"AAPL"}),
    )
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert len(intents) >= 1
    assert intents[0].symbol == "SPY"
    assert intents[0].side == OrderSide.BUY
    assert intents[0].limit_price is not None


@pytest.mark.asyncio
async def test_public_rebalance_skips_protected_sells() -> None:
    adapter = PaperAdapter()
    strategy = Stage0PublicRebalanceStrategy(
        mode=ExecutionMode.PAPER,
        protected_symbols=frozenset({"AAPL", "MSFT"}),
        bridge_batch={
            "approved": True,
            "orders": [
                {
                    "symbol": "AAPL",
                    "side": "sell",
                    "quantity": "1",
                    "limit_price": "190",
                },
                {
                    "symbol": "SPY",
                    "side": "buy",
                    "quantity": "0.1",
                    "limit_price": "520",
                },
            ],
        },
        target_allocations={},  # disable drift path
    )
    intents = await strategy.on_tick(
        adapter=adapter,
        portfolio=SimplePortfolio(equity_usd=Decimal(1000)),
    )
    assert all(i.symbol != "AAPL" for i in intents)
    assert any(i.symbol == "SPY" for i in intents)
