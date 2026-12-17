"""Async VenueAdapter interface shared by all venue implementations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from trading_core.models import (
    Fill,
    OrderIntent,
    Position,
    Venue,
    VenueQuote,
)


class AdapterError(Exception):
    """Raised when a venue call fails or is refused for safety."""


class PreflightResult(BaseModel):
    ok: bool
    estimated_cost_usd: Decimal | None = None
    estimated_fee_usd: Decimal | None = None
    buying_power_after_usd: Decimal | None = None
    messages: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class VenueAdapter(ABC):
    """Clean async contract every venue must implement."""

    venue: Venue

    @abstractmethod
    async def get_quote(self, symbol: str) -> VenueQuote:
        ...

    @abstractmethod
    async def get_positions(self) -> list[Position]:
        ...

    @abstractmethod
    async def get_balance(self) -> Decimal:
        """Available cash / buying power in USD."""

    @abstractmethod
    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        ...

    @abstractmethod
    async def place_order(self, intent: OrderIntent) -> Fill | OrderIntent:
        """Place order; return Fill on immediate fill, else updated OrderIntent."""

    @abstractmethod
    async def cancel_order(self, venue_order_id: str) -> bool:
        ...

    @abstractmethod
    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        ...

    async def aclose(self) -> None:
        """Optional cleanup for HTTP clients."""
        return
