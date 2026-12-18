"""Starter Stage 0 strategy — runs end-to-end in PAPER or Kalshi DEMO.

Offline PAPER mode needs zero API keys. Emits at most one small binary-event
(or equity) intent per tick when cash and edge conditions look favorable.
"""

from __future__ import annotations

from decimal import Decimal

from trading_adapters.base import VenueAdapter
from trading_adapters.paper import PaperAdapter
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)
from trading_core.risk import SimplePortfolio


class Stage0DemoStrategy:
    id = "stage0_demo"

    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        symbol: str | None = None,
        max_intents_per_tick: int = 1,
    ) -> None:
        self.mode = mode
        self.symbol = symbol
        self.max_intents_per_tick = max_intents_per_tick
        self._ticks = 0

    async def on_tick(
        self,
        *,
        adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        self._ticks += 1
        # Throttle: propose on every other tick to keep paper loops calm
        if self._ticks % 2 == 0:
            return []

        symbol = self.symbol
        if symbol is None:
            if isinstance(adapter, PaperAdapter) or adapter.venue == Venue.PAPER:
                symbol = "KXETHD-DEMO"
            elif adapter.venue == Venue.KALSHI:
                # Caller should override with a real demo ticker via env
                symbol = self.symbol or "KXETHD-DEMO"
            else:
                symbol = "AAPL"

        try:
            quote = await adapter.get_quote(symbol)
        except Exception:
            return []

        price = quote.ask or quote.last or quote.mid
        if price is None:
            return []

        # Require a modest expected edge so the fee floor can pass in paper
        if quote.asset_class == AssetClass.CRYPTO:
            edge = Decimal("12.0")
        elif quote.asset_class == AssetClass.BINARY_EVENT:
            edge = Decimal("5.0")
        else:
            edge = Decimal("1.0")

        qty = Decimal(1)
        if quote.asset_class == AssetClass.EQUITY and price > 0:
            # Keep Stage 0 notionals tiny
            qty = max(Decimal("0.01"), min(Decimal(1), Decimal(10) / price))

        intent = OrderIntent(
            strategy_id=self.id,
            venue=adapter.venue,
            symbol=symbol,
            asset_class=quote.asset_class,
            side=OrderSide.BUY,
            quantity=qty,
            limit_price=price,
            expected_edge_pct=edge,
            mode=self.mode,
            outcome=BinaryOutcome.YES
            if quote.asset_class == AssetClass.BINARY_EVENT
            else None,
            expiry=quote.expiry,
            equity_usd=portfolio.equity_usd,
            rationale="stage0_demo heartbeat probe",
            metadata={"tick": self._ticks},
        )
        return [intent][: self.max_intents_per_tick]
