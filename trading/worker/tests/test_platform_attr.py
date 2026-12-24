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

from trading_worker.api import create_app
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

        html = await client.get("/")
        text = html.text
        assert 'data-platform="all"' in text
        assert 'data-platform="kalshi"' in text
        assert 'data-platform="polymarket_us"' in text
        assert 'data-platform="okx_us"' in text
        assert 'data-platform="public"' in text
        # Visible labels must not use em dashes; sanitizer JS may still mention the char.
        assert "Autonomous Trading Worker" in text
        assert "—" not in text.split("<script>")[0]
        assert "per-platform risk" not in text.lower()
        assert "Engage kill switch" in text
        assert "id=\"v-equity\"" in text
