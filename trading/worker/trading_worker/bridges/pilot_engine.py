"""Bridge: pilot-engine proposed order batches → canonical OrderIntent.

Does NOT import or modify `trading/pilot-engine/`. Accepts the deterministic
signal shape described in that package's architecture:

  - target weight diffs / proposed order batches
  - fields: symbol, side/action, quantity or weight_delta, optional limit_price
  - never auto-executes LIVE; mode defaults to PAPER/DEMO

Protected Public.com automated-plan symbols are skipped (sells blocked upstream
by RiskEngine as well).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from trading_core.config import DEFAULT_PROTECTED_SYMBOLS
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)

_BUY_ACTIONS = frozenset({"buy", "long", "increase", "add"})
_SELL_ACTIONS = frozenset({"sell", "short", "decrease", "reduce", "trim"})


class PilotEngineBridge:
    """Translate pilot-engine proposed batches into OrderIntents."""

    strategy_id = "bridge_pilot_engine"

    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.PAPER,
        venue: Venue = Venue.PUBLIC,
        max_single_name_pct: Decimal = Decimal("3.0"),
        sleeve_equity_usd: Decimal | None = None,
        protected_symbols: frozenset[str] | None = None,
        require_approval_flag: bool = True,
    ) -> None:
        self.mode = mode
        self.venue = venue
        self.max_single_name_pct = max_single_name_pct
        self.sleeve_equity_usd = sleeve_equity_usd
        self.protected_symbols = protected_symbols or DEFAULT_PROTECTED_SYMBOLS
        self.require_approval_flag = require_approval_flag

    def to_order_intents(
        self,
        batch: list[Mapping[str, Any]] | Mapping[str, Any],
        *,
        equity_usd: Decimal = Decimal("1000"),
        prices: Mapping[str, Decimal] | None = None,
        approved: bool | None = None,
    ) -> list[OrderIntent]:
        """Convert a proposed order batch.

        If `require_approval_flag` is True and the batch/envelope is not marked
        approved (and `approved` is not True), returns an empty list — pilot
        engine is recommend-only until human approval.
        """
        envelope: Mapping[str, Any]
        items: list[Mapping[str, Any]]
        if isinstance(batch, Mapping):
            envelope = batch
            items = list(
                batch.get("orders")
                or batch.get("proposed_orders")
                or batch.get("diffs")
                or batch.get("targets")
                or []
            )
            if not items and batch.get("symbol"):
                items = [batch]
        else:
            envelope = {}
            items = list(batch)

        if self.require_approval_flag:
            status = str(envelope.get("status") or envelope.get("approval_status") or "").lower()
            flagged = envelope.get("approved")
            if approved is not True and flagged is not True and status not in (
                "approved",
                "human_approved",
            ):
                # Still allow PAPER paper-shadow conversion when explicitly opted out
                if self.mode == ExecutionMode.LIVE:
                    return []
                # For paper/demo research shadowing, convert only when caller passes
                # approved=True or envelope says so — otherwise empty (safe default).
                if approved is not True:
                    return []

        price_map = {k.upper(): v for k, v in (prices or {}).items()}
        sleeve = self.sleeve_equity_usd or equity_usd
        intents: list[OrderIntent] = []

        for raw in items:
            intent = self._one(raw, equity_usd=sleeve, prices=price_map)
            if intent is not None:
                intents.append(intent)
        return intents

    def to_shadow_intents(
        self,
        batch: list[Mapping[str, Any]] | Mapping[str, Any],
        *,
        equity_usd: Decimal = Decimal("1000"),
        prices: Mapping[str, Decimal] | None = None,
    ) -> list[OrderIntent]:
        """Paper/demo shadow conversion that skips the approval gate."""
        return self.to_order_intents(
            batch,
            equity_usd=equity_usd,
            prices=prices,
            approved=True,
        )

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

        action = str(raw.get("side") or raw.get("action") or raw.get("direction") or "").lower()
        if action in _BUY_ACTIONS:
            side = OrderSide.BUY
        elif action in _SELL_ACTIONS:
            side = OrderSide.SELL
        else:
            weight_delta = Decimal(str(raw.get("weight_delta") or raw.get("delta_weight") or 0))
            if weight_delta == 0:
                return None
            side = OrderSide.BUY if weight_delta > 0 else OrderSide.SELL

        if side == OrderSide.SELL and symbol in self.protected_symbols:
            return None

        limit = self._price(symbol, raw, prices)
        if limit is None or limit <= 0:
            return None

        qty = self._quantity(raw, equity_usd=equity_usd, price=limit)
        if qty <= 0:
            return None

        # Cap notional to single-name max (3% default)
        max_notional = equity_usd * self.max_single_name_pct / Decimal("100")
        notional = qty * limit
        if notional > max_notional and limit > 0:
            qty = (max_notional / limit).quantize(Decimal("0.0001"))
            notional = qty * limit

        edge = Decimal(str(raw.get("expected_edge_pct") or raw.get("edge_pct") or "1.0"))

        return OrderIntent(
            strategy_id=self.strategy_id,
            venue=self.venue if self.mode != ExecutionMode.PAPER else Venue.PAPER,
            symbol=symbol,
            asset_class=AssetClass.EQUITY,
            side=side,
            quantity=qty,
            limit_price=limit,
            expected_edge_pct=edge,
            mode=self.mode,
            notional_usd=notional,
            equity_usd=equity_usd,
            rationale=str(
                raw.get("rationale")
                or raw.get("reason")
                or f"pilot-engine {action or side.value} {symbol}"
            ),
            metadata={
                "source": "pilot-engine",
                "weight_delta": str(raw.get("weight_delta") or raw.get("delta_weight") or ""),
                "target_weight": str(raw.get("target_weight") or ""),
                "pilot_trade_id": raw.get("pilot_trade_id") or raw.get("id"),
            },
        )

    @staticmethod
    def _price(
        symbol: str,
        raw: Mapping[str, Any],
        prices: Mapping[str, Decimal],
    ) -> Decimal | None:
        for key in ("limit_price", "price", "last", "mark"):
            if raw.get(key) is not None:
                return Decimal(str(raw[key]))
        return prices.get(symbol)

    def _quantity(
        self,
        raw: Mapping[str, Any],
        *,
        equity_usd: Decimal,
        price: Decimal,
    ) -> Decimal:
        if raw.get("quantity") is not None:
            return Decimal(str(raw["quantity"]))
        if raw.get("notional_usd") is not None:
            return (Decimal(str(raw["notional_usd"])) / price).quantize(Decimal("0.0001"))
        weight_delta = abs(
            Decimal(str(raw.get("weight_delta") or raw.get("delta_weight") or 0))
        )
        if weight_delta > 0 and equity_usd > 0:
            # weight_delta expressed as fraction (0.01) or percent (1.0)
            frac = weight_delta if weight_delta <= 1 else weight_delta / Decimal("100")
            notional = equity_usd * frac
            return (notional / price).quantize(Decimal("0.0001"))
        return Decimal(0)
