"""Public.com Trading API adapter stub.

Env / config contract (Phase 2+ implementation):
  PUBLIC_API_SECRET_KEY    — Personal Access Token / Trading API secret
  PUBLIC_ACCOUNT_ID        — tradeable brokerage account (see public-sleeve-policy.yaml)
  PUBLIC_BASE_URL          — Public.com Trading API base URL
  PUBLIC_ALLOW_LIVE        — must be true for live execution

Notes:
  - Existing human-approved Public.com sleeve policy lives in
    config/public-sleeve-policy.yaml (protected positions, crypto 10% floor).
  - Phase 1 autonomous path uses PaperAdapter / Kalshi Demo; this stub
    documents the integration surface for a later supervised or graduated LIVE path.
  - Never target High Yield / restricted accounts listed in the sleeve policy.
"""

from __future__ import annotations

from decimal import Decimal

from trading_core.models import Fill, OrderIntent, Position, Venue, VenueQuote

from trading_adapters.base import AdapterError, PreflightResult, VenueAdapter


class PublicAdapter(VenueAdapter):
    venue = Venue.PUBLIC

    def __init__(self, **_kwargs: object) -> None:
        self._not_implemented = (
            "PublicAdapter is a Phase 1 stub. Wire Public.com Trading API in Phase 2; "
            "honor config/public-sleeve-policy.yaml protected positions and hard limits."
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
