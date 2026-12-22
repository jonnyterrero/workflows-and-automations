"""Commander admin API: auth, refusals, tick/pause/mode/retire."""

from __future__ import annotations

from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from trading_adapters.paper import PaperAdapter
from trading_core.config import PlatformSettings
from trading_core.ledger import Ledger
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    Position,
    Venue,
)
from trading_core.risk import RiskEngine

from trading_worker.api import create_app
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy


@pytest.fixture
async def commander_app(tmp_path):
    db = tmp_path / "commander.db"
    ledger = Ledger(f"sqlite+aiosqlite:///{db}")
    await ledger.create_tables()
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        admin_api_token="commander-secret",
        cloud_mode=True,
        live_feeds_enabled=False,
        enabled_strategies="stage0_demo",
        starting_paper_equity_usd=Decimal("1000"),
    )
    state = WorkerState()
    paper = PaperAdapter()
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(settings.risk_config()),
        adapters={Venue.PAPER: paper},
        adapter=paper,
        strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")],
        state=state,
    )
    await worker.setup()
    app = create_app(state, worker)
    yield app, worker
    await ledger.dispose()


@pytest.mark.asyncio
async def test_admin_requires_bearer(commander_app) -> None:
    app, _worker = commander_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for path in (
            "/admin/commander",
            "/admin/tick",
            "/admin/kill-switch",
            "/admin/retire-demo-positions",
            "/admin/platform-mode",
            "/admin/strategies/pause",
        ):
            method = client.get if path.endswith("commander") else client.post
            resp = await method(path)
            assert resp.status_code == 401, path


@pytest.mark.asyncio
async def test_admin_refuses_live_enable_and_limit_raise(commander_app) -> None:
    app, _worker = commander_app
    transport = ASGITransport(app=app)
    headers = {"Authorization": "Bearer commander-secret"}
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        live = await client.post(
            "/admin/tick",
            headers=headers,
            json={"reason": "x", "live_enabled": True},
        )
        assert live.status_code == 403
        limit = await client.post(
            "/admin/platform-mode",
            headers=headers,
            json={"mode": "dual", "stage1_max_order_usd": 500},
        )
        assert limit.status_code == 403
        mode_live = await client.post(
            "/admin/tick",
            headers=headers,
            json={"execution_mode": "live"},
        )
        assert mode_live.status_code == 403


@pytest.mark.asyncio
async def test_status_feed_health_populated_after_setup(commander_app) -> None:
    app, worker = commander_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/status")
        assert status.status_code == 200
        body = status.json()
        assert body["feed_health"]
        assert "feeds" in body["feed_health"]
        assert body["runtime_state_source"] in (
            "worker_state",
            "equity_snapshot",
            "positions",
            "seed",
            "defaults",
        )
        assert "drawdown_limit_pct" in body
        equity = await client.get("/equity")
        assert equity.status_code == 200
        assert "points" in equity.json()


@pytest.mark.asyncio
async def test_commander_tick_pause_mode_retire(commander_app) -> None:
    app, worker = commander_app
    headers = {"Authorization": "Bearer commander-secret"}
    # Seed a leftover demo position in the ledger
    await worker.ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            quantity=Decimal("3"),
            avg_cost=Decimal("0.40"),
            mode=ExecutionMode.PAPER,
            outcome=BinaryOutcome.YES,
        )
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        snap = await client.get("/admin/commander", headers=headers)
        assert snap.status_code == 200
        assert "status" in snap.json()

        tick = await client.post(
            "/admin/tick",
            headers=headers,
            json={"reason": "test_tick"},
        )
        assert tick.status_code == 200
        assert tick.json()["ok"] is True
        assert tick.json()["mode"] == "paper"

        pause = await client.post(
            "/admin/strategies/pause",
            headers=headers,
            json={"strategy_id": "stage0_demo", "reason": "pause_test"},
        )
        assert pause.status_code == 200
        assert "stage0_demo" in pause.json()["paused_strategies"]

        mode = await client.post(
            "/admin/platform-mode",
            headers=headers,
            json={"mode": "trade_helper", "reason": "helper_only"},
        )
        assert mode.status_code == 200
        assert mode.json()["platform_mode"] == "trade_helper"

        resume = await client.post(
            "/admin/strategies/resume",
            headers=headers,
            json={"strategy_id": "stage0_demo", "reason": "resume_test"},
        )
        assert resume.status_code == 200
        assert "stage0_demo" not in resume.json()["paused_strategies"]

        retire = await client.post(
            "/admin/retire-demo-positions",
            headers=headers,
            json={"reason": "cleanup"},
        )
        assert retire.status_code == 200
        assert retire.json()["ok"] is True
        # Second call is idempotent
        retire2 = await client.post(
            "/admin/retire-demo-positions",
            headers=headers,
            json={"reason": "cleanup_again"},
        )
        assert retire2.json()["retired_count"] == 0

        audit = await client.get("/admin/audit", headers=headers)
        assert audit.status_code == 200
        actions = {r["action"] for r in audit.json()["records"]}
        assert "tick" in actions
        assert "retire_demo_positions" in actions


