"""Domain model validation tests."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    OrderState,
    Venue,
    VenueQuote,
)


def test_order_state_enum_complete() -> None:
    assert {s.value for s in OrderState} == {
        "proposed",
        "risk_checked",
        "preflighted",
        "submitted",
        "filled",
        "rejected",
        "canceled",
    }


def test_venue_and_asset_class_enums() -> None:
    assert Venue.KALSHI.value == "kalshi"
    assert Venue.OKX_US.value == "okx_us"
    assert Venue.POLYMARKET_US.value == "polymarket_us"
    assert Venue.PUBLIC.value == "public"
    assert {a.value for a in AssetClass} == {"equity", "crypto", "binary_event"}
    assert {m.value for m in ExecutionMode} == {"paper", "demo", "live"}


def test_binary_quote_price_bounds() -> None:
    with pytest.raises(ValidationError):
        VenueQuote(
            venue=Venue.KALSHI,
            symbol="X",
            asset_class=AssetClass.BINARY_EVENT,
            yes_bid=Decimal("1.05"),
            yes_ask=Decimal("1.10"),
        )


def test_binary_order_requires_outcome() -> None:
    with pytest.raises(ValidationError):
        OrderIntent(
            strategy_id="s",
            venue=Venue.KALSHI,
            symbol="MKT",
            asset_class=AssetClass.BINARY_EVENT,
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            limit_price=Decimal("0.45"),
        )


def test_order_transition_and_fill_notional() -> None:
    intent = OrderIntent(
        strategy_id="s",
        venue=Venue.PAPER,
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("2"),
        limit_price=Decimal("100"),
    )
    filled = intent.transition(OrderState.FILLED)
    assert filled.state == OrderState.FILLED
    assert filled.id == intent.id

    fill = Fill(
        order_id=intent.id,
        venue=Venue.PAPER,
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=Decimal("2"),
        price=Decimal("100.5"),
        fee_usd=Decimal("0.10"),
    )
    assert fill.notional_usd == Decimal("201.0")


def test_binary_intent_ok() -> None:
    intent = OrderIntent(
        strategy_id="s",
        venue=Venue.KALSHI,
        symbol="MKT",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("5"),
        limit_price=Decimal("0.40"),
        outcome=BinaryOutcome.YES,
        mode=ExecutionMode.DEMO,
    )
    assert intent.outcome == BinaryOutcome.YES


def test_quantity_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        OrderIntent(
            strategy_id="s",
            venue=Venue.PAPER,
            symbol="AAPL",
            asset_class=AssetClass.EQUITY,
            side=OrderSide.BUY,
            quantity=Decimal("0"),
            limit_price=Decimal("10"),
        )
