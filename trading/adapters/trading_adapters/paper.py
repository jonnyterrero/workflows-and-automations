"""Simulated broker/exchange for Stage 0 offline and cloud paper validation."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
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
    ) -> None:
        self.cash = starting_cash_usd
        self.fee_bps = fee_bps
        self.slippage_bps = slippage_bps
        self._quotes: dict[str, VenueQuote] = quotes or self._default_quotes()
        self._positions: dict[str, Position] = {}
        self._orders: dict[str, OrderIntent] = {}
        self.mode = ExecutionMode.PAPER

    @staticmethod
    def _default_quotes() -> dict[str, VenueQuote]:
        now = datetime.now(UTC)
        return {
            "AAPL": VenueQuote(
                venue=Venue.PAPER,
                symbol="AAPL",
                asset_class=AssetClass.EQUITY,
                bid=Decimal("189.50"),
                ask=Decimal("189.60"),
                last=Decimal("189.55"),
                fee_bps=Decimal(0),
                ts=now,
            ),
            "BTC-USD": VenueQuote(
                venue=Venue.PAPER,
                symbol="BTC-USD",
                asset_class=AssetClass.CRYPTO,
                bid=Decimal(95000),
                ask=Decimal(95100),
                last=Decimal(95050),
                fee_bps=Decimal(10),
                ts=now,
            ),
            "ETH-USD": VenueQuote(
                venue=Venue.PAPER,
                symbol="ETH-USD",
                asset_class=AssetClass.CRYPTO,
                bid=Decimal(3500),
                ask=Decimal(3505),
                last=Decimal(3502),
                fee_bps=Decimal(10),
                ts=now,
            ),
            "SOL-USD": VenueQuote(
                venue=Venue.PAPER,
                symbol="SOL-USD",
                asset_class=AssetClass.CRYPTO,
                bid=Decimal(145),
                ask=Decimal(145.5),
                last=Decimal(145.2),
                fee_bps=Decimal(10),
                ts=now,
            ),
            "UNI-USD": VenueQuote(
                venue=Venue.PAPER,
                symbol="UNI-USD",
                asset_class=AssetClass.CRYPTO,
                bid=Decimal(9.5),
                ask=Decimal(9.55),
                last=Decimal(9.52),
                fee_bps=Decimal(10),
                ts=now,
            ),
            "ADA-USD": VenueQuote(
                venue=Venue.PAPER,
                symbol="ADA-USD",
                asset_class=AssetClass.CRYPTO,
                bid=Decimal("0.72"),
                ask=Decimal("0.725"),
                last=Decimal("0.722"),
                fee_bps=Decimal(10),
                ts=now,
            ),
            "KXETHD-DEMO": VenueQuote(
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
            ),
            "PMUS-DEMO": VenueQuote(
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
            ),
            "SPY": VenueQuote(
                venue=Venue.PAPER,
                symbol="SPY",
                asset_class=AssetClass.EQUITY,
                bid=Decimal("520.00"),
                ask=Decimal("520.10"),
                last=Decimal("520.05"),
                fee_bps=Decimal(0),
                ts=now,
            ),
            "QQQ": VenueQuote(
                venue=Venue.PAPER,
                symbol="QQQ",
                asset_class=AssetClass.EQUITY,
                bid=Decimal("450.00"),
                ask=Decimal("450.10"),
                last=Decimal("450.05"),
                fee_bps=Decimal(0),
                ts=now,
            ),
            "IWM": VenueQuote(
                venue=Venue.PAPER,
                symbol="IWM",
                asset_class=AssetClass.EQUITY,
                bid=Decimal("210.00"),
                ask=Decimal("210.10"),
                last=Decimal("210.05"),
                fee_bps=Decimal(0),
                ts=now,
            ),
            "BND": VenueQuote(
                venue=Venue.PAPER,
                symbol="BND",
                asset_class=AssetClass.EQUITY,
                bid=Decimal("72.00"),
                ask=Decimal("72.05"),
                last=Decimal("72.02"),
                fee_bps=Decimal(0),
                ts=now,
            ),
        }

    def set_quote(self, quote: VenueQuote) -> None:
        self._quotes[quote.symbol.upper()] = quote

    async def get_quote(self, symbol: str) -> VenueQuote:
        key = symbol.upper()
        if key not in self._quotes:
            raise AdapterError(f"paper: no quote for {symbol}")
        return self._quotes[key]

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
