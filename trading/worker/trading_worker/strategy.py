"""Strategy protocol for the autonomous worker."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from trading_adapters.base import VenueAdapter
from trading_core.models import OrderIntent
from trading_core.risk import SimplePortfolio


@runtime_checkable
class Strategy(Protocol):
    """Produces order intents each worker loop; never places orders itself."""

    id: str

    async def on_tick(
        self,
        *,
        adapter: VenueAdapter,
        portfolio: SimplePortfolio,
    ) -> list[OrderIntent]:
        """Return zero or more proposed intents for the risk engine."""
        ...
