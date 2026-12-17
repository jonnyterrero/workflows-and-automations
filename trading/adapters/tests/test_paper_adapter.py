"""PaperAdapter simulation tests."""

from __future__ import annotations

from decimal import Decimal

import pytest
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)

from trading_adapters.base import AdapterError
from trading_adapters.paper import PaperAdapter


@pytest.mark.asyncio
async def test_paper_equity_crypto_binary_roundtrip() -> None:
    adapter = PaperAdapter(starting_cash_usd=Decimal(1000), fee_bps=Decimal(5))

    equity = OrderIntent(
        strategy_id="t",
        venue=Venue.PAPER,
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal(1),
        limit_price=Decimal("189.60"),
        mode=ExecutionMode.PAPER,
    )
    fill_eq = await adapter.place_order(equity)
    assert fill_eq.price >= Decimal("189.60")

    crypto = OrderIntent(
        strategy_id="t",
        venue=Venue.PAPER,
        symbol="BTC-USD",
        asset_class=AssetClass.CRYPTO,
        side=OrderSide.BUY,
        quantity=Decimal("0.001"),
        limit_price=Decimal(95100),
        expected_edge_pct=Decimal(12),
        mode=ExecutionMode.PAPER,
    )
    await adapter.place_order(crypto)

    binary = OrderIntent(
        strategy_id="t",
        venue=Venue.PAPER,
        symbol="KXETHD-DEMO",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal(2),
        limit_price=Decimal("0.44"),
        outcome=BinaryOutcome.YES,
        mode=ExecutionMode.PAPER,
    )
    fill_bin = await adapter.place_order(binary)
    assert Decimal("0.01") <= fill_bin.price <= Decimal("0.99")

    positions = await adapter.get_positions()
    assert len(positions) >= 3
    assert await adapter.get_balance() < Decimal(1000)


@pytest.mark.asyncio
async def test_paper_insufficient_cash() -> None:
    adapter = PaperAdapter(starting_cash_usd=Decimal(10))
    intent = OrderIntent(
        strategy_id="t",
        venue=Venue.PAPER,
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal(1),
        limit_price=Decimal("189.60"),
        mode=ExecutionMode.PAPER,
    )
    pre = await adapter.preflight_order(intent)
    assert not pre.ok
    with pytest.raises(AdapterError):
        await adapter.place_order(intent)
