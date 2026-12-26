"""Platform attribution for paper positions and dashboard filters."""

from __future__ import annotations

from decimal import Decimal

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

from trading_worker.api import _platform_summary, create_app
from trading_worker.platform_attr import (
    PLATFORM_IDS,
    attribute_platform,
    enrich_row,
    filter_feeds_for_platform,
)
from trading_worker.runner import AutonomousWorker, WorkerState
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy


def test_attribute_by_strategy_id() -> None:
    assert attribute_platform(strategy_id="stage0_kalshi")["platform"] == "kalshi"
    assert attribute_platform(strategy_id="stage0_polymarket_us")["platform"] == "polymarket_us"
    assert attribute_platform(strategy_id="stage0_okx_crypto")["platform"] == "okx_us"
    assert attribute_platform(strategy_id="stage0_public_rebalance")["platform"] == "public"


def test_attribute_demo_symbols() -> None:
    assert attribute_platform(symbol="KXETHD-DEMO")["platform"] == "kalshi"
    assert attribute_platform(symbol="PMUS-DEMO")["platform"] == "polymarket_us"
    assert attribute_platform(strategy_id="stage0_demo", symbol="KXETHD-DEMO")["platform"] == "kalshi"


def test_attribute_symbol_heuristics() -> None:
    assert attribute_platform(symbol="KXBTCD-26MAR")["platform"] == "kalshi"
    assert attribute_platform(symbol="BTC-USD")["platform"] == "okx_us"
    assert attribute_platform(symbol="SPY")["platform"] == "public"
    assert attribute_platform(symbol="PMUS-will-something-long")["platform"] == "polymarket_us"


def test_unattributed_when_ambiguous() -> None:
    meta = attribute_platform(strategy_id=None, symbol="ZZZ", venue="paper")
    assert meta["platform"] == "unattributed"
    assert meta["attribution"] == "unattributed"


def test_enrich_and_feed_filter() -> None:
    row = enrich_row({"symbol": "KXETHD-DEMO", "venue": "paper"})
    assert row["platform"] == "kalshi"
    feeds = filter_feeds_for_platform(
        {"feeds": {"kalshi": {"ok": True}, "okx": {"ok": False}}, "enabled": True},
        "kalshi",
    )
    assert list(feeds["feeds"].keys()) == ["kalshi"]
    assert feeds["enabled"] is True


def test_platform_ids_match_dashboard_tabs() -> None:
    assert PLATFORM_IDS == ("kalshi", "polymarket_us", "okx_us", "public")


