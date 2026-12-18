"""Polymarket US adapter stub.

Env / config contract (Phase 2+ implementation):
  POLYMARKET_US_API_KEY
  POLYMARKET_US_API_SECRET
  POLYMARKET_US_BASE_URL   — use docs.polymarket.us API hosts (US product)
  POLYMARKET_US_ALLOW_LIVE — must be true for non-demo execution

Notes:
  - Prefer Polymarket US documentation at https://docs.polymarket.us
  - Do NOT default to the international CLOB (clob.polymarket.com) for US
    autonomous trading; US product APIs and eligibility rules differ.
"""

from __future__ import annotations

from decimal import Decimal

from trading_core.models import Fill, OrderIntent, Position, Venue, VenueQuote

from trading_adapters.base import AdapterError, PreflightResult, VenueAdapter


class PolymarketUSAdapter(VenueAdapter):
    venue = Venue.POLYMARKET_US

    def __init__(self, **_kwargs: object) -> None:
        self._not_implemented = (
            "PolymarketUSAdapter is a Phase 1 stub. Use docs.polymarket.us "
            "(not international CLOB) and implement in Phase 2."
        )

    async def get_quote(self, symbol: str) -> VenueQuote:
        raise AdapterError(self._not_implemented)

    async def get_positions(self) -> list[Position]:
        raise AdapterError(self._not_implemented)

    async def get_balance(self) -> Decimal:
        raise AdapterError(self._not_implemented)

    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        raise AdapterError(self._not_implemented)

    async def place_order(self, intent: OrderIntent) -> Fill | OrderIntent:
        raise AdapterError(self._not_implemented)

    async def cancel_order(self, venue_order_id: str) -> bool:
        raise AdapterError(self._not_implemented)

    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        raise AdapterError(self._not_implemented)
