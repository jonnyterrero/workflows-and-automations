"""Bridge: trading-intelligence-agent signal dicts → canonical OrderIntent.

Does NOT import or modify `trading/trading-intelligence-agent/`. Accepts the
public signal shape produced by `SignalScorer.build_signal_dict` / API routes
(`direction`, `score`, `confidence`, `symbol`/`ticker`, optional price fields).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)

# Direction strings used by intelligence-agent SignalDirection enum / API.
_BUY_DIRECTIONS = frozenset({"buy", "long", "bullish", "up"})
_SELL_DIRECTIONS = frozenset({"sell", "short", "bearish", "down"})


class IntelligenceAgentBridge:
    """Translate intelligence-agent composite signals into OrderIntents."""

    strategy_id = "bridge_intelligence_agent"

    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        venue: Venue = Venue.PAPER,
        min_confidence: float = 0.4,
        min_abs_score: float = 20.0,
        default_equity_pct: Decimal = Decimal("2.0"),
        crypto_symbols: frozenset[str] | None = None,
    ) -> None:
        self.mode = mode
        self.venue = venue
        self.min_confidence = min_confidence
        self.min_abs_score = min_abs_score
        self.default_equity_pct = default_equity_pct
        self.crypto_symbols = crypto_symbols or frozenset(
            {
                "BTC",
                "ETH",
                "SOL",
                "UNI",
                "ADA",
                "BTC-USDT",
                "ETH-USDT",
                "SOL-USDT",
                "UNI-USDT",
                "ADA-USDT",
                "BTC-USD",
                "ETH-USD",
            }
        )

    def to_order_intents(
        self,
        signals: list[Mapping[str, Any]] | Mapping[str, Any],
        *,
        equity_usd: Decimal = Decimal("1000"),
        prices: Mapping[str, Decimal] | None = None,
    ) -> list[OrderIntent]:
        if isinstance(signals, Mapping):
            # Allow a single signal or an API envelope {"signals": [...]}
            if "signals" in signals:
                items = list(signals.get("signals") or [])
            else:
                items = [signals]
        else:
            items = list(signals)

        intents: list[OrderIntent] = []
        price_map = {k.upper(): v for k, v in (prices or {}).items()}

        for raw in items:
            intent = self._one(raw, equity_usd=equity_usd, prices=price_map)
            if intent is not None:
                intents.append(intent)
        return intents

    def _one(
        self,
        raw: Mapping[str, Any],
        *,
        equity_usd: Decimal,
        prices: Mapping[str, Decimal],
    ) -> OrderIntent | None:
        symbol = str(raw.get("symbol") or raw.get("ticker") or "").upper().strip()
        if not symbol:
            return None

        direction = str(raw.get("direction") or "").lower().strip()
        if direction in _BUY_DIRECTIONS:
            side = OrderSide.BUY
        elif direction in _SELL_DIRECTIONS:
            side = OrderSide.SELL
        else:
            # Fall back to score sign when direction is neutral/missing
            score = float(raw.get("score") or 0)
            if abs(score) < self.min_abs_score:
                return None
            side = OrderSide.BUY if score > 0 else OrderSide.SELL

        confidence = float(raw.get("confidence") or 0)
        if confidence < self.min_confidence:
            return None

        score = float(raw.get("score") or 0)
        if abs(score) < self.min_abs_score and direction not in (_BUY_DIRECTIONS | _SELL_DIRECTIONS):
            return None

        # Edge proxy: |score|/10 scaled by confidence, floored for crypto at 10%
        edge = Decimal(str(round(abs(score) / 10.0 * max(confidence, 0.1), 4)))
        asset_class = self._asset_class(symbol, raw)
        if asset_class == AssetClass.CRYPTO:
            edge = max(edge, Decimal("10.0"))

        limit = self._price(symbol, raw, prices)
        if limit is None or limit <= 0:
            return None

        qty = self._quantity(equity_usd, limit, raw)
        if qty <= 0:
            return None

        risk_flags = list(raw.get("risk_flags") or [])
        if risk_flags and any("block" in str(f).lower() for f in risk_flags):
            return None

        return OrderIntent(
            strategy_id=self.strategy_id,
            venue=self.venue,
            symbol=symbol,
            asset_class=asset_class,
            side=side,
            quantity=qty,
            limit_price=limit,
            expected_edge_pct=edge,
            mode=self.mode,
            equity_usd=equity_usd,
            rationale=str(raw.get("reasoning") or f"intel signal {direction} score={score}"),
            metadata={
                "source": "trading-intelligence-agent",
                "score": score,
                "confidence": confidence,
                "horizon": raw.get("horizon"),
                "signal_type": raw.get("signal_type"),
                "risk_flags": risk_flags,
                "asset_id": raw.get("asset_id"),
            },
        )

    def _asset_class(self, symbol: str, raw: Mapping[str, Any]) -> AssetClass:
        explicit = str(raw.get("asset_class") or "").lower()
        if explicit in ("crypto", "cryptocurrency"):
            return AssetClass.CRYPTO
        if explicit in ("equity", "stock"):
            return AssetClass.EQUITY
        if explicit in ("binary_event", "binary", "event"):
            return AssetClass.BINARY_EVENT
        base = symbol.split("-")[0]
        if symbol in self.crypto_symbols or base in self.crypto_symbols:
            return AssetClass.CRYPTO
        return AssetClass.EQUITY

    @staticmethod
    def _price(
        symbol: str,
        raw: Mapping[str, Any],
        prices: Mapping[str, Decimal],
    ) -> Decimal | None:
        for key in ("limit_price", "price", "last", "mid", "ask"):
            if raw.get(key) is not None:
                return Decimal(str(raw[key]))
        if symbol in prices:
            return prices[symbol]
        base = symbol.split("-")[0]
        if base in prices:
            return prices[base]
        return None

    def _quantity(
        self,
        equity_usd: Decimal,
        price: Decimal,
        raw: Mapping[str, Any],
    ) -> Decimal:
        if raw.get("quantity") is not None:
            return Decimal(str(raw["quantity"]))
        pct = Decimal(str(raw.get("equity_pct") or self.default_equity_pct))
        budget = equity_usd * pct / Decimal("100") if equity_usd > 0 else Decimal("10")
        budget = min(budget, Decimal("50"))
        return (budget / price).quantize(Decimal("0.00000001"))
