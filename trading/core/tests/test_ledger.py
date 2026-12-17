"""SQLAlchemy ledger persistence tests (SQLite in-memory)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from trading_core.ledger import Ledger
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    OrderState,
    Position,
    Venue,
)


@pytest.fixture
async def ledger(tmp_path):
    db = tmp_path / "test.db"
    led = Ledger(f"sqlite+aiosqlite:///{db}")
    await led.create_tables()
    yield led
    await led.dispose()


@pytest.mark.asyncio
async def test_order_intent_state_transitions(ledger: Ledger) -> None:
    intent = OrderIntent(
        strategy_id="s1",
        venue=Venue.PAPER,
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("100"),
        mode=ExecutionMode.PAPER,
    )
    await ledger.save_order_intent(intent)
    await ledger.update_order_state(intent.id, OrderState.RISK_CHECKED)
    await ledger.update_order_state(intent.id, OrderState.FILLED, venue_order_id="p-1")
    rows = await ledger.list_recent_orders(5)
    assert rows[0].state == OrderState.FILLED
    assert rows[0].venue_order_id == "p-1"


@pytest.mark.asyncio
async def test_fills_positions_equity_and_risk_events(ledger: Ledger) -> None:
    intent = OrderIntent(
        strategy_id="s1",
        venue=Venue.PAPER,
        symbol="KXETHD-DEMO",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("2"),
        limit_price=Decimal("0.40"),
        outcome=BinaryOutcome.YES,
        mode=ExecutionMode.PAPER,
    )
    await ledger.save_order_intent(intent)
    fill = Fill(
        order_id=intent.id,
        venue=Venue.PAPER,
        symbol=intent.symbol,
        side=OrderSide.BUY,
        quantity=Decimal("2"),
        price=Decimal("0.41"),
        fee_usd=Decimal("0.01"),
        mode=ExecutionMode.PAPER,
    )
    await ledger.save_fill(fill)
    await ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol=intent.symbol,
            asset_class=AssetClass.BINARY_EVENT,
            quantity=Decimal("2"),
            avg_cost=Decimal("0.41"),
            market_value=Decimal("0.82"),
            outcome=BinaryOutcome.YES,
            mode=ExecutionMode.PAPER,
        )
    )
    await ledger.record_equity_snapshot(
        equity_usd=Decimal("1000"),
        peak_equity_usd=Decimal("1000"),
        cash_usd=Decimal("999"),
        daily_pnl_usd=Decimal("-1"),
        mode=ExecutionMode.PAPER,
    )
    await ledger.record_risk_event(
        "kill_switch",
        "daily loss",
        order_id=intent.id,
        kill_switch=True,
    )
    active, reason = await ledger.get_kill_switch()
    assert active is True
    assert reason == "daily loss"

    await ledger.set_kill_switch(False, reason="operator_reset")
    active2, _ = await ledger.get_kill_switch()
    assert active2 is False

    portfolio = await ledger.get_portfolio(ExecutionMode.PAPER)
    assert portfolio.equity_usd == Decimal("1000")
    assert "KXETHD-DEMO" in portfolio.open_symbols


@pytest.mark.asyncio
async def test_strategy_run_lifecycle(ledger: Ledger) -> None:
    run_id = await ledger.start_strategy_run("stage0_demo", ExecutionMode.PAPER)
    await ledger.finish_strategy_run(
        run_id,
        intents_proposed=1,
        intents_approved=1,
        fills_count=1,
    )
    assert run_id >= 1
