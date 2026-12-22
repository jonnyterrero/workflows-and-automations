"""Simulated broker/exchange for Stage 0 offline and cloud paper validation.

When ``LiveMarketFeeds`` is attached and enabled, ``get_quote`` prices off real
public market data (with fee/slippage still applied on fills) and falls back to
cached/simulated quotes if a single feed times out.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import uuid4

from trading_core.models import (
    AssetClass,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    OrderState,
    Position,
    Venue,
    VenueQuote,
)

from trading_adapters.base import AdapterError, PreflightResult, VenueAdapter

if TYPE_CHECKING:
    from trading_adapters.feeds import LiveMarketFeeds

logger = logging.getLogger("trading_adapters.paper")


class PaperAdapter(VenueAdapter):
    """In-memory paper venue supporting equities, crypto, and binary events."""

    venue = Venue.PAPER

    def __init__(
        self,
        *,
        starting_cash_usd: Decimal = Decimal(1000),
        fee_bps: Decimal = Decimal(5),
        slippage_bps: Decimal = Decimal(2),
        quotes: dict[str, VenueQuote] | None = None,
        feeds: LiveMarketFeeds | None = None,
    ) -> None:
        self.cash = starting_cash_usd
        self.fee_bps = fee_bps
        self.slippage_bps = slippage_bps
        self._quotes: dict[str, VenueQuote] = quotes or self._default_quotes()
        self._positions: dict[str, Position] = {}
        self._orders: dict[str, OrderIntent] = {}
        self.mode = ExecutionMode.PAPER
        self.feeds = feeds
        self.live_quote_hits: int = 0
        self.live_quote_fallbacks: int = 0

    @staticmethod
    def _default_quotes() -> dict[str, VenueQuote]:
        now = datetime.now(UTC)
        equity_defaults = {
            "VOO": Decimal("520.00"),
            "VXUS": Decimal("65.00"),
            "QQQM": Decimal("210.00"),
            "SMH": Decimal("250.00"),
            "NLR": Decimal("90.00"),
            "GLD": Decimal("240.00"),
            "IBIT": Decimal("55.00"),
            "SGOV": Decimal("100.20"),
            "AAPL": Decimal("189.55"),
            "SPY": Decimal("520.05"),
            "QQQ": Decimal("450.05"),
            "IWM": Decimal("210.05"),
            "BND": Decimal("72.02"),
        }
        quotes: dict[str, VenueQuote] = {}
        for sym, last in equity_defaults.items():
            slip = last * Decimal("0.0002")
            quotes[sym] = VenueQuote(
                venue=Venue.PAPER,
                symbol=sym,
                asset_class=AssetClass.EQUITY,
                bid=last - slip,
                ask=last + slip,
                last=last,
                fee_bps=Decimal(0),
                ts=now,
            )
        crypto_defaults = {
            "BTC-USD": Decimal(95050),
            "ETH-USD": Decimal(3502),
            "SOL-USD": Decimal("145.2"),
            "UNI-USD": Decimal("9.52"),
            "ADA-USD": Decimal("0.722"),
        }
        for sym, last in crypto_defaults.items():
            slip = last * Decimal("0.001")
            quotes[sym] = VenueQuote(
                venue=Venue.PAPER,
                symbol=sym,
                asset_class=AssetClass.CRYPTO,
                bid=last - slip,
                ask=last + slip,
                last=last,
                fee_bps=Decimal(10),
                ts=now,
            )
        quotes["KXETHD-DEMO"] = VenueQuote(
            venue=Venue.PAPER,
            symbol="KXETHD-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.42"),
            ask=Decimal("0.44"),
            last=Decimal("0.43"),
            yes_bid=Decimal("0.42"),
            yes_ask=Decimal("0.44"),
            no_bid=Decimal("0.56"),
            no_ask=Decimal("0.58"),
            fee_bps=Decimal(7),
            expiry=now.replace(year=now.year + 1) if now.year < 9999 else now,
            settlement_source="paper",
            ts=now,
        )
        quotes["PMUS-DEMO"] = VenueQuote(
            venue=Venue.PAPER,
            symbol="PMUS-DEMO",
            asset_class=AssetClass.BINARY_EVENT,
            bid=Decimal("0.32"),
            ask=Decimal("0.35"),
            last=Decimal("0.33"),
            yes_bid=Decimal("0.32"),
            yes_ask=Decimal("0.35"),
            no_bid=Decimal("0.65"),
            no_ask=Decimal("0.68"),
            fee_bps=Decimal(0),
            expiry=now.replace(year=now.year + 1) if now.year < 9999 else now,
            settlement_source="paper",
            ts=now,
        )
        return quotes

    def set_quote(self, quote: VenueQuote) -> None:
        self._quotes[quote.symbol.upper()] = quote

    def hydrate(
        self,
        *,
        cash_usd: Decimal,
        positions: list[Position] | None = None,
    ) -> None:
        """Restore in-memory cash/positions from a shared ledger after cold boot."""
        self.cash = Decimal(cash_usd)
        self._positions = {}
        for pos in positions or []:
            if pos.quantity == 0:
                continue
            key = f"{pos.symbol.upper()}:{pos.outcome.value if pos.outcome else ''}"
            self._positions[key] = pos.model_copy(deep=True)

    async def get_quote(self, symbol: str) -> VenueQuote:
        key = symbol.upper()
        if self.feeds is not None and self.feeds.enabled:
            try:
                # Pass original casing — Gamma Polymarket slugs are case-sensitive.
                live = await self.feeds.get_quote(symbol.strip())
                if live is not None:
                    self.live_quote_hits += 1
                    self._quotes[key] = live
                    # Also index by returned slug casing when it differs.
                    if live.symbol and live.symbol.upper() != key:
                        self._quotes[live.symbol.upper()] = live
                    return live
            except Exception as exc:
                logger.debug("live feed miss for %s: %s", key, exc)
            self.live_quote_fallbacks += 1
        if key not in self._quotes:
            raise AdapterError(f"paper: no quote for {symbol}")
        return self._quotes[key]

    async def aclose(self) -> None:
        if self.feeds is not None:
            await self.feeds.aclose()

    async def get_positions(self) -> list[Position]:
        return [p for p in self._positions.values() if p.quantity != 0]

    async def get_balance(self) -> Decimal:
        return self.cash

    def equity(self) -> Decimal:
        mv = sum(
            (p.market_value if p.market_value is not None else p.quantity * p.avg_cost)
            for p in self._positions.values()
        )
        return self.cash + Decimal(mv)

    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        quote = await self.get_quote(intent.symbol)
        price = intent.limit_price or quote.ask or quote.last
        if price is None:
            return PreflightResult(ok=False, messages=["no price available"])
        notional = intent.quantity * price
        fee = notional * self.fee_bps / Decimal(10000)
        if intent.side == OrderSide.BUY and notional + fee > self.cash:
            return PreflightResult(
                ok=False,
                estimated_cost_usd=notional,
                estimated_fee_usd=fee,
                buying_power_after_usd=self.cash,
                messages=[f"insufficient cash: need {notional + fee}, have {self.cash}"],
            )
        return PreflightResult(
            ok=True,
            estimated_cost_usd=notional,
            estimated_fee_usd=fee,
            buying_power_after_usd=self.cash - (notional + fee)
            if intent.side == OrderSide.BUY
            else self.cash + notional - fee,
            messages=["paper preflight ok"],
        )

    async def place_order(self, intent: OrderIntent) -> Fill:
        pre = await self.preflight_order(intent)
        if not pre.ok:
            raise AdapterError("; ".join(pre.messages))

        quote = await self.get_quote(intent.symbol)
        base = intent.limit_price
        if base is None:
            base = quote.ask if intent.side == OrderSide.BUY else quote.bid
        if base is None:
            base = quote.last
        if base is None:
            raise AdapterError("no executable price")

        slip = base * self.slippage_bps / Decimal(10000)
        fill_price = base + slip if intent.side == OrderSide.BUY else base - slip
        if intent.asset_class == AssetClass.BINARY_EVENT:
            fill_price = min(max(fill_price, Decimal("0.01")), Decimal("0.99"))

        notional = intent.quantity * fill_price
        fee = notional * self.fee_bps / Decimal(10000)
        venue_order_id = f"paper-{uuid4().hex[:12]}"

        if intent.side == OrderSide.BUY:
            self.cash -= notional + fee
            self._apply_buy(intent, fill_price)
        else:
            self._apply_sell(intent, fill_price)
            self.cash += notional - fee

        updated = intent.transition(OrderState.FILLED)
        updated = updated.model_copy(
            update={"venue_order_id": venue_order_id, "updated_at": datetime.now(UTC)}
        )
        self._orders[venue_order_id] = updated

        return Fill(
            order_id=intent.id,
            venue=Venue.PAPER,
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            price=fill_price,
            fee_usd=fee,
            mode=ExecutionMode.PAPER,
            venue_fill_id=f"fill-{uuid4().hex[:12]}",
            metadata={"venue_order_id": venue_order_id},
        )

    def _pos_key(self, intent: OrderIntent) -> str:
        outcome = intent.outcome.value if intent.outcome else ""
        return f"{intent.symbol.upper()}:{outcome}"

    def _apply_buy(self, intent: OrderIntent, price: Decimal) -> None:
        key = self._pos_key(intent)
        existing = self._positions.get(key)
        if existing is None:
            self._positions[key] = Position(
                venue=Venue.PAPER,
                symbol=intent.symbol.upper(),
                asset_class=intent.asset_class,
                quantity=intent.quantity,
                avg_cost=price,
                market_value=intent.quantity * price,
                outcome=intent.outcome,
                expiry=intent.expiry,
                mode=ExecutionMode.PAPER,
            )
        else:
            total_qty = existing.quantity + intent.quantity
            avg = (
                (existing.avg_cost * existing.quantity + price * intent.quantity) / total_qty
                if total_qty
                else price
            )
            existing.quantity = total_qty
            existing.avg_cost = avg
            existing.market_value = total_qty * price
            existing.updated_at = datetime.now(UTC)

    def _apply_sell(self, intent: OrderIntent, price: Decimal) -> None:
        key = self._pos_key(intent)
        existing = self._positions.get(key)
        if existing is None or existing.quantity < intent.quantity:
            raise AdapterError(f"paper: insufficient position to sell {intent.symbol}")
        existing.quantity -= intent.quantity
        existing.market_value = existing.quantity * price
        existing.updated_at = datetime.now(UTC)
        if existing.quantity == 0:
            del self._positions[key]

    async def cancel_order(self, venue_order_id: str) -> bool:
        order = self._orders.get(venue_order_id)
        if order is None:
            return False
        if order.state in (OrderState.FILLED, OrderState.CANCELED):
            return False
        self._orders[venue_order_id] = order.transition(OrderState.CANCELED)
        return True

    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        if venue_order_id not in self._orders:
            raise AdapterError(f"paper: unknown order {venue_order_id}")
        return self._orders[venue_order_id]
