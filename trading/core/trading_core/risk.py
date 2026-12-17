"""Autonomous risk & circuit-breaker engine.

Replaces manual per-order approval with hard programmatic guardrails for
Stage 0 (paper/demo) and Stage 1 (small-account live) autonomous execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from trading_core.config import RiskConfig
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    RiskVerdict,
)


class PortfolioSnapshot(Protocol):
    equity_usd: Decimal
    peak_equity_usd: Decimal
    daily_pnl_usd: Decimal
    closed_trade_count: int
    net_expectancy_usd: Decimal
    realized_max_drawdown_pct: Decimal


@dataclass
class SimplePortfolio:
    """In-memory / ledger-backed portfolio view for risk checks."""

    equity_usd: Decimal = Decimal("0")
    peak_equity_usd: Decimal = Decimal("0")
    daily_pnl_usd: Decimal = Decimal("0")
    closed_trade_count: int = 0
    net_expectancy_usd: Decimal = Decimal("0")
    realized_max_drawdown_pct: Decimal = Decimal("0")
    open_symbols: set[str] = field(default_factory=set)


@dataclass
class StrategyStats:
    """Graduation metrics for Stage 0 → Stage 1 LIVE unlock."""

    trade_count: int = 0
    net_expectancy_usd: Decimal = Decimal("0")
    max_drawdown_pct: Decimal = Decimal("0")


class RiskEngine:
    """Hard guardrails: sizing, loss limits, fee floors, protected sells, LIVE lock."""

    def __init__(
        self,
        config: RiskConfig | None = None,
        *,
        kill_switch_active: bool = False,
    ) -> None:
        self.config = config or RiskConfig()
        self._kill_switch_active = kill_switch_active

    @property
    def kill_switch_active(self) -> bool:
        return self._kill_switch_active

    def trip_kill_switch(self) -> None:
        self._kill_switch_active = True

    def reset_kill_switch(self) -> None:
        """Explicit operator reset — never auto-clears after a trip."""
        self._kill_switch_active = False

    def evaluate(
        self,
        intent: OrderIntent,
        portfolio: PortfolioSnapshot | SimplePortfolio,
        *,
        strategy_stats: StrategyStats | None = None,
        quote_fee_bps: Decimal | None = None,
    ) -> RiskVerdict:
        reasons: list[str] = []

        # --- Kill switch (persisted externally; blocks all new orders) ---
        if self._kill_switch_active:
            return RiskVerdict.reject(
                intent.id,
                "kill_switch_active: new orders blocked until explicit reset",
                kill_switch_active=True,
            )

        # --- Daily loss + max drawdown circuit breakers ---
        daily_limit = self._effective_daily_loss_limit(portfolio.equity_usd)
        if portfolio.daily_pnl_usd <= -daily_limit:
            self.trip_kill_switch()
            return RiskVerdict.reject(
                intent.id,
                f"daily_loss_limit: pnl={portfolio.daily_pnl_usd} limit=-{daily_limit}",
                kill_switch_active=True,
            )

        drawdown_pct = self._current_drawdown_pct(portfolio)
        if drawdown_pct >= self.config.max_drawdown_pct:
            self.trip_kill_switch()
            return RiskVerdict.reject(
                intent.id,
                f"max_drawdown: {drawdown_pct}% >= {self.config.max_drawdown_pct}%",
                kill_switch_active=True,
            )

        # --- LIVE safety lock + graduation gates ---
        live_check = self._check_live_safety(intent, strategy_stats)
        if live_check is not None:
            return live_check

        # --- Protected positions blocklist (never sell) ---
        if intent.side == OrderSide.SELL:
            symbol = intent.symbol.upper()
            if symbol in self.config.protected_symbols:
                return RiskVerdict.reject(
                    intent.id,
                    f"protected_position: refusing to sell {symbol}",
                )

        # --- Edge-over-fees / spread filter ---
        edge_check = self._check_edge(intent, quote_fee_bps)
        if edge_check is not None:
            return edge_check

        # --- Dynamic % equity sizing + Stage 1 dollar ceiling ---
        sized_qty, sized_notional, size_notes = self._size_order(intent, portfolio)
        if sized_qty <= 0:
            return RiskVerdict.reject(
                intent.id,
                *size_notes,
            )
        reasons.extend(size_notes)

        return RiskVerdict.approve(
            intent.id,
            sized_quantity=sized_qty,
            sized_notional_usd=sized_notional,
            notes=reasons or ["ok"],
        )

    def _effective_daily_loss_limit(self, equity: Decimal) -> Decimal:
        if equity <= 0:
            return self.config.daily_loss_limit_usd
        pct_limit = equity * self.config.daily_loss_limit_pct / Decimal("100")
        return min(self.config.daily_loss_limit_usd, pct_limit)

    def _current_drawdown_pct(self, portfolio: PortfolioSnapshot | SimplePortfolio) -> Decimal:
        peak = portfolio.peak_equity_usd or portfolio.equity_usd
        if peak <= 0:
            return portfolio.realized_max_drawdown_pct
        dd = (peak - portfolio.equity_usd) / peak * Decimal("100")
        return max(dd, portfolio.realized_max_drawdown_pct, Decimal("0"))

    def _check_live_safety(
        self,
        intent: OrderIntent,
        strategy_stats: StrategyStats | None,
    ) -> RiskVerdict | None:
        if intent.mode != ExecutionMode.LIVE:
            return None

        if not self.config.live_enabled:
            return RiskVerdict.reject(
                intent.id,
                "live_safety_lock: LIVE mode rejected (set RISK_LIVE_ENABLED=true and "
                "pass Stage 0→1 graduation gates)",
            )

        stats = strategy_stats or StrategyStats()
        failures: list[str] = []
        if stats.trade_count < self.config.graduation_min_trades:
            failures.append(
                f"graduation: need {self.config.graduation_min_trades} trades, "
                f"have {stats.trade_count}"
            )
        if stats.net_expectancy_usd < self.config.graduation_min_expectancy_usd:
            failures.append(
                f"graduation: net expectancy {stats.net_expectancy_usd} "
                f"< {self.config.graduation_min_expectancy_usd}"
            )
        if stats.max_drawdown_pct > self.config.graduation_max_drawdown_pct:
            failures.append(
                f"graduation: max drawdown {stats.max_drawdown_pct}% "
                f"> {self.config.graduation_max_drawdown_pct}%"
            )
        if failures:
            return RiskVerdict.reject(intent.id, *failures)
        return None

    def _check_edge(
        self,
        intent: OrderIntent,
        quote_fee_bps: Decimal | None,
    ) -> RiskVerdict | None:
        min_edge = self.config.min_edge_for_asset(intent.asset_class.value)
        fee_bps = (
            quote_fee_bps
            if quote_fee_bps is not None
            else self.config.fee_threshold_bps(intent.venue)
        )
        fee_pct = fee_bps / Decimal("100")  # bps → percent of notional (approx round-trip/2)
        # Round-trip fee rough: 2 * fee_pct; required edge must clear min_edge and fees
        required = min_edge
        if intent.asset_class == AssetClass.CRYPTO:
            # Preserve the 10% expected-move floor for high-fee crypto
            required = max(min_edge, fee_pct * 2)
        elif fee_pct > 0:
            required = max(min_edge, fee_pct)

        if intent.expected_edge_pct < required:
            return RiskVerdict.reject(
                intent.id,
                f"fee_edge_floor: expected_edge={intent.expected_edge_pct}% "
                f"< required={required}% "
                f"(asset={intent.asset_class.value}, fee_bps={fee_bps})",
            )
        return None

    def _size_order(
        self,
        intent: OrderIntent,
        portfolio: PortfolioSnapshot | SimplePortfolio,
    ) -> tuple[Decimal, Decimal, list[str]]:
        notes: list[str] = []
        equity = portfolio.equity_usd
        price = intent.limit_price
        if price is None or price <= 0:
            return Decimal("0"), Decimal("0"), ["sizing: missing or invalid limit_price"]

        # Stage 0: allow paper/demo with $0 equity (no live capital yet)
        if equity <= 0:
            if (
                self.config.stage0_allow_zero_equity
                and intent.mode in (ExecutionMode.PAPER, ExecutionMode.DEMO)
            ):
                # Tiny starter size for offline validation
                qty = min(intent.quantity, Decimal("1"))
                notional = qty * price
                notes.append("sizing: stage0_zero_equity starter size")
                return qty, notional, notes
            return Decimal("0"), Decimal("0"), ["sizing: equity is zero; refusing order"]

        max_by_pct = equity * self.config.max_position_pct_equity / Decimal("100")
        max_notional = min(max_by_pct, self.config.stage1_max_order_usd)
        requested = intent.quantity * price
        sized_notional = min(requested, max_notional)
        sized_qty = (sized_notional / price).quantize(Decimal("0.00000001"))
        if sized_qty > intent.quantity:
            sized_qty = intent.quantity
            sized_notional = sized_qty * price

        if sized_notional < requested:
            notes.append(
                f"sizing: capped notional {sized_notional} "
                f"(pct_cap={max_by_pct}, stage1_ceil={self.config.stage1_max_order_usd})"
            )
        else:
            notes.append(f"sizing: approved notional {sized_notional}")
        return sized_qty, sized_notional, notes
