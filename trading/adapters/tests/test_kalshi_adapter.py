"""KalshiAdapter signing + mocked REST tests."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    OrderIntent,
    OrderSide,
    Venue,
)

from trading_adapters.base import AdapterError
from trading_adapters.kalshi import (
    KALSHI_DEMO_BASE,
    KalshiAdapter,
    assert_base_url_allowed,
    sign_kalshi_request,
)


@pytest.fixture
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_sign_kalshi_request_strips_query_and_verifies(rsa_key) -> None:
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    ts = "1700000000000"
    path_with_query = "/trade-api/v2/portfolio/balance?foo=1"
    sig_b64 = sign_kalshi_request(rsa_key, ts, "GET", path_with_query)
    assert isinstance(sig_b64, str)
    assert len(sig_b64) > 20

    # Query string must be stripped before signing
    message = f"{ts}GET/trade-api/v2/portfolio/balance".encode()
    rsa_key.public_key().verify(
        base64.b64decode(sig_b64),
        message,
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )


def test_production_url_refused_without_opt_in() -> None:
    with pytest.raises(AdapterError, match="production URL refused"):
        assert_base_url_allowed(
            "https://api.elections.kalshi.com/trade-api/v2",
            allow_production=False,
        )
    assert_base_url_allowed(KALSHI_DEMO_BASE, allow_production=False)


@pytest.mark.asyncio
async def test_kalshi_mocked_balance_quote_order(rsa_key) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "KALSHI-ACCESS-KEY" in request.headers
        assert "KALSHI-ACCESS-SIGNATURE" in request.headers
        assert "KALSHI-ACCESS-TIMESTAMP" in request.headers
        path = request.url.path
        if path.endswith("/portfolio/balance"):
            return httpx.Response(200, json={"balance": 50000})  # $500
        if "/markets/" in path:
            return httpx.Response(
                200,
                json={
                    "market": {
                        "ticker": "DEMO-MKT",
                        "yes_bid": 40,
                        "yes_ask": 42,
                        "no_bid": 58,
                        "no_ask": 60,
                        "last_price": 41,
                        "close_time": "2027-01-01T00:00:00Z",
                    }
                },
            )
        if path.endswith("/portfolio/orders") and request.method == "POST":
            return httpx.Response(
                200,
                json={"order": {"order_id": "ord-1", "status": "executed"}},
            )
        if "/portfolio/orders/" in path and request.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": path})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(base_url=KALSHI_DEMO_BASE, transport=transport)

    adapter = KalshiAdapter(
        api_key_id="test-key",
        private_key=rsa_key,
        base_url=KALSHI_DEMO_BASE,
        allow_production=False,
        client=client,
        mode=ExecutionMode.DEMO,
    )

    bal = await adapter.get_balance()
    assert bal == Decimal(500)

    quote = await adapter.get_quote("DEMO-MKT")
    assert quote.asset_class == AssetClass.BINARY_EVENT
    assert quote.yes_ask == Decimal("0.42")

    intent = OrderIntent(
        strategy_id="t",
        venue=Venue.KALSHI,
        symbol="DEMO-MKT",
        asset_class=AssetClass.BINARY_EVENT,
        side=OrderSide.BUY,
        quantity=Decimal(1),
        limit_price=Decimal("0.42"),
        outcome=BinaryOutcome.YES,
        mode=ExecutionMode.DEMO,
        expected_edge_pct=Decimal(5),
    )
    pre = await adapter.preflight_order(intent)
    assert pre.ok
    result = await adapter.place_order(intent)
    assert getattr(result, "venue", None) == Venue.KALSHI or result.symbol == "DEMO-MKT"

    assert await adapter.cancel_order("ord-1") is True
    await adapter.aclose()


def test_kalshi_constructor_refuses_prod_url(rsa_key) -> None:
    with pytest.raises(AdapterError, match="production URL refused"):
        KalshiAdapter(
            api_key_id="k",
            private_key=rsa_key,
            base_url="https://trading-api.kalshi.com/trade-api/v2",
            allow_production=False,
        )