@pytest.mark.asyncio
async def test_positions_and_platforms_api_attribution(tmp_path) -> None:
    db = tmp_path / "plat.db"
    url = f"sqlite+aiosqlite:///{db}"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=url,
        starting_paper_equity_usd=Decimal(1000),
        live_enabled=False,
        live_feeds_enabled=False,
    )
    ledger = Ledger(url)
    state = WorkerState()
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        adapter=PaperAdapter(starting_cash_usd=Decimal(1000)),
        strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")],
        state=state,
    )
    await worker.setup()

    intent = OrderIntent(
        strategy_id="stage0_kalshi",
        venue=Venue.PAPER,
        symbol="KXETHD-DEMO",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal("5"),
        limit_price=Decimal("0.40"),
        outcome=BinaryOutcome.YES,
        mode=ExecutionMode.PAPER,
    )
    await ledger.save_order_intent(intent)
    await ledger.save_fill(
        Fill(
            order_id=intent.id,
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            side=OrderSide.BUY,
            quantity=Decimal("5"),
            price=Decimal("0.40"),
            fee_usd=Decimal("0"),
            mode=ExecutionMode.PAPER,
        )
    )
    await ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            quantity=Decimal("5"),
            avg_cost=Decimal("0.40"),
            market_value=Decimal("2.00"),
            outcome=BinaryOutcome.YES,
            mode=ExecutionMode.PAPER,
        )
    )

    # Ambiguous open position with no strategy trail.
    await ledger.upsert_position(
        Position(
            venue=Venue.PAPER,
            symbol="WEIRD-TICKER",
            asset_class=AssetClass.EQUITY,
            quantity=Decimal("1"),
            avg_cost=Decimal("1"),
            market_value=Decimal("1"),
            mode=ExecutionMode.PAPER,
        )
    )

    app = create_app(state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        all_pos = await client.get("/positions")
        body = all_pos.json()
        assert body["source"] in ("ledger", "adapter")
        platforms = {p["symbol"]: p["platform"] for p in body["positions"]}
        assert platforms.get("KXETHD-DEMO") == "kalshi"
        # Orphan stays Unattributed (no strategy trail, no reliable heuristic).
        assert platforms.get("WEIRD-TICKER") == "unattributed"

        kalshi = await client.get("/positions", params={"platform": "kalshi"})
        kbody = kalshi.json()
        assert all(p["platform"] == "kalshi" for p in kbody["positions"])
        assert any(p["symbol"] == "KXETHD-DEMO" for p in kbody["positions"])

        intents = await client.get("/intents")
        assert any(
            i["platform"] == "kalshi" and i["strategy_id"] == "stage0_kalshi"
            for i in intents.json()["intents"]
        )

        ready = await client.get("/readiness")
        for row in ready.json()["strategies"]:
            assert "platform" in row

        plats = await client.get("/platforms")
        pdata = plats.json()
        assert [p["id"] for p in pdata["platforms"]] == [
            "all",
            "kalshi",
            "polymarket_us",
            "okx_us",
            "public",
        ]
        assert pdata["summaries"]["kalshi"]["live"] is False
        assert pdata["summaries"]["kalshi"]["live_locked"] is True
        assert pdata["summaries"]["kalshi"]["open_positions"] >= 1
        # stage0_kalshi is wired even when readiness ticks are 0.
        assert "none wired" not in pdata["summaries"]["kalshi"]["strategy_status"]
        assert "ready" in pdata["summaries"]["kalshi"]["strategy_status"]
        assert pdata["realized_pnl_available"] is True
        assert pdata["summaries"]["kalshi"]["realized_pnl_available"] is True
        assert pdata["summaries"]["kalshi"]["realized_pnl_usd"] is not None

        html = await client.get("/")
        text = html.text
        assert 'data-platform="all"' in text
        assert 'data-platform="kalshi"' in text
        assert 'data-platform="polymarket_us"' in text
        assert 'data-platform="okx_us"' in text
        assert 'data-platform="public"' in text
        assert "/intel?limit=100&movers=50" in text
        # Visible labels must not use em dashes; sanitizer JS may still mention the char.
        assert "Paper Trading Desk" in text
        assert "—" not in text.split("<script>")[0]
        assert "per-platform risk" not in text.lower()
        assert "Engage Kill Switch" in text
        assert 'data-view="overview"' in text
        assert 'data-view="positions"' in text
        assert "Unlock controls" in text
        assert "id=\"v-equity\"" in text
        assert "no prediction-market intel" in text
        assert "Never reuse the global flag" in text
        assert "market_value == null" in text or "have no market value" in text


def test_platform_summary_excludes_null_market_value() -> None:
    summary = _platform_summary(
        platform="kalshi",
        positions=[
            {
                "platform": "kalshi",
                "symbol": "KX-A",
                "quantity": "10",
                "avg_cost": "0.40",
                "market_value": "3.50",
            },
            {
                "platform": "kalshi",
                "symbol": "KX-B",
                "quantity": "5",
                "avg_cost": "0.50",
                "market_value": None,
            },
        ],
        readiness_rows=[],
        feed_health={},
        venue_live_flags={},
        strategy_errors={},
        realized_by_platform={"kalshi": Decimal("0")},
        realized_available=True,
    )
    # Only the valued position contributes; null MV is not treated as $0.
    assert Decimal(summary["exposure_usd"]) == Decimal("3.50")
    assert Decimal(summary["unrealized_pnl_usd"]) == Decimal("3.50") - Decimal("4.00")
    assert summary["unvalued_positions"] == 1
    assert summary["exposure_complete"] is False
    assert summary["open_positions"] == 2


@pytest.mark.asyncio
async def test_platforms_realized_reconciles_to_global(tmp_path) -> None:
    """Platform realized + unattributed must equal /status realized_pnl_usd."""
    db = tmp_path / "recon.db"
    url = f"sqlite+aiosqlite:///{db}"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=url,
        starting_paper_equity_usd=Decimal(1000),
        live_enabled=False,
        live_feeds_enabled=False,
    )
    ledger = Ledger(url)
    await ledger.create_tables()
    state = WorkerState()
    # Seed buys with fees on two platforms (open-only → negative realized = -fees).
    for sid, symbol, fee in (
        ("stage0_kalshi", "KXRECON", Decimal("0.12")),
        ("stage0_polymarket_us", "PMUS-RECON", Decimal("0.08")),
    ):
        intent = OrderIntent(
            strategy_id=sid,
            venue=Venue.PAPER,
            symbol=symbol,
            asset_class=AssetClass.BINARY_EVENT,
            side=OrderSide.BUY,
            quantity=Decimal("5"),
            limit_price=Decimal("0.50"),
            outcome=BinaryOutcome.YES,
            mode=ExecutionMode.PAPER,
        )
        await ledger.save_order_intent(intent)
        await ledger.save_fill(
            Fill(
                order_id=intent.id,
                venue=Venue.PAPER,
                symbol=symbol,
                side=OrderSide.BUY,
                quantity=Decimal("5"),
                price=Decimal("0.50"),
                fee_usd=fee,
                mode=ExecutionMode.PAPER,
            )
        )
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        adapter=PaperAdapter(starting_cash_usd=Decimal(1000)),
        strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")],
        state=state,
    )
    await worker.setup()
    # Persist the ledger-backed global figure both endpoints resolve from.
    await ledger.upsert_worker_state(
        cash_usd=Decimal("997"),
        equity_usd=Decimal("999.80"),
        realized_pnl_usd=Decimal("-0.20"),
        unrealized_pnl_usd=Decimal("0"),
        peak_equity_usd=Decimal("1000"),
        drawdown_pct=Decimal("0"),
        loops_completed=1,
        kill_switch_active=False,
        kill_switch_reason=None,
        mode=ExecutionMode.PAPER,
    )
    # Simulate cold memory: in-RAM realized is still 0 until resolved from ledger.
    state.realized_pnl_usd = Decimal("0")

    app = create_app(state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status = (await client.get("/status")).json()
        plats = (await client.get("/platforms")).json()
        global_r = Decimal(str(status["realized_pnl_usd"]))
        assert global_r == Decimal("-0.20")
        assert status["realized_pnl_source"] == "worker_state"
        assert plats["realized_pnl_source"] == "worker_state"
        assert Decimal(str(plats["realized_pnl_global_usd"])) == global_r
        assert plats["realized_pnl_available"] is True
        kalshi_r = Decimal(str(plats["summaries"]["kalshi"]["realized_pnl_usd"]))
        pmus_r = Decimal(str(plats["summaries"]["polymarket_us"]["realized_pnl_usd"]))
        unattr = Decimal(str(plats["realized_pnl_unattributed_usd"]))
        okx_r = Decimal(str(plats["summaries"]["okx_us"]["realized_pnl_usd"]))
        pub_r = Decimal(str(plats["summaries"]["public"]["realized_pnl_usd"]))
        assert kalshi_r == Decimal("-0.12")
        assert pmus_r == Decimal("-0.08")
        assert kalshi_r + pmus_r + okx_r + pub_r + unattr == global_r
        assert Decimal(str(plats["realized_pnl_total_usd"])) == global_r

        intel_all = (await client.get("/intel", params={"limit": 100, "movers": 50})).json()
        assert intel_all["has_prediction_intel"] is True
        intel_okx = (
            await client.get("/intel", params={"limit": 100, "movers": 50, "platform": "okx_us"})
        ).json()
        assert intel_okx["has_prediction_intel"] is False
        assert intel_okx["empty_note"]
        assert intel_okx["snapshot_count"] == 0


@pytest.mark.asyncio
async def test_readiness_platform_flag_uses_filtered_strategies(tmp_path) -> None:
    """Filtered readiness must not inherit another platform's ready_for_live."""
    db = tmp_path / "ready.db"
    url = f"sqlite+aiosqlite:///{db}"
    settings = PlatformSettings(
        execution_mode=ExecutionMode.PAPER,
        database_url=url,
        starting_paper_equity_usd=Decimal(1000),
        live_enabled=False,
        live_feeds_enabled=False,
    )
    ledger = Ledger(url)
    await ledger.create_tables()
    state = WorkerState()
    state.loops_completed = 100
    state.active_strategies = ["stage0_kalshi", "stage0_okx_crypto"]
    worker = AutonomousWorker(
        settings=settings,
        ledger=ledger,
        risk_engine=RiskEngine(RiskConfig(live_enabled=False)),
        adapter=PaperAdapter(starting_cash_usd=Decimal(1000)),
        strategies=[Stage0DemoStrategy(mode=ExecutionMode.PAPER, symbol="KXETHD-DEMO")],
        state=state,
    )
    await worker.setup()
    state.loops_completed = 100
    state.active_strategies = ["stage0_kalshi", "stage0_okx_crypto"]
    state.kill_switch_active = False

    # Enough kalshi fills/ticks so readiness can become ready when gates pass.
    for i in range(12):
        intent = OrderIntent(
            strategy_id="stage0_kalshi",
            venue=Venue.PAPER,
            symbol=f"KXREADY-{i}",
            asset_class=AssetClass.BINARY_EVENT,
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            limit_price=Decimal("0.40"),
            outcome=BinaryOutcome.YES,
            mode=ExecutionMode.PAPER,
        )
        await ledger.save_order_intent(intent)
        await ledger.save_fill(
            Fill(
                order_id=intent.id,
                venue=Venue.PAPER,
                symbol=intent.symbol,
                side=OrderSide.BUY,
                quantity=Decimal("1"),
                price=Decimal("0.40"),
                fee_usd=Decimal("0"),
                mode=ExecutionMode.PAPER,
            )
        )
    # Fake ticks via strategy_readiness gates: ticks_completed comes from loops.
    # strategy_readiness uses loops_completed for ticks; fills from ledger.
    # Also need expectancy/drawdown gates: closed trades optional if min_expectancy 0.
    # ready_for_live needs min_ticks=50 and min_fills=10 — loops=100, fills=12 for kalshi.

    app = create_app(state, worker)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        all_ready = (await client.get("/readiness")).json()
        kalshi_rows = [
            r for r in all_ready["strategies"] if r.get("platform") == "kalshi"
        ]
        okx_rows = [
            r for r in all_ready["strategies"] if r.get("platform") == "okx_us"
        ]
        assert kalshi_rows and kalshi_rows[0]["ready_for_live"] is True
        assert not okx_rows or okx_rows[0]["ready_for_live"] is False

        okx = (await client.get("/readiness", params={"platform": "okx_us"})).json()
        assert okx["platform"] == "okx_us"
        assert okx["platform_ready"] is False
        assert all(r.get("platform") == "okx_us" for r in okx["strategies"])

        kalshi = (await client.get("/readiness", params={"platform": "kalshi"})).json()
        assert kalshi["platform"] == "kalshi"
        assert kalshi["platform_ready"] is True
