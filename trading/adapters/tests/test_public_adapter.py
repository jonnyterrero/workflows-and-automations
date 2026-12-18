"""PublicAdapter — forbidden account hard-block, protected sells, mocked REST."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)

from trading_adapters.base import AdapterError
from trading_adapters.public import (
    PUBLIC_FORBIDDEN_ACCOUNT_ID,
    PUBLIC_TRADEABLE_ACCOUNT_ID,
    PublicAdapter,
    assert_account_allowed,
)


def test_forbidden_account_hard_block() -> None:
    with pytest.raises(AdapterError, match="forbidden|RESTRICTED"):
        assert_account_allowed(PUBLIC_FORBIDDEN_ACCOUNT_ID)
    assert_account_allowed(PUBLIC_TRADEABLE_ACCOUNT_ID)


def test_constructor_blocks_high_yield_account() -> None:
    with pytest.raises(AdapterError, match="forbidden|RESTRICTED"):
        PublicAdapter(
            api_token="secret",
            account_id="2OG64143",
            access_token="tok",
        )


def test_requires_credentials() -> None:
    with pytest.raises(AdapterError, match="credentials missing"):
        PublicAdapter(api_token="", access_token=None)


def test_default_account_is_tradeable_brokerage() -> None:
    adapter = PublicAdapter(
        api_token="secret",
        access_token="tok",
        account_id=None,
    )
    assert adapter.account_id == PUBLIC_TRADEABLE_ACCOUNT_ID


@pytest.mark.asyncio
async def test_protected_sell_refused() -> None:
    adapter = PublicAdapter(
        api_token="secret",
        access_token="tok",
        account_id="5OH85517",
        protected_symbols=frozenset({"AAPL", "MSFT"}),
    )
    intent = OrderIntent(
        strategy_id="test",
        venue=Venue.PUBLIC,
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.SELL,
        quantity=Decimal("1"),
        limit_price=Decimal("190"),
        mode=ExecutionMode.PAPER,
    )
    pre = await adapter.preflight_order(intent)
    assert pre.ok is False
    assert any("protected" in m.lower() for m in pre.messages)


@pytest.mark.asyncio
async def test_limit_only_and_no_shorting() -> None:
    adapter = PublicAdapter(
        api_token="secret",
        access_token="tok",
        account_id="5OH85517",
    )
    no_limit = OrderIntent(
        strategy_id="test",
        venue=Venue.PUBLIC,
        symbol="SPY",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        limit_price=None,
        mode=ExecutionMode.PAPER,
    )
    pre = await adapter.preflight_order(no_limit)
    assert pre.ok is False
    assert any("limit" in m.lower() for m in pre.messages)

    short = OrderIntent(
        strategy_id="test",
        venue=Venue.PUBLIC,
        symbol="SPY",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.SELL,
        quantity=Decimal("1"),
        limit_price=Decimal("500"),
        mode=ExecutionMode.PAPER,
        metadata={"open_close_indicator": "OPEN"},
    )
    pre2 = await adapter.preflight_order(short)
    assert pre2.ok is False
    assert any("short" in m.lower() for m in pre2.messages)


@pytest.mark.asyncio
async def test_public_mocked_quote_balance_preflight_order_cancel() -> None:
    account_id = "5OH85517"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/personal/access-tokens"):
            return httpx.Response(200, json={"accessToken": "bearer-tok"})
        assert request.headers.get("Authorization", "").startswith("Bearer ")

        if path.endswith("/quotes") and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "quotes": [
                        {
                            "instrument": {"symbol": "SPY", "type": "EQUITY"},
                            "outcome": "SUCCESS",
                            "bid": "520.00",
                            "ask": "520.10",
                            "last": "520.05",
                            "volume": "1000000",
                        }
                    ]
                },
            )
        if path.endswith("/portfolio/v2"):
            return httpx.Response(
                200,
                json={
                    "accountId": account_id,
                    "accountType": "BROKERAGE",
                    "buyingPower": {
                        "cashOnlyBuyingPower": "900.00",
                        "buyingPower": "900.00",
                    },
                    "cash": "900.00",
                    "positions": [
                        {
                            "instrument": {"symbol": "QQQ", "type": "EQUITY"},
                            "quantity": "2",
                            "currentValue": "900",
                            "costBasis": {"unitCost": "440", "totalCost": "880"},
                        }
                    ],
                    "orders": [],
                    "equity": [],
                },
            )
        if path.endswith("/preflight/single-leg"):
            body = request.read()
            assert b"LIMIT" in body
            return httpx.Response(
                200,
                json={
                    "orderValue": "52.01",
                    "estimatedCost": "52.01",
                    "estimatedCommission": "0.00",
                    "buyingPowerRequirement": "52.01",
                },
            )
        if path.endswith(f"/trading/{account_id}/order") and request.method == "POST":
            return httpx.Response(200, json={"orderId": "11111111-1111-1111-1111-111111111111"})
        if "/order/" in path and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "orderId": "11111111-1111-1111-1111-111111111111",
                    "status": "NEW",
                    "side": "BUY",
                    "type": "LIMIT",
                    "quantity": "0.1",
                    "limitPrice": "520.10",
                    "instrument": {"symbol": "SPY", "type": "EQUITY"},
                },
            )
        if "/order/" in path and request.method == "DELETE":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": path})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(
        transport=transport, base_url="https://api.public.com", timeout=30.0
    )
    adapter = PublicAdapter(
        api_token="secret-key",
        account_id=account_id,
        allow_live=False,
        mode=ExecutionMode.DEMO,
        client=client,
        protected_symbols=frozenset({"AAPL"}),
    )

    quote = await adapter.get_quote("SPY")
    assert quote.venue == Venue.PUBLIC
    assert quote.asset_class == AssetClass.EQUITY
    assert quote.bid == Decimal("520.00")

    balance = await adapter.get_balance()
    assert balance == Decimal("900.00")

    positions = await adapter.get_positions()
    assert any(p.symbol == "QQQ" for p in positions)

    intent = OrderIntent(
        id="11111111-1111-1111-1111-111111111111",
        strategy_id="test",
        venue=Venue.PUBLIC,
        symbol="SPY",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("0.1"),
        limit_price=Decimal("520.10"),
        mode=ExecutionMode.DEMO,
    )
    pre = await adapter.preflight_order(intent)
    assert pre.ok is True
    assert pre.estimated_cost_usd == Decimal("52.01")

    result = await adapter.place_order(intent)
    venue_id = getattr(result, "venue_order_id", None) or "11111111-1111-1111-1111-111111111111"
    status = await adapter.get_order_status(str(venue_id))
    assert status.venue_order_id == venue_id
    assert await adapter.cancel_order(str(venue_id)) is True

    await adapter.aclose()


@pytest.mark.asyncio
async def test_live_place_refused_without_flag() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access-tokens"):
            return httpx.Response(200, json={"accessToken": "t"})
        if request.url.path.endswith("/portfolio/v2"):
            return httpx.Response(
                200,
                json={
                    "buyingPower": {"cashOnlyBuyingPower": "1000"},
                    "positions": [],
                    "orders": [],
                    "equity": [],
                    "accountId": "5OH85517",
                    "accountType": "BROKERAGE",
                },
            )
        if request.url.path.endswith("/preflight/single-leg"):
            return httpx.Response(
                200,
                json={"estimatedCost": "10", "estimatedCommission": "0", "orderValue": "10"},
            )
        return httpx.Response(404, json={})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://api.public.com",
    )
    adapter = PublicAdapter(
        api_token="secret",
        account_id="5OH85517",
        allow_live=False,
        mode=ExecutionMode.DEMO,
        client=client,
    )
    intent = OrderIntent(
        strategy_id="test",
        venue=Venue.PUBLIC,
        symbol="SPY",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=Decimal("0.01"),
        limit_price=Decimal("520"),
        mode=ExecutionMode.LIVE,
    )
    with pytest.raises(AdapterError, match="PUBLIC_ALLOW_LIVE|live"):
        await adapter.place_order(intent)
    await adapter.aclose()
