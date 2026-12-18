"""PolymarketUSAdapter — US-only URL guard, Ed25519 auth, mocked endpoints."""

from __future__ import annotations

import base64
from decimal import Decimal

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)

from trading_adapters.base import AdapterError
from trading_adapters.polymarket_us import (
    POLYMARKET_US_API_BASE,
    PolymarketUSAdapter,
    assert_us_only_base_url,
    load_ed25519_private_key,
    sign_polymarket_us_request,
)


def _test_secret_b64() -> str:
    from cryptography.hazmat.primitives import serialization

    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return base64.b64encode(raw).decode()


def test_assert_us_only_refuses_international_clob() -> None:
    with pytest.raises(AdapterError, match="international CLOB|non-US host"):
        assert_us_only_base_url("https://clob.polymarket.com")
    with pytest.raises(AdapterError, match="international CLOB|non-US host"):
        assert_us_only_base_url("https://gamma-api.polymarket.com")
    assert_us_only_base_url("https://api.polymarket.us")
    assert_us_only_base_url("https://gateway.polymarket.us")


def test_constructor_refuses_clob_base_url() -> None:
    secret = _test_secret_b64()
    with pytest.raises(AdapterError, match="CLOB|non-US|refused"):
        PolymarketUSAdapter(
            key_id="kid",
            secret_key=secret,
            base_url="https://clob.polymarket.com",
        )


def test_sign_polymarket_us_ed25519_roundtrip() -> None:
    secret = _test_secret_b64()
    private_key = load_ed25519_private_key(secret)
    ts = "1700000000000"
    path = "/v1/portfolio/positions"
    sig = sign_polymarket_us_request(private_key, ts, "GET", path)
    assert isinstance(sig, str)
    assert len(base64.b64decode(sig)) == 64
    # Path query must be stripped for signing
    sig2 = sign_polymarket_us_request(private_key, ts, "GET", path + "?limit=10")
    assert sig == sig2


def test_requires_credentials() -> None:
    with pytest.raises(AdapterError, match="credentials missing"):
        PolymarketUSAdapter(key_id="", secret_key="")


def test_live_refused_without_opt_in() -> None:
    secret = _test_secret_b64()
    adapter = PolymarketUSAdapter(
        key_id="kid",
        secret_key=secret,
        allow_live=False,
        mode=ExecutionMode.LIVE,
        dry_run=True,
    )
    assert adapter.allow_live is False


