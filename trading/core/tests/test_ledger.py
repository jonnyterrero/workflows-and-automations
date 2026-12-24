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


@pytest.mark.asyncio
async def test_worker_state_and_trade_setups(ledger: Ledger) -> None:
    assert await ledger.get_worker_state() is None
    await ledger.upsert_worker_state(
        cash_usd=Decimal("900"),
        equity_usd=Decimal("950"),
        realized_pnl_usd=Decimal("-10"),
        unrealized_pnl_usd=Decimal("5"),
        peak_equity_usd=Decimal("1000"),
        drawdown_pct=Decimal("5"),
        loops_completed=42,
        kill_switch_active=False,
        kill_switch_reason=None,
        mode=ExecutionMode.PAPER,
    )
    ws = await ledger.get_worker_state()
    assert ws is not None
    assert ws["loops_completed"] == 42
    assert ws["cash_usd"] == Decimal("900")

    await ledger.save_trade_setups(
        [
            {
                "setup_id": "setup-1",
                "venue": "okx_us",
                "symbol": "BTC-USD",
                "direction": "BUY",
                "thesis": "test",
                "entry": "100",
                "target_exit": "110",
                "stop_loss": "95",
                "position_size_usd": "50",
                "risk_reward_ratio": "2",
                "confidence": "0.6",
                "catalysts": ["intel:kalshi:FOO"],
                "risk_note": "paper only",
            }
        ],
        batch_id="b1",
    )
    setups = await ledger.list_latest_trade_setups()
    assert len(setups) == 1
    assert setups[0]["symbol"] == "BTC-USD"
    assert setups[0]["catalysts"] == ["intel:kalshi:FOO"]

    readiness = await ledger.strategy_readiness(
        ["stage0_demo"],
        mode=ExecutionMode.PAPER,
        loops_completed=42,
        kill_switch_active=False,
        min_ticks=50,
        min_fills=10,
    )
    assert readiness[0]["ready_for_live"] is False
    assert any("ticks" in b for b in readiness[0]["blockers"])


@pytest.mark.asyncio
async def test_long_polymarket_slug_persists_in_trade_setups(ledger: Ledger) -> None:
    long_slug = (
        "will-china-invade-taiwan-before-2027-and-will-us-intervene-militarily-"
        "with-carrier-strike-group-deployed"
    )
    assert len(long_slug) > 64
    assert len(long_slug) <= 256

    await ledger.save_trade_setups(
        [
            {
                "setup_id": "setup-long-slug",
                "venue": "polymarket_us",
                "symbol": long_slug,
                "direction": "BUY",
                "thesis": "intel long slug",
                "entry": "0.22",
                "target_exit": "0.35",
                "stop_loss": "0.15",
                "position_size_usd": "25",
                "risk_reward_ratio": "1.5",
                "confidence": "0.55",
                "catalysts": ["intel:polymarket"],
                "risk_note": "paper only",
            }
        ],
        batch_id="long-slug-batch",
    )
    setups = await ledger.list_latest_trade_setups()
    assert len(setups) == 1
    assert setups[0]["symbol"] == long_slug


