"""OKX US adapter stub (Florida / US residents).

Env / config contract (Phase 2+ implementation):
  OKX_US_API_KEY
  OKX_US_API_SECRET
  OKX_US_PASSPHRASE
  OKX_US_BASE_URL          — default demo: https://www.okx.com (US v5 demo)
  OKX_US_SIMULATED         — "1" for demo trading header x-simulated-trading
  OKX_US_ALLOW_LIVE        — must be true for non-demo execution

Notes:
  - Target OKX US v5 API for US persons; withdrawals should remain disabled
    at the account level for automated bots.
  - Do NOT use the international OKX endpoints for Florida/US accounts.
"""

from __future__ import annotations

from decimal import Decimal

from trading_core.models import Fill, OrderIntent, Position, Venue, VenueQuote

from trading_adapters.base import AdapterError, PreflightResult, VenueAdapter


class OKXUSAdapter(VenueAdapter):
    venue = Venue.OKX_US

    def __init__(self, **_kwargs: object) -> None:
        self._not_implemented = (
            "OKXUSAdapter is a Phase 1 stub. Configure OKX_US_* env vars and "
            "implement against OKX US v5 demo (withdrawals disabled) in Phase 2."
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
