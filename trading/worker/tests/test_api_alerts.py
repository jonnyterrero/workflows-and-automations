"""Admin auth, status/dashboard endpoints, and webhook alerts."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from trading_adapters.paper import PaperAdapter
from trading_core.config import PlatformSettings, RiskConfig
from trading_core.ledger import Ledger
from trading_core.models import ExecutionMode
from trading_core.risk import RiskEngine

from trading_worker.alerts import AlertNotifier
from trading_worker.api import create_app
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy


@pytest.fixture
async def worker(tmp_path):
    db = tmp_path / "api.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        admin_api_token="secret-token",
        cloud_mode=True,
        starting_paper_equity_usd=Decimal(1000),
    )
    ledger = Ledger(settings.database_url)
    state = WorkerState()
    w = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        adapter=PaperAdapter(),
        strategies=[Stage0DemoStrategy()],
        state=state,
    )
    await w.setup()
    yield w
    await ledger.dispose()


@pytest.mark.asyncio
async def test_dashboard_and_status_endpoints(worker) -> None:
    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        dash = await client.get("/")
        assert dash.status_code == 200
        assert "Autonomous Trading Worker" in dash.text
        assert "text/html" in dash.headers.get("content-type", "")

        health = await client.get("/health")
        assert health.json()["status"] == "ok"

        status = await client.get("/status")
        body = status.json()
        assert body["mode"] == "paper"
        assert "kill_switch" in body

        risk = await client.get("/risk")
        assert "graduation" in risk.json()
        assert "daily_pnl_usd" in risk.json()

        intents = await client.get("/intents")
        assert "intents" in intents.json()

        positions = await client.get("/positions")
        assert "positions" in positions.json()

        portfolio = await client.get("/portfolio")
        assert portfolio.status_code == 200
        pbody = portfolio.json()
        assert "watchlist" in pbody
        assert "overlap" in pbody
        assert "stale" in pbody
        assert "live_feeds" in pbody
        # Default watchlist seeded when agent-state not mounted
        symbols = {w["symbol"] for w in pbody["watchlist"]}
        assert "VOO" in symbols or "IBIT" in symbols or len(symbols) >= 1

        journal = await client.get("/journal")
        assert journal.status_code == 200
        jbody = journal.json()
        assert "records" in jbody
        assert "enabled" in jbody


@pytest.mark.asyncio
async def test_admin_reset_requires_bearer_in_cloud(worker) -> None:
    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    worker.risk.trip_kill_switch()
    await worker.ledger.set_kill_switch(True, "test")
    worker.state.kill_switch_active = True

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unauth = await client.post("/admin/reset-kill-switch")
        assert unauth.status_code == 401

        bad = await client.post(
            "/admin/reset-kill-switch",
            headers={"Authorization": "Bearer wrong"},
        )
        assert bad.status_code == 401

        ok = await client.post(
            "/admin/reset-kill-switch",
            headers={"Authorization": "Bearer secret-token"},
        )
        assert ok.status_code == 200
        assert ok.json()["ok"] is True
    assert worker.risk.kill_switch_active is False


@pytest.mark.asyncio
async def test_admin_rejects_missing_token_config_in_cloud(tmp_path) -> None:
    db = tmp_path / "cloud.db"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=f"sqlite+aiosqlite:///{db}",
        admin_api_token="",
        cloud_mode=True,
    )
    ledger = Ledger(settings.database_url)
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        adapter=PaperAdapter(),
        strategies=[Stage0DemoStrategy()],
    )
    await worker.setup()
    app = create_app(worker.state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/admin/reset-kill-switch")
        assert resp.status_code == 403
    await ledger.dispose()


@pytest.mark.asyncio
async def test_alert_notifier_posts_webhook() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.read().decode())
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    notifier = AlertNotifier(
        "https://hooks.example.com/trading",
        client=client,
        enabled=True,
    )
    assert await notifier.circuit_breaker("daily_loss_limit") is True
    assert await notifier.graduation("stage0_kalshi", trade_count=20) is True
    assert await notifier.adapter_errors("okx_us", 5) is True
    assert len(seen) == 3
    assert "circuit_breaker" in seen[0]
    await notifier.aclose()


@pytest.mark.asyncio
async def test_alert_notifier_noop_without_url() -> None:
    notifier = AlertNotifier(None, enabled=True)
    assert await notifier.send("x", "y") is False
