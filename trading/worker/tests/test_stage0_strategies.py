"""Stage 0 Kalshi + OKX crypto strategy unit tests."""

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
