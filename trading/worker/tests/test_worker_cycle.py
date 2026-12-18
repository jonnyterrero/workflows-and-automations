"""End-to-end PaperAdapter worker cycle + health API."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from trading_adapters.paper import PaperAdapter
from trading_core.config import PlatformSettings, RiskConfig
from trading_core.ledger import Ledger
from trading_core.models import ExecutionMode
from trading_core.risk import RiskEngine

from trading_worker.api import create_app
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy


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
    # Force strategy to fire on first tick
    strategy = Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")
    strategy._ticks = 1  # next on_tick sees ticks%2 != 0 after increment... wait
    # on_tick increments first: ticks becomes 2 → returns []. Start at 0 so first call → 1 → proposes.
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
    # Binary edge 5% should pass binary_min_edge (2%); may approve+fill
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
async def test_kill_switch_reset_endpoint(tmp_path) -> None:
    db = tmp_path / "ks.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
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
    # setup restores kill switch from DB (false); re-trip and persist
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
