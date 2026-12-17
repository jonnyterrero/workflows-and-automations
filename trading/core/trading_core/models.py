"""Canonical domain models for the autonomous multi-venue trading platform."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_id() -> str:
    return str(uuid4())


class Venue(StrEnum):
    KALSHI = "kalshi"
    OKX_US = "okx_us"
    POLYMARKET_US = "polymarket_us"
    PUBLIC = "public"
    PAPER = "paper"


class AssetClass(StrEnum):
    EQUITY = "equity"
    CRYPTO = "crypto"
    BINARY_EVENT = "binary_event"


class ExecutionMode(StrEnum):
    PAPER = "paper"
    DEMO = "demo"
    LIVE = "live"


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderState(StrEnum):
    PROPOSED = "proposed"
    RISK_CHECKED = "risk_checked"
    PREFLIGHTED = "preflighted"
    SUBMITTED = "submitted"
    FILLED = "filled"
    REJECTED = "rejected"
    CANCELED = "canceled"


class BinaryOutcome(StrEnum):
    YES = "yes"
    NO = "no"


class VenueQuote(BaseModel):
    """Normalized quote across equities, crypto, and binary event markets."""

    model_config = ConfigDict(from_attributes=True)

    venue: Venue
    symbol: str
    asset_class: AssetClass
    bid: Decimal | None = None
    ask: Decimal | None = None
    last: Decimal | None = None
    mid: Decimal | None = None
    spread: Decimal | None = None
    volume_24h: Decimal | None = None
    fee_bps: Decimal = Decimal("0")
    # Binary event fields ($0.01–$0.99 yes/no shares)
    yes_bid: Decimal | None = None
    yes_ask: Decimal | None = None
    no_bid: Decimal | None = None
    no_ask: Decimal | None = None
    expiry: datetime | None = None
    settlement_source: str | None = None
    ts: datetime = Field(default_factory=_utcnow)
    raw: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _derive_mid_spread(self) -> VenueQuote:
        if self.mid is None and self.bid is not None and self.ask is not None:
            object.__setattr__(self, "mid", (self.bid + self.ask) / 2)
        if self.spread is None and self.bid is not None and self.ask is not None:
            object.__setattr__(self, "spread", self.ask - self.bid)
        if self.asset_class == AssetClass.BINARY_EVENT:
            for price in (self.bid, self.ask, self.last, self.yes_bid, self.yes_ask, self.no_bid, self.no_ask):
                if price is not None and (price < Decimal("0.01") or price > Decimal("0.99")):
                    raise ValueError("binary event prices must be in [$0.01, $0.99]")
        return self


class OrderIntent(BaseModel):
    """Proposed order flowing Strategy -> RiskEngine -> Adapter."""

    model_config = ConfigDict(from_attributes=True)

    id: str = Field(default_factory=_new_id)
    strategy_id: str
    venue: Venue
    symbol: str
    asset_class: AssetClass
    side: OrderSide
    quantity: Decimal
    limit_price: Decimal | None = None
    expected_edge_pct: Decimal = Decimal("0")
    mode: ExecutionMode = ExecutionMode.PAPER
    state: OrderState = OrderState.PROPOSED
    # Binary event contracts
    outcome: BinaryOutcome | None = None
    expiry: datetime | None = None
    # Sizing / risk context supplied by strategy or risk engine
    notional_usd: Decimal | None = None
    equity_usd: Decimal | None = None
    rationale: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    venue_order_id: str | None = None
    reject_reason: str | None = None

    @field_validator("quantity")
    @classmethod
    def _qty_positive(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("quantity must be positive")
        return value

    @model_validator(mode="after")
    def _binary_fields(self) -> OrderIntent:
        if self.asset_class == AssetClass.BINARY_EVENT:
            if self.outcome is None:
                raise ValueError("binary event orders require outcome (yes/no)")
            if self.limit_price is not None and (
                self.limit_price < Decimal("0.01") or self.limit_price > Decimal("0.99")
            ):
                raise ValueError("binary event limit_price must be in [$0.01, $0.99]")
        return self

    def transition(self, new_state: OrderState, *, reason: str | None = None) -> OrderIntent:
        data = self.model_dump()
        data["state"] = new_state
        data["updated_at"] = _utcnow()
        if reason is not None:
            data["reject_reason"] = reason
        return OrderIntent.model_validate(data)


class Fill(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(default_factory=_new_id)
    order_id: str
    venue: Venue
    symbol: str
    side: OrderSide
    quantity: Decimal
    price: Decimal
    fee_usd: Decimal = Decimal("0")
    mode: ExecutionMode = ExecutionMode.PAPER
    filled_at: datetime = Field(default_factory=_utcnow)
    venue_fill_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def notional_usd(self) -> Decimal:
        return self.quantity * self.price


class Position(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    venue: Venue
    symbol: str
    asset_class: AssetClass
    quantity: Decimal
    avg_cost: Decimal
    market_value: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    outcome: BinaryOutcome | None = None
    expiry: datetime | None = None
    mode: ExecutionMode = ExecutionMode.PAPER
    updated_at: datetime = Field(default_factory=_utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RiskVerdict(BaseModel):
    """Result of the autonomous risk / circuit-breaker engine."""

    model_config = ConfigDict(from_attributes=True)

    approved: bool
    order_id: str
    reasons: list[str] = Field(default_factory=list)
    sized_quantity: Decimal | None = None
    sized_notional_usd: Decimal | None = None
    kill_switch_active: bool = False
    checked_at: datetime = Field(default_factory=_utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def reject(
        cls,
        order_id: str,
        *reasons: str,
        kill_switch_active: bool = False,
        **metadata: Any,
    ) -> RiskVerdict:
        return cls(
            approved=False,
            order_id=order_id,
            reasons=list(reasons),
            kill_switch_active=kill_switch_active,
            metadata=metadata,
        )

    @classmethod
    def approve(
        cls,
        order_id: str,
        *,
        sized_quantity: Decimal,
        sized_notional_usd: Decimal,
        notes: list[str] | None = None,
        **metadata: Any,
    ) -> RiskVerdict:
        return cls(
            approved=True,
            order_id=order_id,
            reasons=notes or ["ok"],
            sized_quantity=sized_quantity,
            sized_notional_usd=sized_notional_usd,
            metadata=metadata,
        )
