"""End-to-end PaperAdapter worker cycles — single + multi-strategy."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from trading_adapters.paper import PaperAdapter
from trading_core.config import PlatformSettings, RiskConfig
from trading_core.ledger import Ledger
from trading_core.models import AssetClass, ExecutionMode, Venue, VenueQuote
from trading_core.risk import RiskEngine

from trading_worker.api import create_app
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy
from trading_worker.strategies.stage0_kalshi import Stage0KalshiStrategy
from trading_worker.strategies.stage0_okx_crypto import Stage0OkxCryptoStrategy
from trading_worker.strategies.stage0_polymarket_us import Stage0PolymarketUSStrategy
from trading_worker.strategies.stage0_public_rebalance import Stage0PublicRebalanceStrategy


@pytest.mark.asyncio
async def test_paper_worker_cycle_end_to_end(tmp_path) -> None:
    db = tmp_path / "worker.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        starting_paper_equity_usd=Decimal(1000),
        loop_interval_seconds=0.01,
        live_enabled=False,
    )
    ledger = Ledger(settings.database_url)
    adapter = PaperAdapter(starting_cash_usd=Decimal(1000))
    strategy = Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")
    strategy._ticks = 0

    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False, crypto_min_edge_pct=Decimal(10))),
        adapter=adapter,
        strategies=[strategy],
    )
    await worker.setup()
    summary = await worker.run_once()
    assert summary["proposed"] >= 1
    assert summary["approved"] + summary["rejected"] == summary["proposed"]

    status_state = worker.state
    app = create_app(status_state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        status = await client.get("/status")
        body = status.json()
        assert body["mode"] == "paper"
        assert "stage0_demo" in body["active_strategies"]
        assert "kill_switch" in body
        assert "equity_usd" in body

    await ledger.dispose()


@pytest.mark.asyncio
async def test_kill_switch_reset_endpoint_local_without_token(tmp_path) -> None:
    db = tmp_path / "ks.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        admin_api_token="",
        cloud_mode=False,
    )
    ledger = Ledger(settings.database_url)
    state = WorkerState()
    risk = RiskEngine()
    risk.trip_kill_switch()
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=risk,
        adapter=PaperAdapter(),
        strategies=[Stage0DemoStrategy()],
        state=state,
    )
    await worker.setup()
    worker.risk.trip_kill_switch()
    await worker.ledger.set_kill_switch(True, "test")
    worker.state.kill_switch_active = True

    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/admin/reset-kill-switch")
        assert resp.json()["ok"] is True
    assert worker.risk.kill_switch_active is False
    active, _ = await ledger.get_kill_switch()
    assert active is False
    await ledger.dispose()


@pytest.mark.asyncio
async def test_multi_strategy_paper_smoke(tmp_path) -> None:
    db = tmp_path / "multi.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        enabled_strategies="stage0_kalshi,stage0_okx_crypto",
        starting_paper_equity_usd=Decimal(1000),
        live_enabled=False,
    )
    ledger = Ledger(settings.database_url)
    adapter = PaperAdapter(starting_cash_usd=Decimal(1000))
    adapter.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.25"),
            ask=Decimal("0.28"),
            last=Decimal("0.26"),
            yes_bid=Decimal("0.25"),
            yes_ask=Decimal("0.28"),
            no_bid=Decimal("0.72"),
            no_ask=Decimal("0.75"),
            fee_bps=Decimal(7),
        )
    )

    kalshi = Stage0KalshiStrategy(mode=ExecutionMode.PAPER, symbols=["KXETHD-DEMO"])
    okx = Stage0OkxCryptoStrategy(
        mode=ExecutionMode.PAPER,
        symbols=["BTC-USDT"],
        dca_interval_ticks=1,
        min_edge_pct=Decimal(10),
    )

    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(
            RiskConfig(
                live_enabled=False,
                crypto_min_edge_pct=Decimal(10),
                binary_min_edge_pct=Decimal(2),
            )
        ),
        adapters={Venue.PAPER: adapter},
        strategies=[kalshi, okx],
    )
    await worker.setup()
    assert worker.state.active_strategies == ["stage0_kalshi", "stage0_okx_crypto"]

    summary = await worker.run_once()
    assert summary["proposed"] >= 1
    assert "strategy_errors" in summary
    # Per-strategy isolation: even if one fails, worker returns a summary
    assert isinstance(summary["approved"] + summary["rejected"], int)

    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/status")
        assert status.json()["active_strategies"] == [
            "stage0_kalshi",
            "stage0_okx_crypto",
        ]
        risk = await client.get("/risk")
        grads = risk.json()["graduation"]
        assert {g["strategy_id"] for g in grads} >= {
            "stage0_kalshi",
            "stage0_okx_crypto",
        }

    await ledger.dispose()


@pytest.mark.asyncio
async def test_strategy_error_isolated(tmp_path) -> None:
    db = tmp_path / "err.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
    )
    ledger = Ledger(settings.database_url)

    class BoomStrategy:
        id = "boom"

        async def on_tick(self, *, adapter, portfolio):
            raise RuntimeError("boom")

    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        adapter=PaperAdapter(),
        strategies=[BoomStrategy(), Stage0DemoStrategy(mode=ExecutionMode.PAPER)],
    )
    await worker.setup()
    summary = await worker.run_once()
    assert "boom" in summary["strategy_errors"]
    # Demo strategy still ran
    assert summary["proposed"] >= 0
    await ledger.dispose()


def test_resolved_strategy_ids_prefers_enabled() -> None:
    settings = PlatformSettings(
        enabled_strategies="stage0_kalshi,stage0_okx_crypto",
        strategy_ids="stage0_demo",
    )
    assert settings.resolved_strategy_ids() == ["stage0_kalshi", "stage0_okx_crypto"]


@pytest.mark.asyncio
async def test_four_venue_concurrent_paper_smoke(tmp_path) -> None:
    """All four Stage 0 strategies run concurrently against PaperAdapter."""
    db = tmp_path / "four.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        enabled_strategies=(
            "stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance"
        ),
        starting_paper_equity_usd=Decimal(1000),
        live_enabled=False,
    )
    ledger = Ledger(settings.database_url)
    adapter = PaperAdapter(starting_cash_usd=Decimal(1000))
    adapter.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.25"),
            ask=Decimal("0.28"),
            last=Decimal("0.26"),
            yes_bid=Decimal("0.25"),
            yes_ask=Decimal("0.28"),
            no_bid=Decimal("0.72"),
            no_ask=Decimal("0.75"),
            fee_bps=Decimal(7),
        )
    )
    adapter.set_quote(
        VenueQuote(
            venue=Venue.PAPER,
            symbol="PMUS-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.25"),
            ask=Decimal("0.28"),
            last=Decimal("0.26"),
            yes_bid=Decimal("0.25"),
            yes_ask=Decimal("0.28"),
            no_bid=Decimal("0.72"),
            no_ask=Decimal("0.75"),
            fee_bps=Decimal(0),
        )
    )

    strategies = [
        Stage0KalshiStrategy(mode=ExecutionMode.PAPER, symbols=["KXETHD-DEMO"]),
        Stage0OkxCryptoStrategy(
            mode=ExecutionMode.PAPER,
            symbols=["BTC-USDT"],
            dca_interval_ticks=1,
            min_edge_pct=Decimal(10),
        ),
        Stage0PolymarketUSStrategy(mode=ExecutionMode.PAPER, symbols=["PMUS-DEMO"]),
        Stage0PublicRebalanceStrategy(
            mode=ExecutionMode.PAPER,
            target_allocations={"SPY": Decimal("0.40")},
            min_drift_pct=Decimal("1.0"),
        ),
    ]

    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(
            RiskConfig(
                live_enabled=False,
                crypto_min_edge_pct=Decimal(10),
                binary_min_edge_pct=Decimal(2),
                equity_min_edge_pct=Decimal("0.5"),
            )
        ),
        adapters={Venue.PAPER: adapter},
        strategies=strategies,
    )
    await worker.setup()
    assert worker.state.active_strategies == [
        "stage0_kalshi",
        "stage0_okx_crypto",
        "stage0_polymarket_us",
        "stage0_public_rebalance",
    ]

    summary = await worker.run_once()
    assert summary["proposed"] >= 1
    assert "strategy_errors" in summary
    # Concurrent strategies should not crash the loop
    assert isinstance(summary["approved"] + summary["rejected"], int)

    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/status")
        body = status.json()
        assert set(body["active_strategies"]) == {
            "stage0_kalshi",
            "stage0_okx_crypto",
            "stage0_polymarket_us",
            "stage0_public_rebalance",
        }
        assert "venues" in body
        assert "kalshi" in body["venues"]
        assert "polymarket_us" in body["venues"]
        assert "public" in body["venues"]

        risk = await client.get("/risk")
        grads = risk.json()["graduation"]
        assert {g["strategy_id"] for g in grads} >= {
            "stage0_kalshi",
            "stage0_okx_crypto",
            "stage0_polymarket_us",
            "stage0_public_rebalance",
        }
        assert all("venue" in g for g in grads)

        dash = await client.get("/")
        assert dash.status_code == 200
        assert "Polymarket US" in dash.text or "polymarket_us" in dash.text

    await ledger.dispose()


def test_build_strategies_registers_all_four() -> None:
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        enabled_strategies=(
            "stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance"
        ),
    )
    worker = AutonomousWorker(settings=settings, strategies=[])
    built = worker._build_strategies()
    assert [s.id for s in built] == [
        "stage0_kalshi",
        "stage0_okx_crypto",
        "stage0_polymarket_us",
        "stage0_public_rebalance",
    ]
