"""Dual-mode platform: cold-start hydration, trade-helper, readiness, dashboard."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from trading_adapters.paper import PaperAdapter
from trading_core.config import PlatformSettings, RiskConfig
from trading_core.ledger import Ledger
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    Position,
    Venue,
)
from trading_core.risk import RiskEngine

from trading_worker.api import create_app
from trading_worker.intel import TradeHelperSignal
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy
from trading_worker.trade_helper import (
    TradeHelperEngine,
    setup_from_intel_signal,
    setup_from_spot_quote,
)


@pytest.fixture
async def shared_db(tmp_path):
    db = tmp_path / "dual.db"
    url = f"sqlite+aiosqlite:///{db}"
    yield url


@pytest.mark.asyncio
async def test_cold_start_hydration_across_worker_instances(shared_db) -> None:
    """Worker B must hydrate cash/equity/loops from ledger after Worker A ticks."""
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=shared_db,
        starting_paper_equity_usd=Decimal(1000),
        live_enabled=False,
        live_feeds_enabled=False,
    )

    ledger_a = Ledger(shared_db)
    state_a = WorkerState()
    worker_a = AutonomousWorker(
        settings=settings,
        ledger=ledger_a,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        adapter=PaperAdapter(starting_cash_usd=Decimal(1000)),
        strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")],
        state=state_a,
    )
    await worker_a.setup()
    summary = await worker_a.run_once()
    assert summary["proposed"] >= 1
    state_a.loops_completed = 7
    # Simulate spent cash + open position persistence path.
    paper = worker_a.adapters_by_venue[Venue.PAPER]
    assert isinstance(paper, PaperAdapter)
    paper.cash = Decimal("850.50")
    await worker_a._snapshot_equity()
    state_a.loops_completed = 7
    await worker_a._persist_worker_state()

    # Seed an explicit ledger position so /positions would show data without memory.
    intent = OrderIntent(
        strategy_id="stage0_demo",
        venue=Venue.PAPER,
        symbol="KXETHD-DEMO",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        limit_price=Decimal("0.40"),
        outcome=BinaryOutcome.YES,
        mode=ExecutionMode.PAPER,
    )
    await ledger_a.save_order_intent(intent)
    await ledger_a.save_fill(
        Fill(
            order_id=intent.id,
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            side=OrderSide.BUY,
            quantity=Decimal("10"),
            price=Decimal("0.40"),
            fee_usd=Decimal("0.01"),
            mode=ExecutionMode.PAPER,
        )
    )
    await ledger_a.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            quantity=Decimal("10"),
            avg_cost=Decimal("0.40"),
            market_value=Decimal("4.00"),
            outcome=BinaryOutcome.YES,
            mode=ExecutionMode.PAPER,
        )
    )
    await ledger_a.dispose()

    # Fresh process-like worker (new in-memory state defaults to $1000 / 0 loops).
    ledger_b = Ledger(shared_db)
    state_b = WorkerState()
    assert state_b.cash_usd == 0
    assert state_b.loops_completed == 0
    worker_b = AutonomousWorker(
        settings=settings,
        ledger=ledger_b,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER)],
        state=state_b,
    )
    await worker_b.setup()

    assert state_b.loops_completed == 7
    assert state_b.cash_usd == Decimal("850.50")
    assert state_b.equity_usd > 0
    paper_b = worker_b.adapters_by_venue[Venue.PAPER]
    assert isinstance(paper_b, PaperAdapter)
    assert paper_b.cash == Decimal("850.50")
    positions = await paper_b.get_positions()
    assert any(p.symbol == "KXETHD-DEMO" for p in positions)

    app = create_app(state_b, worker_b)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/status")
        body = status.json()
        assert body["loops_completed"] == 7
        assert Decimal(body["cash_usd"]) == Decimal("850.50")
        assert body["mode"] == "paper"
        pos = await client.get("/positions")
        assert any(p["symbol"] == "KXETHD-DEMO" for p in pos.json()["positions"])

    await ledger_b.dispose()


@pytest.mark.asyncio
async def test_hydrate_from_positions_when_worker_state_empty(shared_db) -> None:
    ledger = Ledger(shared_db)
    await ledger.create_tables()
    await ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="AAPL",
            asset_class=AssetClass.EQUITY,
            quantity=Decimal("2"),
            avg_cost=Decimal("100"),
            market_value=Decimal("200"),
            mode=ExecutionMode.PAPER,
        )
    )
    cash = await ledger.derive_paper_cash_from_positions(
        ExecutionMode.PAPER,
        starting_cash_usd=Decimal(1000),
    )
    assert cash == Decimal("800")

    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=shared_db,
        starting_paper_equity_usd=Decimal(1000),
    )
    state = WorkerState()
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        strategies=[Stage0DemoStrategy()],
        state=state,
    )
    await worker.setup()
    assert state.cash_usd == Decimal("800")
    paper = worker.adapters_by_venue[Venue.PAPER]
    assert isinstance(paper, PaperAdapter)
    assert paper.cash == Decimal("800")
    await ledger.dispose()


@pytest.mark.asyncio
async def test_trade_helper_endpoint_persisted_and_refresh(shared_db, monkeypatch) -> None:
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=shared_db,
        starting_paper_equity_usd=Decimal(1000),
        live_feeds_enabled=True,
    )
    ledger = Ledger(shared_db)
    state = WorkerState()
    risk = RiskEngine(RiskConfig(live_enabled=False))
    helper = TradeHelperEngine(risk=risk, feeds=None, intel=None, refresh_cooldown_seconds=60)

    async def _fake_generate(*, equity_usd, force=False, intel_records=None):
        setups = [
            setup_from_spot_quote(
                venue="okx_us",
                symbol="BTC-USD",
                last=Decimal("95000"),
                equity=equity_usd,
                risk=risk,
                confidence=0.7,
            )
        ]
        helper.last_setups = [s for s in setups if s is not None]
        helper.last_batch_id = "batch-test"
        helper.last_errors = []
        helper._last_refresh_monotonic = helper._last_refresh_monotonic or 0
        return list(helper.last_setups)

    helper.generate = AsyncMock(side_effect=_fake_generate)  # type: ignore[method-assign]

    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=risk,
        strategies=[Stage0DemoStrategy()],
        state=state,
        trade_helper=helper,
    )
    # Bypass network feeds during setup hydration.
    worker.feeds.enabled = True
    await worker.setup()

    # Persist a setup directly, then read via API without refresh.
    setup = setup_from_intel_signal(
        TradeHelperSignal(
            venue="polymarket",
            symbol_or_slug="fed-cut",
            thesis="Test thesis",
            implied_prob=Decimal("0.35"),
            delta_prob=Decimal("0.05"),
            suggested_side="yes",
            confidence=0.8,
            risk_note="paper only",
        ),
        equity=Decimal(1000),
        risk=risk,
        batch_id="seed-batch",
    )
    assert setup is not None
    await ledger.save_trade_setups([setup], batch_id="seed-batch")

    app = create_app(state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        listed = await client.get("/trade-helper")
        assert listed.status_code == 200
        body = listed.json()
        assert body["refreshed"] is False
        assert any(s["symbol"] == "fed-cut" for s in body["setups"])

        refreshed = await client.get("/trade-helper?refresh=true")
        assert refreshed.status_code == 200
        rbody = refreshed.json()
        assert rbody["refreshed"] is True
        assert helper.generate.await_count >= 1
        assert any(s["venue"] == "okx_us" for s in rbody["setups"]) or rbody["setups"]

    await ledger.dispose()


@pytest.mark.asyncio
async def test_readiness_endpoint_stage0_gates(shared_db) -> None:
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=shared_db,
        starting_paper_equity_usd=Decimal(1000),
    )
    ledger = Ledger(shared_db)
    state = WorkerState()
    state.loops_completed = 12
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        strategies=[Stage0DemoStrategy()],
        state=state,
    )
    await worker.setup()
    # setup hydration may overwrite loops from empty worker_state — re-set.
    state.loops_completed = 12
    await worker._persist_worker_state()

    app = create_app(state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/readiness")
        assert resp.status_code == 200
        body = resp.json()
        assert "platform_ready" in body
        assert "strategies" in body
        assert body["gates"]["min_ticks"] == 50
        assert body["gates"]["min_fills"] == 10
        assert body["platform_ready"] is False
        demo = next(s for s in body["strategies"] if s["strategy"] == "stage0_demo")
        assert demo["ready_for_live"] is False
        assert any("ticks" in b for b in demo["blockers"])

    await ledger.dispose()


@pytest.mark.asyncio
async def test_dashboard_html_dual_mode_sections(shared_db) -> None:
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=shared_db,
    )
    ledger = Ledger(shared_db)
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        strategies=[Stage0DemoStrategy()],
        state=WorkerState(),
    )
    await worker.setup()
    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        dash = await client.get("/")
        assert dash.status_code == 200
        html = dash.text
        assert "Paper Trading Desk" in html
        assert "Trade Helper Setups" in html
        assert "Desk Controls" in html
        assert "Live Prediction Intel" in html
        assert "Strategies and Live Readiness" in html
        assert "Open Positions" in html
        assert "Recent Orders" in html or "Recent Intents" in html
        assert "PAPER MODE" in html
        assert "analysis only, not financial advice" in html
        assert "overflow-wrap: anywhere" not in html
        assert "word-break: break-word" not in html
        assert 'id="helper"' in html and "span-12" in html
        assert 'data-view="overview"' in html
        assert 'data-view="positions"' in html
        assert 'data-view="ideas"' in html
        assert 'data-view="controls"' in html
        assert "Engage Kill Switch" in html
        assert "Controls unlocked" in html
        assert "Unlock controls" in html
        assert "/trade-helper" in html
        assert "/readiness" in html
        assert "/equity" in html
        assert 'data-platform="all"' in html
        assert 'data-platform="kalshi"' in html
        assert 'id="platform-summary"' in html
        assert "/platforms" in html

        for path in (
            "/trade-helper",
            "/readiness",
            "/status",
            "/positions",
            "/intents",
            "/platforms",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200, path

    await ledger.dispose()


def test_trade_setup_sizing_uses_risk_engine() -> None:
    risk = RiskEngine(
        RiskConfig(
            live_enabled=False,
            max_position_pct_equity=Decimal("5"),
            stage1_max_order_usd=Decimal("50"),
        )
    )
    setup = setup_from_spot_quote(
        venue="public",
        symbol="VOO",
        last=Decimal("500"),
        equity=Decimal(1000),
        risk=risk,
    )
    assert setup is not None
    assert setup.direction == "BUY"
    assert setup.position_size_usd == Decimal("50.00")
    assert setup.risk_reward_ratio == Decimal("2.0")
    assert setup.stop_loss < setup.entry < setup.target_exit
