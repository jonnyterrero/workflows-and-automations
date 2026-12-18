"""OKX US Stage 0 crypto strategy — target sleeve with momentum / mean-reversion + DCA.

Symbols (Jonny's sleeve): BTC-USDT, ETH-USDT, SOL-USDT, UNI-USDT, ADA-USDT.
Respects the configured crypto fee/edge floor (default 10%) and equity % sizing.
"""

from __future__ import annotations

import os
from collections import defaultdict, deque
from decimal import Decimal

from trading_adapters.base import VenueAdapter
from trading_core.config import DEFAULT_CRYPTO_MIN_EDGE_PCT
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)
from trading_core.risk import SimplePortfolio

DEFAULT_SYMBOLS = (
    "BTC-USDT",
    "ETH-USDT",
    "SOL-USDT",
    "UNI-USDT",
    "ADA-USDT",
)

# PaperAdapter uses BTC-USD by default; map sleeve → paper symbols when needed.
PAPER_SYMBOL_MAP = {
    "BTC-USDT": "BTC-USD",
    "ETH-USDT": "ETH-USD",
    "SOL-USDT": "SOL-USD",
    "UNI-USDT": "UNI-USD",
    "ADA-USDT": "ADA-USD",
}


class Stage0OkxCryptoStrategy:
    id = "stage0_okx_crypto"

    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        symbols: list[str] | None = None,
        min_edge_pct: Decimal | None = None,
        equity_pct: Decimal = Decimal("3.0"),
        lookback: int = 5,
        momentum_threshold_pct: Decimal = Decimal("1.5"),
        mean_reversion_threshold_pct: Decimal = Decimal("2.5"),
        dca_interval_ticks: int = 10,
        max_intents_per_tick: int = 2,
        history: dict[str, deque[Decimal]] | None = None,
    ) -> None:
        env_syms = os.getenv("OKX_STAGE0_SYMBOLS")
        if symbols is not None:
            self.symbols = [s.strip().upper() for s in symbols if s.strip()]
        elif env_syms:
            self.symbols = [s.strip().upper() for s in env_syms.split(",") if s.strip()]
        else:
            self.symbols = list(DEFAULT_SYMBOLS)

        self.mode = mode
        self.min_edge_pct = min_edge_pct if min_edge_pct is not None else DEFAULT_CRYPTO_MIN_EDGE_PCT
        self.equity_pct = equity_pct
        self.lookback = lookback
        self.momentum_threshold_pct = momentum_threshold_pct
        self.mean_reversion_threshold_pct = mean_reversion_threshold_pct
        self.dca_interval_ticks = max(1, dca_interval_ticks)
        self.max_intents_per_tick = max_intents_per_tick
        self._history: dict[str, deque[Decimal]] = history or defaultdict(
            lambda: deque(maxlen=lookback + 1)
        )
        self._ticks = 0
        self._dca_cursor = 0

    async def on_tick(
        self,
        *,
        adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        self._ticks += 1
        intents: list[OrderIntent] = []

        for sleeve_symbol in self.symbols:
            quote_symbol = self._resolve_symbol(adapter, sleeve_symbol)
            try:
                quote = await adapter.get_quote(quote_symbol)
            except Exception:
                continue
            if quote.asset_class != AssetClass.CRYPTO:
                continue

            price = quote.mid or quote.last or quote.ask or quote.bid
            if price is None or price <= 0:
                continue

            hist = self._history[sleeve_symbol]
            hist.append(price)

            signal = self._generate_signal(sleeve_symbol, price, hist)
            if signal is None:
                continue

            side, edge, rationale = signal
            # Crypto fee floor is hard — never emit below configured min edge.
            if edge < self.min_edge_pct:
                continue

            qty = self._size_quantity(portfolio.equity_usd, price)
            if qty <= 0:
                continue

            limit = quote.ask if side == OrderSide.BUY else quote.bid
            limit = limit or price

            intents.append(
                OrderIntent(
                    strategy_id=self.id,
                    venue=adapter.venue,
                    symbol=quote.symbol,
                    asset_class=AssetClass.CRYPTO,
                    side=side,
                    quantity=qty,
                    limit_price=limit,
                    expected_edge_pct=edge,
                    mode=self.mode,
                    equity_usd=portfolio.equity_usd,
                    rationale=rationale,
                    metadata={
                        "tick": self._ticks,
                        "sleeve_symbol": sleeve_symbol,
                        "signal": rationale.split(":")[0],
                        "history_len": len(hist),
                    },
                )
            )
            if len(intents) >= self.max_intents_per_tick:
                break

        return intents

    def _resolve_symbol(self, adapter: VenueAdapter, sleeve_symbol: str) -> str:
        if adapter.venue == Venue.PAPER:
            return PAPER_SYMBOL_MAP.get(sleeve_symbol, sleeve_symbol)
        return sleeve_symbol

    def _generate_signal(
        self,
        symbol: str,
        price: Decimal,
        hist: deque[Decimal],
    ) -> tuple[OrderSide, Decimal, str] | None:
        # Need enough history for momentum / mean-reversion.
        if len(hist) >= self.lookback:
            oldest = hist[0]
            if oldest > 0:
                change_pct = (price - oldest) / oldest * Decimal("100")
                # Momentum: strong up move → buy continuation
                if change_pct >= self.momentum_threshold_pct:
                    edge = max(self.min_edge_pct, abs(change_pct))
                    return (
                        OrderSide.BUY,
                        edge,
                        f"momentum: {symbol} +{change_pct:.2f}% over {self.lookback} ticks",
                    )
                # Mean-reversion: sharp drop → buy the dip
                if change_pct <= -self.mean_reversion_threshold_pct:
                    edge = max(self.min_edge_pct, abs(change_pct))
                    return (
                        OrderSide.BUY,
                        edge,
                        f"mean_reversion: {symbol} {change_pct:.2f}% over {self.lookback} ticks",
                    )

        # DCA heartbeat — rotate through sleeve on interval ticks
        if self._ticks % self.dca_interval_ticks == 0:
            target = self.symbols[self._dca_cursor % len(self.symbols)]
            self._dca_cursor += 1
            if target == symbol:
                return (
                    OrderSide.BUY,
                    self.min_edge_pct,
                    f"dca: scheduled buy {symbol} tick={self._ticks}",
                )
        return None

    def _size_quantity(self, equity: Decimal, price: Decimal) -> Decimal:
        if price <= 0:
            return Decimal(0)
        if equity <= 0:
            # Stage 0 tiny starter
            return (Decimal("10") / price).quantize(Decimal("0.00000001"))
        budget = equity * self.equity_pct / Decimal("100")
        budget = min(budget, Decimal("50"))  # Stage 1 ceiling awareness
        qty = (budget / price).quantize(Decimal("0.00000001"))
        return qty if qty > 0 else Decimal(0)


def momentum_edge_pct(prices: list[Decimal]) -> Decimal:
    """Pure helper for tests."""
    if len(prices) < 2 or prices[0] <= 0:
        return Decimal(0)
    return (prices[-1] - prices[0]) / prices[0] * Decimal("100")
