"""OKXUSAdapter HMAC-SHA256 signing, demo header lock, mocked v5 endpoints."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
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
from trading_adapters.okx_us import (
    OKX_DEFAULT_BASE,
    OKXUSAdapter,
    assert_demo_or_live_allowed,
    assert_trade_only_path,
    sign_okx_request,
)


def test_sign_okx_request_matches_hmac_sha256() -> None:
    secret = "secret"
    ts = "2020-12-08T09:08:57.715Z"
    path = "/api/v5/account/balance"
    body = ""
    sig = sign_okx_request(secret, ts, "GET", path, body)
    expected = base64.b64encode(
        hmac.new(
            secret.encode(),
            f"{ts}GET{path}{body}".encode(),
            hashlib.sha256,
        ).digest()
    ).decode()
    assert sig == expected


def test_sign_includes_body_and_query() -> None:
    secret = "s"
    ts = "2020-12-08T09:08:57.715Z"
    path = "/api/v5/trade/order?instId=BTC-USDT"
    body = json.dumps({"instId": "BTC-USDT"}, separators=(",", ":"))
    sig = sign_okx_request(secret, ts, "POST", path, body)
    assert isinstance(sig, str)
    assert len(sig) > 20


def test_demo_lock_refuses_live_without_opt_in() -> None:
    with pytest.raises(AdapterError, match="refused"):
        assert_demo_or_live_allowed(simulated=False, allow_live=False)
    assert_demo_or_live_allowed(simulated=True, allow_live=False)
    assert_demo_or_live_allowed(simulated=False, allow_live=True)


def test_trade_only_blocks_withdrawal_paths() -> None:
    with pytest.raises(AdapterError, match="trade-only"):
        assert_trade_only_path("/api/v5/asset/withdrawal")
    assert_trade_only_path("/api/v5/trade/order")


def test_constructor_refuses_live_without_opt_in() -> None:
    with pytest.raises(AdapterError, match="refused"):
        OKXUSAdapter(
            api_key="k",
            secret_key="s",
            passphrase="p",
            simulated=False,
            allow_live=False,
        )


@pytest.mark.asyncio
async def test_okx_mocked_quote_balance_order_cancel() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.headers.get("x-simulated-trading") != "1":
            return httpx.Response(400, json={"code": "1", "msg": "missing demo header"})
        for h in ("OK-ACCESS-KEY", "OK-ACCESS-SIGN", "OK-ACCESS-TIMESTAMP", "OK-ACCESS-PASSPHRASE"):
            if path.startswith("/api/v5/account") or path.startswith("/api/v5/trade"):
                assert h in request.headers

        if path.endswith("/market/ticker"):
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "instId": "BTC-USDT",
                            "last": "95000",
                            "bidPx": "94990",
                            "askPx": "95010",
                            "vol24h": "100",
                        }
                    ],
                },
            )
        if path.endswith("/market/books"):
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [{"bids": [["94990", "1"]], "asks": [["95010", "1"]]}],
                },
            )
        if path.endswith("/account/balance"):
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "data": [
                        {
                            "totalEq": "1000",
                            "details": [
                                {"ccy": "USDT", "availBal": "1000", "cashBal": "1000"},
                                {"ccy": "BTC", "availBal": "0.01", "eqUsd": "950"},
                            ],
                        }
                    ],
                },
            )
        if path.endswith("/trade/order") and request.method == "POST":
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"ordId": "ord-1", "sCode": "0"}]},
            )
        if path.endswith("/trade/order") and request.method == "GET":
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"ordId": "ord-1", "state": "live"}]},
            )
        if path.endswith("/trade/cancel-order"):
            return httpx.Response(
                200,
                json={"code": "0", "data": [{"ordId": "ord-1", "sCode": "0"}]},
            )
        return httpx.Response(404, json={"code": "1", "msg": path})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(base_url=OKX_DEFAULT_BASE, transport=transport)
    adapter = OKXUSAdapter(
        api_key="k",
        secret_key="s",
        passphrase="p",
        simulated=True,
        allow_live=False,
        client=client,
        mode=ExecutionMode.DEMO,
    )

    bal = await adapter.get_balance()
    assert bal == Decimal(1000)

    quote = await adapter.get_quote("BTC-USDT")
    assert quote.asset_class == AssetClass.CRYPTO
    assert quote.ask == Decimal("95010")
    assert quote.bid == Decimal("94990")

    positions = await adapter.get_positions()
    assert any(p.symbol == "BTC-USDT" for p in positions)

    intent = OrderIntent(
        strategy_id="t",
        venue=Venue.OKX_US,
        symbol="BTC-USDT",
        asset_class=AssetClass.CRYPTO,
        side=OrderSide.BUY,
        quantity=Decimal("0.001"),
        limit_price=Decimal("95010"),
        mode=ExecutionMode.DEMO,
        expected_edge_pct=Decimal(12),
    )
    pre = await adapter.preflight_order(intent)
    assert pre.ok
    result = await adapter.place_order(intent)
    assert getattr(result, "venue_order_id", None) or getattr(result, "symbol", None)
    assert await adapter.cancel_order("ord-1") is True
    await adapter.aclose()


@pytest.mark.asyncio
async def test_place_order_refuses_when_not_simulated_without_live() -> None:
    # Construct with allow_live so init passes, then flip simulated off for place.
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={"code": "0", "data": []}))
    client = httpx.AsyncClient(base_url=OKX_DEFAULT_BASE, transport=transport)
    adapter = OKXUSAdapter(
        api_key="k",
        secret_key="s",
        passphrase="p",
        simulated=True,
        allow_live=False,
        client=client,
    )
    adapter.simulated = False
    intent = OrderIntent(
        strategy_id="t",
        venue=Venue.OKX_US,
        symbol="BTC-USDT",
        asset_class=AssetClass.CRYPTO,
        side=OrderSide.BUY,
        quantity=Decimal("0.001"),
        limit_price=Decimal("100"),
        mode=ExecutionMode.LIVE,
        expected_edge_pct=Decimal(12),
    )
    with pytest.raises(AdapterError, match="refused"):
        await adapter.place_order(intent)
    await adapter.aclose()