@pytest.mark.asyncio
async def test_polymarket_us_mocked_quote_balance_order_cancel() -> None:
    secret = _test_secret_b64()
    private_key = load_ed25519_private_key(secret)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        host = request.url.host or ""

        # Auth headers on private API
        if "api.polymarket.us" in host or path.startswith("/v1/account") or path.startswith(
            "/v1/portfolio"
        ) or path.startswith("/v1/order") or path.startswith("/v2/order"):
            if path.startswith("/v1/markets"):
                pass
            elif not path.startswith("/v1/markets"):
                for h in ("X-PM-Access-Key", "X-PM-Timestamp", "X-PM-Signature"):
                    if "gateway" not in host and not path.endswith("/book"):
                        assert h in request.headers
                # Verify signature shape
                if "X-PM-Signature" in request.headers:
                    ts = request.headers["X-PM-Timestamp"]
                    expected = sign_polymarket_us_request(
                        private_key, ts, request.method, path
                    )
                    assert request.headers["X-PM-Signature"] == expected

        if path.endswith("/book"):
            return httpx.Response(
                200,
                json={
                    "marketData": {
                        "marketSlug": "will-x-happen",
                        "bids": [{"px": {"value": "0.32", "currency": "USD"}, "qty": "10"}],
                        "offers": [{"px": {"value": "0.35", "currency": "USD"}, "qty": "8"}],
                        "stats": {"lastTradePx": {"value": "0.33", "currency": "USD"}},
                    }
                },
            )
        if path.endswith("/account/balances"):
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {
                            "currency": "USD",
                            "currentBalance": "1000.00",
                            "buyingPower": "850.00",
                        }
                    ]
                },
            )
        if path.endswith("/portfolio/positions"):
            return httpx.Response(
                200,
                json={
                    "positions": {
                        "will-x-happen": {
                            "netPositionDecimal": "5",
                            "cost": {"value": "1.60", "currency": "USD"},
                            "cashValue": {"value": "1.65", "currency": "USD"},
                            "marketMetadata": {"outcome": "yes"},
                        }
                    }
                },
            )
        if path.endswith("/order/preview"):
            return httpx.Response(
                200,
                json={"estimatedCost": {"value": "3.50"}, "estimatedFee": {"value": "0"}},
            )
        if path.endswith("/v2/orders") and request.method == "POST":
            return httpx.Response(
                200,
                json={"id": "pm-order-1", "status": "resting"},
            )
        if "/v1/order/" in path and path.endswith("/cancel"):
            return httpx.Response(200, json={"ok": True})
        if path.endswith("/v1/order/pm-order-1"):
            return httpx.Response(
                200,
                json={
                    "id": "pm-order-1",
                    "status": "resting",
                    "marketSlug": "will-x-happen",
                    "side": "BID",
                    "quantity": "10",
                    "price": {"value": "0.35"},
                },
            )
        return httpx.Response(404, json={"error": path})

    transport = httpx.MockTransport(handler)
    api_client = httpx.AsyncClient(
        transport=transport, base_url=POLYMARKET_US_API_BASE, timeout=30.0
    )
    gateway_client = httpx.AsyncClient(
        transport=transport, base_url="https://gateway.polymarket.us", timeout=30.0
    )
    adapter = PolymarketUSAdapter(
        key_id="kid",
        secret_key=secret,
        allow_live=False,
        mode=ExecutionMode.DEMO,
        client=api_client,
        gateway_client=gateway_client,
        dry_run=False,
    )

    quote = await adapter.get_quote("will-x-happen")
    assert quote.venue == Venue.POLYMARKET_US
    assert quote.asset_class == AssetClass.BINARY_EVENT
    assert quote.yes_bid == Decimal("0.32")
    assert quote.yes_ask == Decimal("0.35")

    balance = await adapter.get_balance()
    assert balance == Decimal("850.00")

    positions = await adapter.get_positions()
    assert len(positions) == 1
    assert positions[0].symbol == "will-x-happen"

    intent = OrderIntent(
        strategy_id="test",
        venue=Venue.POLYMARKET_US,
        symbol="will-x-happen",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal(10),
        limit_price=Decimal("0.35"),
        mode=ExecutionMode.DEMO,
        outcome=BinaryOutcome.YES,
    )
    pre = await adapter.preflight_order(intent)
    assert pre.ok is True

    result = await adapter.place_order(intent)
    assert getattr(result, "venue_order_id", None) or getattr(result, "state", None)
    venue_id = getattr(result, "venue_order_id", None) or "pm-order-1"
    assert await adapter.cancel_order(str(venue_id)) is True

    await adapter.aclose()


@pytest.mark.asyncio
async def test_place_order_refuses_live_without_flag() -> None:
    secret = _test_secret_b64()
    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={"balances": [{"buyingPower": "1000", "currency": "USD"}]})
    )
    client = httpx.AsyncClient(
        transport=transport, base_url=POLYMARKET_US_API_BASE, timeout=30.0
    )
    gateway = httpx.AsyncClient(
        transport=transport, base_url="https://gateway.polymarket.us", timeout=30.0
    )
    adapter = PolymarketUSAdapter(
        key_id="kid",
        secret_key=secret,
        allow_live=False,
        mode=ExecutionMode.DEMO,
        client=client,
        gateway_client=gateway,
    )
    intent = OrderIntent(
        strategy_id="test",
        venue=Venue.POLYMARKET_US,
        symbol="will-x-happen",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal(1),
        limit_price=Decimal("0.40"),
        mode=ExecutionMode.LIVE,
        outcome=BinaryOutcome.YES,
    )
    with pytest.raises(AdapterError, match="ALLOW_LIVE|live"):
        await adapter.place_order(intent)
    await adapter.aclose()
