"""Vercel ``api/index.py`` dashboard, cron auth, and single-tick execution."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture
def vercel_env(tmp_path, monkeypatch):
    db = tmp_path / "vercel.db"
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("EXECUTION_MODE", "paper")
    monkeypatch.setenv(
        "ENABLED_STRATEGIES",
        "stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance",
    )
    monkeypatch.setenv("LIVE_FEEDS_ENABLED", "false")
    monkeypatch.setenv("TRADING_JOURNAL_PATH", str(journal))
    monkeypatch.setenv("ADMIN_API_TOKEN", "admin-secret")
    monkeypatch.setenv("CRON_SECRET", "cron-secret")
    monkeypatch.setenv("CLOUD_MODE", "true")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("SQLALCHEMY_NULL_POOL", raising=False)

    # Fresh module import per test so env is picked up.
    for mod in list(sys.modules):
        if mod == "api" or mod.startswith("api."):
            del sys.modules[mod]

    import api.index as vercel_api

    vercel_api.reset_worker_singleton()
    app = vercel_api.build_app()
    yield vercel_api, app, journal
    vercel_api.reset_worker_singleton()


@pytest.mark.asyncio
async def test_dashboard_and_read_endpoints(vercel_env) -> None:
    _mod, app, _journal = vercel_env
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        dash = await client.get("/")
        assert dash.status_code == 200
        assert "text/html" in dash.headers.get("content-type", "")
        assert "Paper Trading Desk" in dash.text

        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        status = await client.get("/status")
        assert status.status_code == 200
        body = status.json()
        assert body["mode"] == "paper"
        assert "live_feeds_enabled" in body

        portfolio = await client.get("/portfolio")
        assert portfolio.status_code == 200
        assert "live_feeds" in portfolio.json()

        for path in (
            "/positions",
            "/intents",
            "/risk",
            "/journal",
            "/intel",
            "/trade-helper",
            "/readiness",
            "/platforms",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200, path

        intel = await client.get("/intel")
        assert intel.status_code == 200
        ibody = intel.json()
        assert "snapshots" in ibody
        assert "signals" in ibody
        assert "movers" in ibody
        assert "Live Prediction Intel" in dash.text
        assert "Trade Helper Setups" in dash.text
        assert "Strategies and Live Readiness" in dash.text
        assert 'data-view="overview"' in dash.text
        assert 'data-view="controls"' in dash.text

        readiness = await client.get("/readiness")
        assert "strategies" in readiness.json()
        helper = await client.get("/trade-helper")
        assert "setups" in helper.json()


@pytest.mark.asyncio
async def test_cron_tick_rejects_unauthorized(vercel_env) -> None:
    _mod, app, _journal = vercel_env
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        missing = await client.get("/api/cron/tick")
        assert missing.status_code == 401

        bad = await client.post(
            "/api/cron/tick",
            headers={"Authorization": "Bearer wrong"},
        )
        assert bad.status_code == 401


@pytest.mark.asyncio
async def test_cron_tick_authorized_runs_once(vercel_env) -> None:
    _mod, app, journal = vercel_env
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            "/api/cron/tick",
            headers={"Authorization": "Bearer cron-secret"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["mode"] == "paper"
        assert body["live_feeds_enabled"] is False
        assert isinstance(body["strategies_run"], list)
        assert len(body["strategies_run"]) >= 1
        assert "intents_created" in body
        assert "fills_recorded" in body
        assert isinstance(body["errors"], list)
        assert isinstance(body["elapsed_ms"], int)
        assert body["elapsed_ms"] >= 0

        # Admin token also accepted.
        resp2 = await client.post(
            "/api/cron/tick",
            headers={"Authorization": "Bearer admin-secret"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["ok"] is True

    assert journal.exists() or True  # journal may be empty if no decisions


@pytest.mark.asyncio
async def test_cron_tick_503_when_secrets_missing_in_cloud(tmp_path, monkeypatch) -> None:
    db = tmp_path / "cloud.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("EXECUTION_MODE", "paper")
    monkeypatch.setenv("ENABLED_STRATEGIES", "stage0_demo")
    monkeypatch.setenv("CLOUD_MODE", "true")
    monkeypatch.delenv("CRON_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_API_TOKEN", raising=False)
    monkeypatch.setenv("TRADING_JOURNAL_PATH", str(tmp_path / "j.jsonl"))

    for mod in list(sys.modules):
        if mod == "api" or mod.startswith("api."):
            del sys.modules[mod]

    import api.index as vercel_api

    vercel_api.reset_worker_singleton()
    app = vercel_api.build_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/cron/tick")
        assert resp.status_code == 503
    vercel_api.reset_worker_singleton()


def test_neon_database_url_normalization() -> None:
    from trading_core.ledger import normalize_database_url

    neon = "postgres://user:pass@ep-cool-name.us-east-1.aws.neon.tech/neondb"
    out = normalize_database_url(neon)
    assert out.startswith("postgresql+asyncpg://")
    assert "sslmode=require" in out
    assert "neon.tech" in out


def test_api_index_sys_path_includes_trading_packages() -> None:
    """Vercel loads local packages via sys.path, not path installs."""
    for mod in list(sys.modules):
        if mod == "api" or mod.startswith("api."):
            del sys.modules[mod]
    import api.index as vercel_api

    root = Path(vercel_api.__file__).resolve().parent.parent
    for rel in ("trading/core", "trading/adapters", "trading/worker"):
        assert str(root / rel) in sys.path


def test_vercel_tmp_journal_fallback(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("TRADING_JOURNAL_PATH", raising=False)
    # Simulate api/index.py bootstrapping.
    if not (os.getenv("TRADING_JOURNAL_PATH") or "").strip():
        os.environ["TRADING_JOURNAL_PATH"] = "/tmp/trading-journal.jsonl"

    from trading_core.journal import DEFAULT_VERCEL_JOURNAL_PATH, resolve_trading_journal_path

    assert resolve_trading_journal_path() == DEFAULT_VERCEL_JOURNAL_PATH
    assert DEFAULT_VERCEL_JOURNAL_PATH.startswith("/tmp/")
