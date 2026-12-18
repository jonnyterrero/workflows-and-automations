"""Typed stubs expose clear not-implemented contracts."""

from __future__ import annotations

import pytest
from trading_core.models import Venue

from trading_adapters.base import AdapterError
from trading_adapters.okx_us import OKXUSAdapter
from trading_adapters.polymarket_us import PolymarketUSAdapter
from trading_adapters.public import PublicAdapter


@pytest.mark.asyncio
async def test_stubs_raise_adapter_error() -> None:
    for adapter in (OKXUSAdapter(), PolymarketUSAdapter(), PublicAdapter()):
        with pytest.raises(AdapterError, match="Phase 1 stub"):
            await adapter.get_balance()


def test_stub_venues() -> None:
    assert OKXUSAdapter.venue == Venue.OKX_US
    assert PolymarketUSAdapter.venue == Venue.POLYMARKET_US
    assert PublicAdapter.venue == Venue.PUBLIC
