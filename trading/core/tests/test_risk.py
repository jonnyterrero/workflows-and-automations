"""Risk engine circuit-breaker coverage."""

from __future__ import annotations

from decimal import Decimal

from trading_core.config import DEFAULT_PROTECTED_SYMBOLS, RiskConfig
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)
from trading_core.risk import RiskEngine, SimplePortfolio, StrategyStats


def _intent(**kwargs) -> OrderIntent:
    base = dict(
        strategy_id="t",
        venue=Venue.PAPER,
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        limit_price=Decimal("100"),
        expected_edge_pct=Decimal("2.0"),
        mode=ExecutionMode.PAPER,
    )
    base.update(kwargs)
    return OrderIntent(**base)


def test_position_sizing_pct_and_stage1_ceiling() -> None:
    engine = RiskEngine(
        RiskConfig(max_position_pct_equity=Decimal("5"), stage1_max_order_usd=Decimal("50"))
    )
    # Equity $1000 → 5% = $50, ceiling $50 → max notional 50 → qty 0.5 at $100
    portfolio = SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000"))
    verdict = engine.evaluate(_intent(quantity=Decimal("10")), portfolio)
    assert verdict.approved
    assert verdict.sized_notional_usd == Decimal("50")
    assert verdict.sized_quantity == Decimal("0.5")


def test_stage0_zero_equity_allowed_in_paper() -> None:
    engine = RiskEngine(RiskConfig(stage0_allow_zero_equity=True))
    portfolio = SimplePortfolio(equity_usd=Decimal("0"), peak_equity_usd=Decimal("0"))
    verdict = engine.evaluate(_intent(mode=ExecutionMode.PAPER, quantity=Decimal("5")), portfolio)
    assert verdict.approved
    assert verdict.sized_quantity == Decimal("1")


def test_daily_loss_trips_kill_switch() -> None:
    engine = RiskEngine(RiskConfig(daily_loss_limit_usd=Decimal("30"), daily_loss_limit_pct=Decimal("3")))
    portfolio = SimplePortfolio(
        equity_usd=Decimal("1000"),
        peak_equity_usd=Decimal("1000"),
        daily_pnl_usd=Decimal("-30"),
    )
    verdict = engine.evaluate(_intent(), portfolio)
    assert not verdict.approved
    assert verdict.kill_switch_active
    assert engine.kill_switch_active
    # Subsequent orders blocked even if pnl recovers view
    portfolio2 = SimplePortfolio(
        equity_usd=Decimal("1000"),
        peak_equity_usd=Decimal("1000"),
        daily_pnl_usd=Decimal("0"),
    )
    blocked = engine.evaluate(_intent(), portfolio2)
    assert not blocked.approved
    assert "kill_switch_active" in blocked.reasons[0]


def test_drawdown_kill_switch() -> None:
    engine = RiskEngine(RiskConfig(max_drawdown_pct=Decimal("15")))
    portfolio = SimplePortfolio(
        equity_usd=Decimal("800"),
        peak_equity_usd=Decimal("1000"),  # 20% DD
        daily_pnl_usd=Decimal("0"),
    )
    verdict = engine.evaluate(_intent(), portfolio)
    assert not verdict.approved
    assert verdict.kill_switch_active


def test_kill_switch_requires_explicit_reset() -> None:
    engine = RiskEngine()
    engine.trip_kill_switch()
    assert not engine.evaluate(
        _intent(),
        SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000")),
    ).approved
    engine.reset_kill_switch()
    assert engine.evaluate(
        _intent(),
        SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000")),
    ).approved


def test_protected_positions_block_sells() -> None:
    engine = RiskEngine(RiskConfig(protected_symbols=DEFAULT_PROTECTED_SYMBOLS))
    portfolio = SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000"))
    sell = _intent(side=OrderSide.SELL, symbol="NVDA", quantity=Decimal("1"))
    verdict = engine.evaluate(sell, portfolio)
    assert not verdict.approved
    assert "protected_position" in verdict.reasons[0]

    # Buy of protected symbol is allowed
    buy = _intent(side=OrderSide.BUY, symbol="NVDA", quantity=Decimal("0.1"))
    assert engine.evaluate(buy, portfolio).approved


def test_crypto_fee_edge_floor_ten_percent() -> None:
    engine = RiskEngine(RiskConfig(crypto_min_edge_pct=Decimal("10")))
    portfolio = SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000"))
    weak = _intent(
        symbol="BTC-USD",
        asset_class=AssetClass.CRYPTO,
        expected_edge_pct=Decimal("5"),
        limit_price=Decimal("95000"),
        quantity=Decimal("0.001"),
    )
    assert not engine.evaluate(weak, portfolio).approved

    strong = _intent(
        symbol="BTC-USD",
        asset_class=AssetClass.CRYPTO,
        expected_edge_pct=Decimal("12"),
        limit_price=Decimal("95000"),
        quantity=Decimal("0.001"),
    )
    assert engine.evaluate(strong, portfolio).approved