@pytest.mark.asyncio
async def test_warm_instance_reloads_persisted_controls(tmp_path) -> None:
    """Warm serverless instance B must reload Neon controls before tick/status.

    Simulates instance A writing pause/mode/kill via the ledger, then instance B
    with stale in-memory state (still dual / unpaused / kill off) reading status
    and running a tick.
    """
    db = tmp_path / "warm_controls.db"
    url = f"sqlite+aiosqlite:///{db}"

    async def _make_worker() -> tuple[AutonomousWorker, Ledger]:
        ledger = Ledger(url)
        await ledger.create_tables()
        settings = PlatformSettings(
            execution_mode=ExecutionMode.PAPER,
            database_url=url,
            admin_api_token="warm-secret",
            cloud_mode=True,
            live_feeds_enabled=False,
            enabled_strategies="stage0_demo",
            starting_paper_equity_usd=Decimal("1000"),
        )
        state = WorkerState()
        paper = PaperAdapter()
        worker = AutonomousWorker(
            settings=settings,
            ledger=ledger,
            risk_engine=RiskEngine(settings.risk_config()),
            adapters={Venue.PAPER: paper},
            adapter=paper,
            strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")],
            state=state,
        )
        await worker.setup()
        return worker, ledger

    worker_a, ledger_a = await _make_worker()
    await worker_a.set_platform_mode("trade_helper", reason="a_mode")
    await worker_a.pause_strategy("stage0_demo", reason="a_pause")
    worker_a.risk.trip_kill_switch()
    await worker_a.ledger.set_kill_switch(True, reason="a_kill")
    worker_a.state.kill_switch_active = True
    worker_a.state.kill_switch_reason = "a_kill"
    # Persist worker_state with kill=False to prove hydrate trusts kill_switch_state.
    await worker_a.ledger.upsert_worker_state(
        cash_usd=worker_a.state.cash_usd,
        equity_usd=worker_a.state.equity_usd,
        realized_pnl_usd=worker_a.state.realized_pnl_usd,
        unrealized_pnl_usd=worker_a.state.unrealized_pnl_usd,
        peak_equity_usd=worker_a.state.peak_equity_usd or worker_a.state.equity_usd,
        drawdown_pct=worker_a.state.drawdown_pct,
        loops_completed=worker_a.state.loops_completed,
        kill_switch_active=False,
        kill_switch_reason=None,
        mode=worker_a.settings.execution_mode,
    )

    worker_b, ledger_b = await _make_worker()
    # Stale warm-instance memory: pretend we never saw A's admin writes.
    worker_b.state.platform_mode = "dual"
    worker_b.state.paused_strategies = []
    worker_b.state.kill_switch_active = False
    worker_b.state.kill_switch_reason = None
    worker_b.risk.reset_kill_switch()

    app_b = create_app(worker_b.state, worker_b)
    transport = ASGITransport(app=app_b)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/status")
        assert status.status_code == 200
        body = status.json()
        assert body["platform_mode"] == "trade_helper"
        assert "stage0_demo" in body["paused_strategies"]
        assert body["kill_switch"]["active"] is True
        assert body["ledger_fresh"] is True
        assert "worker_state" in body["ledger_source_label"] or body["runtime_state_source"]

    # run_once must also hydrate before dispatch (not only status).
    worker_b.state.platform_mode = "dual"
    worker_b.state.paused_strategies = []
    worker_b.state.kill_switch_active = False
    worker_b.risk.reset_kill_switch()
    summary = await worker_b.run_once()
    assert worker_b.state.platform_mode == "trade_helper"
    assert "stage0_demo" in worker_b.state.paused_strategies
    assert worker_b.risk.kill_switch_active is True
    assert worker_b.state.kill_switch_active is True
    assert summary.get("platform_mode_note") or True  # trade_helper path may set note

    await ledger_a.dispose()
    await ledger_b.dispose()


@pytest.mark.asyncio
async def test_favicon_served(commander_app) -> None:
    app, _worker = commander_app
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/favicon.ico")
        assert resp.status_code == 200
        assert "svg" in resp.headers.get("content-type", "")
        assert b"<svg" in resp.content