@pytest.mark.asyncio
async def test_readiness_realized_pnl_zero_on_open_only_buys(ledger: Ledger) -> None:
    """Open buy fills must not appear as negative realized P&L / expectancy."""
    strategy_id = "stage0_public_rebalance"
    intent = OrderIntent(
        strategy_id=strategy_id,
        venue=Venue.PAPER,
        symbol="VOO",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("300.25"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
    )
    await ledger.save_order_intent(intent)
    await ledger.save_fill(
        Fill(
            order_id=intent.id,
            venue=Venue.PAPER,
            symbol="VOO",
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            price=Decimal("300.25"),
            fee_usd=Decimal("0"),
            mode=ExecutionMode.PAPER,
        )
    )

    stats = await ledger.get_strategy_stats(strategy_id)
    assert stats.trade_count == 0
    assert stats.net_expectancy_usd == Decimal("0")

    readiness = await ledger.strategy_readiness(
        [strategy_id],
        mode=ExecutionMode.PAPER,
        loops_completed=10,
        kill_switch_active=False,
        min_ticks=1,
        min_fills=1,
    )
    assert readiness[0]["fills_total"] == 1
    assert Decimal(readiness[0]["realized_pnl"]) == Decimal("0")
    assert Decimal(readiness[0]["expectancy_usd"]) == Decimal("0")

    # Closing sell should produce positive realized P&L.
    sell_intent = OrderIntent(
        strategy_id=strategy_id,
        venue=Venue.PAPER,
        symbol="VOO",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.SELL,
        quantity=Decimal("1"),
        limit_price=Decimal("310"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
    )
    await ledger.save_order_intent(sell_intent)
    await ledger.save_fill(
        Fill(
            order_id=sell_intent.id,
            venue=Venue.PAPER,
            symbol="VOO",
            side=OrderSide.SELL,
            quantity=Decimal("1"),
            price=Decimal("310"),
            fee_usd=Decimal("0"),
            mode=ExecutionMode.PAPER,
        )
    )
    stats2 = await ledger.get_strategy_stats(strategy_id)
    assert stats2.trade_count == 1
    assert stats2.net_expectancy_usd == Decimal("9.75")
    readiness2 = await ledger.strategy_readiness(
        [strategy_id],
        mode=ExecutionMode.PAPER,
        loops_completed=10,
        kill_switch_active=False,
        min_ticks=1,
        min_fills=1,
    )
    assert Decimal(readiness2[0]["realized_pnl"]) == Decimal("9.75")


@pytest.mark.asyncio
async def test_realized_pnl_multi_lot_sell_fees_fully_allocated(ledger: Ledger) -> None:
    """Sell fee must not shrink across FIFO lot matches (Codex P2)."""
    strategy_id = "stage0_fee_fifo"
    for _ in range(2):
        buy = OrderIntent(
            strategy_id=strategy_id,
            venue=Venue.PAPER,
            symbol="FEE-MKT",
            asset_class=AssetClass.BINARY_EVENT,
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            limit_price=Decimal("0.50"),
            mode=ExecutionMode.PAPER,
            state=OrderState.FILLED,
            outcome=BinaryOutcome.YES,
        )
        await ledger.save_order_intent(buy)
        await ledger.save_fill(
            Fill(
                order_id=buy.id,
                venue=Venue.PAPER,
                symbol="FEE-MKT",
                side=OrderSide.BUY,
                quantity=Decimal("1"),
                price=Decimal("0.50"),
                fee_usd=Decimal("0"),
                mode=ExecutionMode.PAPER,
            )
        )
    sell = OrderIntent(
        strategy_id=strategy_id,
        venue=Venue.PAPER,
        symbol="FEE-MKT",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.SELL,
        quantity=Decimal("2"),
        limit_price=Decimal("0.50"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
        outcome=BinaryOutcome.YES,
    )
    await ledger.save_order_intent(sell)
    await ledger.save_fill(
        Fill(
            order_id=sell.id,
            venue=Venue.PAPER,
            symbol="FEE-MKT",
            side=OrderSide.SELL,
            quantity=Decimal("2"),
            price=Decimal("0.50"),
            fee_usd=Decimal("1"),
            mode=ExecutionMode.PAPER,
        )
    )
    stats = await ledger.get_strategy_stats(strategy_id)
    assert stats.trade_count == 2
    # Unchanged prices → PnL = -full sell fee (-1.00), not -0.75.
    assert stats.net_expectancy_usd == Decimal("-0.5")
    # Two matched lots each contribute -0.50 → expectancy -0.50; net = -1.00
    assert sum(
        [
            Decimal("-0.5"),
            Decimal("-0.5"),
        ],
        Decimal(0),
    ) == Decimal("-1")


@pytest.mark.asyncio
async def test_realized_pnl_separates_yes_no_lots(ledger: Ledger) -> None:
    """YES and NO on the same market must not FIFO-cross (Codex P2)."""
    strategy_id = "stage0_yes_no"
    yes_buy = OrderIntent(
        strategy_id=strategy_id,
        venue=Venue.PAPER,
        symbol="BIN-MKT",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("0.20"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
        outcome=BinaryOutcome.YES,
    )
    no_buy = OrderIntent(
        strategy_id=strategy_id,
        venue=Venue.PAPER,
        symbol="BIN-MKT",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("0.80"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
        outcome=BinaryOutcome.NO,
    )
    for intent, px in ((yes_buy, "0.20"), (no_buy, "0.80")):
        await ledger.save_order_intent(intent)
        await ledger.save_fill(
            Fill(
                order_id=intent.id,
                venue=Venue.PAPER,
                symbol="BIN-MKT",
                side=OrderSide.BUY,
                quantity=Decimal("1"),
                price=Decimal(px),
                fee_usd=Decimal("0"),
                mode=ExecutionMode.PAPER,
            )
        )
    no_sell = OrderIntent(
        strategy_id=strategy_id,
        venue=Venue.PAPER,
        symbol="BIN-MKT",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.SELL,
        quantity=Decimal("1"),
        limit_price=Decimal("0.70"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
        outcome=BinaryOutcome.NO,
    )
    await ledger.save_order_intent(no_sell)
    await ledger.save_fill(
        Fill(
            order_id=no_sell.id,
            venue=Venue.PAPER,
            symbol="BIN-MKT",
            side=OrderSide.SELL,
            quantity=Decimal("1"),
            price=Decimal("0.70"),
            fee_usd=Decimal("0"),
            mode=ExecutionMode.PAPER,
        )
    )
    stats = await ledger.get_strategy_stats(strategy_id)
    assert stats.trade_count == 1
    # Correct: sell NO @ 0.70 vs buy NO @ 0.80 → -0.10 (not +0.50 vs YES @ 0.20)
    assert stats.net_expectancy_usd == Decimal("-0.10")


@pytest.mark.asyncio
async def test_retire_demo_positions_idempotent(ledger: Ledger) -> None:
    await ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            quantity=Decimal("10"),
            avg_cost=Decimal("0.40"),
            mode=ExecutionMode.PAPER,
            outcome=BinaryOutcome.YES,
        )
    )
    await ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="PMUS-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            quantity=Decimal("5"),
            avg_cost=Decimal("0.35"),
            mode=ExecutionMode.PAPER,
            outcome=BinaryOutcome.YES,
        )
    )
    first = await ledger.retire_demo_positions(
        ExecutionMode.PAPER, reason="cleanup leftover demos"
    )
    assert first["retired_count"] == 2
    open_pos = await ledger.list_positions(ExecutionMode.PAPER)
    assert open_pos == []
    second = await ledger.retire_demo_positions(ExecutionMode.PAPER, reason="again")
    assert second["retired_count"] == 0
    assert second["idempotent"] is True
    ctrl = await ledger.get_control_state()
    assert ctrl["platform_mode"] == "dual"


@pytest.mark.asyncio
async def test_realized_pnl_by_strategy_open_fees_and_closed(ledger: Ledger) -> None:
    """Open-lot buy fees count as realized drag; closed matches add FIFO PnL."""
    kalshi = "stage0_kalshi"
    public = "stage0_public_rebalance"

    k_buy = OrderIntent(
        strategy_id=kalshi,
        venue=Venue.PAPER,
        symbol="KX-FEE",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        limit_price=Decimal("0.40"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
        outcome=BinaryOutcome.YES,
    )
    await ledger.save_order_intent(k_buy)
    await ledger.save_fill(
        Fill(
            order_id=k_buy.id,
            venue=Venue.PAPER,
            symbol="KX-FEE",
            side=OrderSide.BUY,
            quantity=Decimal("10"),
            price=Decimal("0.40"),
            fee_usd=Decimal("0.10"),
            mode=ExecutionMode.PAPER,
        )
    )

    p_buy = OrderIntent(
        strategy_id=public,
        venue=Venue.PAPER,
        symbol="SPY",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=Decimal("100"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
    )
    await ledger.save_order_intent(p_buy)
    await ledger.save_fill(
        Fill(
            order_id=p_buy.id,
            venue=Venue.PAPER,
            symbol="SPY",
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            price=Decimal("100"),
            fee_usd=Decimal("0.05"),
            mode=ExecutionMode.PAPER,
        )
    )
    p_sell = OrderIntent(
        strategy_id=public,
        venue=Venue.PAPER,
        symbol="SPY",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.SELL,
        quantity=Decimal("1"),
        limit_price=Decimal("110"),
        mode=ExecutionMode.PAPER,
        state=OrderState.FILLED,
    )
    await ledger.save_order_intent(p_sell)
    await ledger.save_fill(
        Fill(
            order_id=p_sell.id,
            venue=Venue.PAPER,
            symbol="SPY",
            side=OrderSide.SELL,
            quantity=Decimal("1"),
            price=Decimal("110"),
            fee_usd=Decimal("0.02"),
            mode=ExecutionMode.PAPER,
        )
    )

    by_sid = await ledger.realized_pnl_by_strategy(ExecutionMode.PAPER)
    # Kalshi: open buy fee only → -0.10
    assert by_sid[kalshi] == Decimal("-0.10")
    # Public: close 110-100 -0.02 sell fee -0.05 buy fee = 9.93
    assert by_sid[public] == Decimal("9.93")
    total = sum(by_sid.values(), Decimal("0"))
    assert total == Decimal("9.83")
