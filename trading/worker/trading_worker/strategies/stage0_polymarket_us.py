"""Polymarket US Stage 0 — binary event mispricing / spread strategy.

In PAPER mode uses simulated binary markets on PaperAdapter. In DEMO/LIVE
quotes Polymarket US gateway books. Optionally scans Kalshi ↔ Polymarket US
cross-venue spreads when a Kalshi adapter is provided and both are enabled
in paper/demo mode.
"""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

from trading_adapters.base import VenueAdapter
from trading_adapters.kalshi import KalshiAdapter
from trading_adapters.paper import PaperAdapter
from trading_adapters.polymarket_us import PolymarketUSAdapter
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
    VenueQuote,
)
from trading_core.risk import SimplePortfolio

DEFAULT_PAPER_MARKETS = ("PMUS-DEMO",)
DEFAULT_FEE_BPS = Decimal("0")
DEFAULT_MIN_EDGE_PCT = Decimal("2.0")
DEFAULT_MAX_SPREAD = Decimal("0.06")
DEFAULT_CROSS_VENUE_MIN_EDGE_PCT = Decimal("3.0")
# Align with Kalshi Stage 0: no penny long-shot explosion; cap vs Stage 1 $50.
STAGE0_MIN_CONTRACT_PRICE = Decimal("0.05")
STAGE0_MAX_CONTRACTS = Decimal("200")
STAGE0_MAX_BUDGET_USD = Decimal("25")


