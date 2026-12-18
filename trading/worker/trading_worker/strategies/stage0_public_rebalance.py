"""Public.com Stage 0 rebalance — bridge targets → limit OrderIntents.

Consumes trading-intelligence-agent / pilot-engine bridge outputs or static
target ETF allocations and emits limit OrderIntents through
RiskEngine → Ledger → Adapter. Strictly skips protected holdings.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

from trading_adapters.base import VenueAdapter
from trading_core.config import DEFAULT_PROTECTED_SYMBOLS, load_protected_symbols_from_policy
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)
from trading_core.risk import SimplePortfolio

from trading_worker.bridges.intelligence_agent import IntelligenceAgentBridge
from trading_worker.bridges.pilot_engine import PilotEngineBridge

# Default ETF sleeve targets (weights sum ~1.0). Paper-friendly liquid names
# that are NOT in the automated-plan protected set.
DEFAULT_TARGET_ALLOCATIONS: dict[str, Decimal] = {
    "SPY": Decimal("0.40"),
    "QQQ": Decimal("0.30"),
    "IWM": Decimal("0.15"),
    "BND": Decimal("0.15"),
}

DEFAULT_MIN_DRIFT_PCT = Decimal("2.0")
DEFAULT_EQUITY_EDGE_PCT = Decimal("1.0")


class Stage0PublicRebalanceStrategy:
    id = "stage0_public_rebalance"

    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        target_allocations: dict[str, Decimal] | None = None,
        min_drift_pct: Decimal = DEFAULT_MIN_DRIFT_PCT,
        equity_pct_per_order: Decimal = Decimal("2.0"),
        max_intents_per_tick: int = 3,
        protected_symbols: frozenset[str] | None = None,
        bridge_batch: dict[str, Any] | list[Any] | None = None,
        intelligence_signals: list[dict[str, Any]] | None = None,
        targets_path: str | None = None,
    ) -> None:
        self.mode = mode
        self.min_drift_pct = min_drift_pct
        self.equity_pct_per_order = equity_pct_per_order
        self.max_intents_per_tick = max_intents_per_tick
        self.protected_symbols = protected_symbols or load_protected_symbols_from_policy()
        if not self.protected_symbols:
            self.protected_symbols = DEFAULT_PROTECTED_SYMBOLS

        env_targets = os.getenv("PUBLIC_STAGE0_TARGETS")
        path = targets_path or os.getenv("PUBLIC_STAGE0_TARGETS_PATH")
        if target_allocations is not None:
            self.target_allocations = {
                k.upper(): Decimal(str(v)) for k, v in target_allocations.items()
            }
        elif path and Path(path).is_file():
            self.target_allocations = _load_targets_file(Path(path))
        elif env_targets:
            self.target_allocations = _parse_targets_env(env_targets)
        else:
            self.target_allocations = dict(DEFAULT_TARGET_ALLOCATIONS)

        self._bridge_batch = bridge_batch
        self._intelligence_signals = intelligence_signals
        self._ticks = 0

        self._pilot = PilotEngineBridge(
            mode=mode,
            venue=Venue.PUBLIC if mode != ExecutionMode.PAPER else Venue.PAPER,
            protected_symbols=self.protected_symbols,
            require_approval_flag=True,
        )
        self._intel = IntelligenceAgentBridge(
            mode=mode,
            venue=Venue.PUBLIC if mode != ExecutionMode.PAPER else Venue.PAPER,
            min_confidence=0.4,
            min_abs_score=20.0,
        )

    def set_bridge_batch(self, batch: dict[str, Any] | list[Any] | None) -> None:
        self._bridge_batch = batch

    def set_intelligence_signals(self, signals: list[dict[str, Any]] | None) -> None:
        self._intelligence_signals = signals

    async def on_tick(
        self,
        *,
        adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        self._ticks += 1
        intents: list[OrderIntent] = []

        # 1) Prefer explicit pilot-engine / bridge batch when provided.
        if self._bridge_batch is not None:
            prices = await self._price_map(adapter, self._symbols_from_batch(self._bridge_batch))
            intents.extend(
                self._pilot.to_shadow_intents(
                    self._bridge_batch,
                    equity_usd=portfolio.equity_usd,
                    prices=prices,
                )
            )

        # 2) Intelligence-agent signals (optional).
        if self._intelligence_signals:
            prices = await self._price_map(
                adapter,
                [str(s.get("symbol") or s.get("ticker") or "") for s in self._intelligence_signals],
            )
            for intent in self._intel.to_order_intents(
                self._intelligence_signals,
                equity_usd=portfolio.equity_usd,
                prices=prices,
            ):
                # Re-home to Public venue semantics + skip protected sells.
                if intent.side == OrderSide.SELL and intent.symbol.upper() in self.protected_symbols:
                    continue
                remapped = intent.model_copy(
                    update={
                        "strategy_id": self.id,
                        "venue": Venue.PAPER if adapter.venue == Venue.PAPER else Venue.PUBLIC,
                        "asset_class": AssetClass.EQUITY
                        if intent.asset_class != AssetClass.CRYPTO
                        else intent.asset_class,
                    }
                )
                intents.append(remapped)

        # 3) Static / env target ETF drift rebalance.
        if len(intents) < self.max_intents_per_tick:
            drift_intents = await self._drift_rebalance(adapter, portfolio)
            intents.extend(drift_intents)

        # Final filter: protected sells + limit-only + cap count.
        filtered: list[OrderIntent] = []
        for intent in intents:
            if intent.side == OrderSide.SELL and intent.symbol.upper() in self.protected_symbols:
                continue
            if intent.limit_price is None or intent.limit_price <= 0:
                continue
            # Tag strategy id for ledger / graduation.
            filtered.append(
                intent.model_copy(
                    update={
                        "strategy_id": self.id,
                        "mode": self.mode,
                        "venue": Venue.PAPER
                        if adapter.venue == Venue.PAPER
                        else (intent.venue if intent.venue != Venue.PAPER else Venue.PUBLIC),
                    }
                )
            )
            if len(filtered) >= self.max_intents_per_tick:
                break
        return filtered

    async def _drift_rebalance(
        self,
        adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        positions = await adapter.get_positions()
        held: dict[str, Decimal] = {}
        for pos in positions:
            if pos.asset_class not in (AssetClass.EQUITY, AssetClass.CRYPTO):
                continue
            held[pos.symbol.upper()] = pos.quantity

        equity = portfolio.equity_usd if portfolio.equity_usd > 0 else Decimal("1000")
        intents: list[OrderIntent] = []

        for symbol, target_w in self.target_allocations.items():
            sym = symbol.upper()
            if sym in self.protected_symbols:
                continue
            try:
                quote = await adapter.get_quote(sym)
            except Exception:
                continue
            price = quote.mid or quote.last or quote.ask or quote.bid
            if price is None or price <= 0:
                continue

            current_qty = held.get(sym, Decimal(0))
            current_value = current_qty * price
            current_w = (current_value / equity * Decimal("100")) if equity > 0 else Decimal(0)
            target_pct = target_w * Decimal("100") if target_w <= 1 else target_w
            drift = target_pct - current_w
            if abs(drift) < self.min_drift_pct:
                continue

            side = OrderSide.BUY if drift > 0 else OrderSide.SELL
            if side == OrderSide.SELL and sym in self.protected_symbols:
                continue

            budget = equity * self.equity_pct_per_order / Decimal("100")
            budget = min(budget, Decimal("50"), abs(drift) / Decimal("100") * equity)
            qty = (budget / price).quantize(Decimal("0.0001"))
            if qty <= 0:
                continue
            if side == OrderSide.SELL and current_qty > 0:
                qty = min(qty, current_qty)

            limit = quote.ask if side == OrderSide.BUY else quote.bid
            limit = limit or price

            intents.append(
                OrderIntent(
                    strategy_id=self.id,
                    venue=Venue.PAPER if adapter.venue == Venue.PAPER else Venue.PUBLIC,
                    symbol=sym,
                    asset_class=quote.asset_class
                    if quote.asset_class in (AssetClass.EQUITY, AssetClass.CRYPTO)
                    else AssetClass.EQUITY,
                    side=side,
                    quantity=qty,
                    limit_price=limit,
                    expected_edge_pct=max(DEFAULT_EQUITY_EDGE_PCT, abs(drift)),
                    mode=self.mode,
                    equity_usd=equity,
                    rationale=(
                        f"public rebalance: {sym} drift={drift:.2f}pp "
                        f"target={target_pct}% current={current_w:.2f}%"
                    ),
                    metadata={
                        "tick": self._ticks,
                        "target_weight": str(target_w),
                        "current_weight_pct": str(current_w),
                        "drift_pct": str(drift),
                        "signal": "target_drift",
                    },
                )
            )
            if len(intents) >= self.max_intents_per_tick:
                break
        return intents

    async def _price_map(
        self,
        adapter: VenueAdapter,
        symbols: list[str],
    ) -> dict[str, Decimal]:
        prices: dict[str, Decimal] = {}
        for symbol in symbols:
            sym = symbol.upper().strip()
            if not sym:
                continue
            try:
                quote = await adapter.get_quote(sym)
            except Exception:
                continue
            price = quote.mid or quote.last or quote.ask or quote.bid
            if price is not None:
                prices[sym] = price
        return prices

    @staticmethod
    def _symbols_from_batch(batch: dict[str, Any] | list[Any]) -> list[str]:
        items: list[Any]
        if isinstance(batch, dict):
            items = list(
                batch.get("orders")
                or batch.get("proposed_orders")
                or batch.get("diffs")
                or batch.get("targets")
                or ([batch] if batch.get("symbol") else [])
            )
        else:
            items = list(batch)
        return [str(i.get("symbol") or i.get("ticker") or "") for i in items if isinstance(i, dict)]


def _parse_targets_env(raw: str) -> dict[str, Decimal]:
    """Parse `SPY:0.4,QQQ:0.3` style env into weights."""
    out: dict[str, Decimal] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        sym, weight = chunk.split(":", 1)
        out[sym.strip().upper()] = Decimal(weight.strip())
    return out or dict(DEFAULT_TARGET_ALLOCATIONS)


def _load_targets_file(path: Path) -> dict[str, Decimal]:
    data = json.loads(path.read_text())
    if isinstance(data, dict) and "targets" in data:
        data = data["targets"]
    if not isinstance(data, dict):
        return dict(DEFAULT_TARGET_ALLOCATIONS)
    return {str(k).upper(): Decimal(str(v)) for k, v in data.items()}


def allocation_drift_pct(
    *,
    current_weight_pct: Decimal,
    target_weight_pct: Decimal,
) -> Decimal:
    """Pure helper for tests."""
    return target_weight_pct - current_weight_pct