def test_live_safety_lock_without_flag() -> None:
    engine = RiskEngine(RiskConfig(live_enabled=False))
    portfolio = SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000"))
    live = _intent(mode=ExecutionMode.LIVE)
    verdict = engine.evaluate(live, portfolio)
    assert not verdict.approved
    assert "live_safety_lock" in verdict.reasons[0]


def test_graduation_gate_for_live() -> None:
    engine = RiskEngine(
        RiskConfig(
            live_enabled=True,
            graduation_min_trades=20,
            graduation_min_expectancy_usd=Decimal("0"),
            graduation_max_drawdown_pct=Decimal("10"),
        )
    )
    portfolio = SimplePortfolio(equity_usd=Decimal("1000"), peak_equity_usd=Decimal("1000"))
    live = _intent(mode=ExecutionMode.LIVE)

    fail = engine.evaluate(
        live,
        portfolio,
        strategy_stats=StrategyStats(trade_count=5, net_expectancy_usd=Decimal("1")),
    )
    assert not fail.approved
    assert any("graduation" in r for r in fail.reasons)

    ok = engine.evaluate(
        live,
        portfolio,
        strategy_stats=StrategyStats(
            trade_count=25,
            net_expectancy_usd=Decimal("0.5"),
            max_drawdown_pct=Decimal("5"),
        ),
    )
    assert ok.approved


def test_ibit_plus_crypto_overlap_cap() -> None:
    from trading_core.risk import SymbolExposure

    engine = RiskEngine(
        RiskConfig(crypto_min_edge_pct=Decimal("10")),
        max_crypto_combined_pct=Decimal("10"),
    )
    # Existing IBIT 8% + BTC 5% = 13% already over; new BTC buy must reject
    portfolio = SimplePortfolio(
        equity_usd=Decimal("10000"),
        peak_equity_usd=Decimal("10000"),
        exposures=[
            SymbolExposure(symbol="IBIT", notional_usd=Decimal("800"), venue="public"),
            SymbolExposure(symbol="BTC-USD", notional_usd=Decimal("500"), venue="okx_us"),
        ],
    )
    buy = _intent(
        symbol="ETH-USD",
        asset_class=AssetClass.CRYPTO,
        expected_edge_pct=Decimal("12"),
        limit_price=Decimal("3500"),
        quantity=Decimal("0.01"),
    )
    verdict = engine.evaluate(buy, portfolio)
    assert not verdict.approved
    assert any("crypto_overlap_cap" in r for r in verdict.reasons)

    # Under cap: IBIT 3% only
    under = SimplePortfolio(
        equity_usd=Decimal("10000"),
        peak_equity_usd=Decimal("10000"),
        exposures=[
            SymbolExposure(symbol="IBIT", notional_usd=Decimal("300"), venue="public"),
        ],
    )
    ok = engine.evaluate(buy, under)
    assert ok.approved
    assert any("crypto_overlap" in r for r in ok.reasons)


def test_voo_qqqm_smh_overlap_warning() -> None:
    from trading_core.risk import SymbolExposure

    engine = RiskEngine(
        RiskConfig(equity_min_edge_pct=Decimal("0.5")),
        max_tech_semi_overlap_pct=Decimal("50"),
    )
    # Existing VOO+QQQM+SMH = 60% → warning note but still approve (soft)
    portfolio = SimplePortfolio(
        equity_usd=Decimal("10000"),
        peak_equity_usd=Decimal("10000"),
        exposures=[
            SymbolExposure(symbol="VOO", notional_usd=Decimal("3000"), venue="public"),
            SymbolExposure(symbol="QQQM", notional_usd=Decimal("2000"), venue="public"),
            SymbolExposure(symbol="SMH", notional_usd=Decimal("1000"), venue="public"),
        ],
    )
    buy = _intent(
        symbol="SMH",
        asset_class=AssetClass.EQUITY,
        expected_edge_pct=Decimal("2"),
        limit_price=Decimal("250"),
        quantity=Decimal("1"),
    )
    verdict = engine.evaluate(buy, portfolio)
    assert verdict.approved
    assert any("tech_semi_overlap_warning" in r for r in verdict.reasons)

    summary = engine.overlap_summary(portfolio)
    assert summary["tech_semi_overlap_pct"] == Decimal("60")
    assert summary["crypto_combined_pct"] == Decimal("0")