class Stage0PolymarketUSStrategy:
    id = "stage0_polymarket_us"

    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        symbols: list[str] | None = None,
        min_edge_pct: Decimal = DEFAULT_MIN_EDGE_PCT,
        max_spread: Decimal = DEFAULT_MAX_SPREAD,
        fee_bps: Decimal = DEFAULT_FEE_BPS,
        max_intents_per_tick: int = 2,
        equity_pct: Decimal = Decimal("2.0"),
        kalshi_adapter: VenueAdapter | None = None,
        cross_venue_enabled: bool | None = None,
        cross_venue_pairs: list[tuple[str, str]] | None = None,
        cross_venue_min_edge_pct: Decimal = DEFAULT_CROSS_VENUE_MIN_EDGE_PCT,
    ) -> None:
        self.mode = mode
        env_syms = os.getenv("POLYMARKET_US_STAGE0_SYMBOLS") or os.getenv("STAGE0_SYMBOL")
        if symbols is not None:
            self.symbols = [s.strip() for s in symbols if s.strip()]
        elif env_syms:
            self.symbols = [s.strip() for s in env_syms.split(",") if s.strip()]
        else:
            self.symbols = list(DEFAULT_PAPER_MARKETS)

        self.min_edge_pct = min_edge_pct
        self.max_spread = max_spread
        self.fee_bps = fee_bps
        self.max_intents_per_tick = max_intents_per_tick
        self.equity_pct = equity_pct
        self.kalshi_adapter = kalshi_adapter
        if cross_venue_enabled is None:
            cross_venue_enabled = _truthy(os.getenv("POLYMARKET_US_CROSS_VENUE", "false"))
        self.cross_venue_enabled = bool(cross_venue_enabled)
        self.cross_venue_min_edge_pct = cross_venue_min_edge_pct
        # pairs: (kalshi_ticker, polymarket_slug)
        if cross_venue_pairs is not None:
            self.cross_venue_pairs = cross_venue_pairs
        else:
            raw = os.getenv("POLYMARKET_US_CROSS_VENUE_PAIRS", "")
            pairs: list[tuple[str, str]] = []
            for chunk in raw.split(","):
                chunk = chunk.strip()
                if not chunk or ":" not in chunk:
                    continue
                left, right = chunk.split(":", 1)
                pairs.append((left.strip(), right.strip()))
            self.cross_venue_pairs = pairs
        self._live_symbols: list[str] = []
        self._ticks = 0

    def apply_live_intel(self, symbols: list[str] | None) -> None:
        """Prefer real Gamma liquid slugs when Intel Engine supplies them."""
        self._live_symbols = [s.strip() for s in (symbols or []) if s and s.strip()]

    async def on_tick(
        self,
        *,
        adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        self._ticks += 1
        quotes = await self._collect_quotes(adapter)
        intents: list[OrderIntent] = []

        for quote in quotes:
            intent = self._evaluate_quote(quote, portfolio, adapter.venue)
            if intent is not None:
                intents.append(intent)
            if len(intents) >= self.max_intents_per_tick:
                break

        # Optional Kalshi ↔ Polymarket US spread scanner (paper/demo only).
        if (
            self.cross_venue_enabled
            and self.mode != ExecutionMode.LIVE
            and len(intents) < self.max_intents_per_tick
        ):
            for cross in await self._scan_cross_venue(adapter, portfolio):
                intents.append(cross)
                if len(intents) >= self.max_intents_per_tick:
                    break

        return intents

    def _resolve_candidates(self, adapter: VenueAdapter) -> list[str]:
        """Use live intel slugs when feeds are on; else paper demo placeholders."""
        live_on = _truthy(os.getenv("LIVE_FEEDS_ENABLED", "false"))
        using_defaults = set(self.symbols) == set(DEFAULT_PAPER_MARKETS) or not self.symbols
        if live_on and self._live_symbols and using_defaults:
            return list(self._live_symbols)
        candidates = list(self.symbols)
        if isinstance(adapter, PaperAdapter) and not candidates:
            candidates = list(DEFAULT_PAPER_MARKETS)
        return candidates

    async def _collect_quotes(self, adapter: VenueAdapter) -> list[VenueQuote]:
        quotes: list[VenueQuote] = []
        candidates = self._resolve_candidates(adapter)

        for symbol in candidates:
            try:
                quote = await adapter.get_quote(symbol)
            except Exception:
                continue
            if quote.asset_class != AssetClass.BINARY_EVENT:
                continue
            quotes.append(quote)
        return quotes

    async def _scan_cross_venue(
        self,
        pm_adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        """Compare mids across Kalshi and Polymarket US for configured pairs."""
        if not self.cross_venue_pairs:
            return []
        kalshi = self.kalshi_adapter
        if kalshi is None:
            return []
        if not isinstance(kalshi, (KalshiAdapter, PaperAdapter)):
            return []
        if not isinstance(pm_adapter, (PolymarketUSAdapter, PaperAdapter)):
            return []

        intents: list[OrderIntent] = []
        for kalshi_sym, pm_sym in self.cross_venue_pairs:
            try:
                kq = await kalshi.get_quote(kalshi_sym)
                pq = await pm_adapter.get_quote(pm_sym)
            except Exception:
                continue
            k_mid = kq.mid or _mid(kq.yes_bid or kq.bid, kq.yes_ask or kq.ask)
            p_mid = pq.mid or _mid(pq.yes_bid or pq.bid, pq.yes_ask or pq.ask)
            if k_mid is None or p_mid is None:
                continue
            edge = abs(k_mid - p_mid) * Decimal("100")
            if edge < self.cross_venue_min_edge_pct:
                continue

            # Buy the cheaper YES venue (Polymarket US path only — emit PM intent).
            if p_mid < k_mid:
                limit = pq.yes_ask or pq.ask or p_mid
                if limit is None:
                    continue
                qty = self._size_contracts(portfolio.equity_usd, limit)
                if qty <= 0:
                    continue
                intents.append(
                    OrderIntent(
                        strategy_id=self.id,
                        venue=Venue.PAPER
                        if pm_adapter.venue == Venue.PAPER
                        else Venue.POLYMARKET_US,
                        symbol=pq.symbol,
                        asset_class=AssetClass.BINARY_EVENT,
                        side=OrderSide.BUY,
                        quantity=qty,
                        limit_price=limit,
                        expected_edge_pct=edge,
                        mode=self.mode,
                        outcome=BinaryOutcome.YES,
                        equity_usd=portfolio.equity_usd,
                        rationale=(
                            f"cross-venue: PMUS cheaper than Kalshi "
                            f"pm={p_mid} kalshi={k_mid} edge={edge}%"
                        ),
                        metadata={
                            "tick": self._ticks,
                            "kalshi_symbol": kalshi_sym,
                            "kalshi_mid": str(k_mid),
                            "pm_mid": str(p_mid),
                            "signal": "cross_venue_spread",
                        },
                    )
                )
        return intents

    def _evaluate_quote(
        self,
        quote: VenueQuote,
        portfolio: SimplePortfolio,
        venue: Venue,
    ) -> OrderIntent | None:
        yes_bid = quote.yes_bid or quote.bid
        yes_ask = quote.yes_ask or quote.ask
        if yes_bid is None or yes_ask is None:
            return None
        mid = (yes_bid + yes_ask) / 2
        spread = yes_ask - yes_bid
        if spread > self.max_spread:
            return None

        fee_pct = self.fee_bps / Decimal("100")
        raw_edge = abs(mid - Decimal("0.50")) * Decimal("100")
        spread_penalty = (spread / 2) * Decimal("100")
        net_edge = raw_edge - spread_penalty - fee_pct
        if net_edge < self.min_edge_pct:
            return None

        if mid <= Decimal("0.50"):
            outcome = BinaryOutcome.YES
            limit = yes_ask
            side = OrderSide.BUY
        else:
            outcome = BinaryOutcome.NO
            no_ask = quote.no_ask
            if no_ask is None:
                no_ask = Decimal("1") - yes_bid
            limit = no_ask
            side = OrderSide.BUY

        if limit is None or limit <= 0:
            return None

        qty = self._size_contracts(portfolio.equity_usd, limit)
        if qty <= 0:
            return None

        target_venue = venue if venue != Venue.PAPER else Venue.PAPER
        if venue == Venue.POLYMARKET_US:
            target_venue = Venue.POLYMARKET_US

        return OrderIntent(
            strategy_id=self.id,
            venue=target_venue,
            symbol=quote.symbol,
            asset_class=AssetClass.BINARY_EVENT,
            side=side,
            quantity=qty,
            limit_price=limit,
            expected_edge_pct=net_edge,
            mode=self.mode,
            outcome=outcome,
            expiry=quote.expiry,
            equity_usd=portfolio.equity_usd,
            rationale=(
                f"polymarket_us stage0 net_edge={net_edge}% mid={mid} "
                f"spread={spread} fee_bps={self.fee_bps}"
            ),
            metadata={
                "tick": self._ticks,
                "mid": str(mid),
                "spread": str(spread),
                "raw_edge_pct": str(raw_edge),
            },
        )

    def _size_contracts(self, equity: Decimal, price: Decimal) -> Decimal:
        if price <= 0:
            return Decimal(0)
        if price < STAGE0_MIN_CONTRACT_PRICE:
            return Decimal(0)
        if equity <= 0:
            return Decimal(1)
        budget = equity * self.equity_pct / Decimal("100")
        budget = min(budget, STAGE0_MAX_BUDGET_USD)
        qty = (budget / price).quantize(Decimal("1"))
        qty = min(qty, STAGE0_MAX_CONTRACTS)
        return max(Decimal(1), qty) if qty > 0 else Decimal(0)


def evaluate_binary_edge(
    *,
    mid: Decimal,
    spread: Decimal,
    fee_bps: Decimal = DEFAULT_FEE_BPS,
    min_edge_pct: Decimal = DEFAULT_MIN_EDGE_PCT,
) -> dict[str, Any]:
    """Pure helper used by tests — same math as the strategy."""
    fee_pct = fee_bps / Decimal("100")
    raw_edge = abs(mid - Decimal("0.50")) * Decimal("100")
    net = raw_edge - (spread / 2) * Decimal("100") - fee_pct
    return {
        "raw_edge_pct": raw_edge,
        "net_edge_pct": net,
        "passes": net >= min_edge_pct,
    }


def evaluate_cross_venue_edge(
    *,
    kalshi_mid: Decimal,
    polymarket_mid: Decimal,
    min_edge_pct: Decimal = DEFAULT_CROSS_VENUE_MIN_EDGE_PCT,
) -> dict[str, Any]:
    edge = abs(kalshi_mid - polymarket_mid) * Decimal("100")
    return {
        "edge_pct": edge,
        "cheaper": "polymarket_us" if polymarket_mid < kalshi_mid else "kalshi",
        "passes": edge >= min_edge_pct,
    }


def _mid(bid: Decimal | None, ask: Decimal | None) -> Decimal | None:
    if bid is None or ask is None:
        return None
    return (bid + ask) / 2


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")
