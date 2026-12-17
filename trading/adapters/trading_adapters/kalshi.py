"""Kalshi async REST adapter — defaults to Demo; RSA-PSS request signing.

Env:
  KALSHI_API_KEY_ID       — API key id from Kalshi
  KALSHI_PRIVATE_KEY_PEM  — PEM private key (or path via KALSHI_PRIVATE_KEY_PATH)
  KALSHI_BASE_URL         — optional; defaults to demo
  KALSHI_ALLOW_PRODUCTION — must be "true" to hit production URLs
"""

from __future__ import annotations

import base64
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from trading_core.models import (
    AssetClass,
    BinaryOutcome,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    OrderState,
    Position,
    Venue,
    VenueQuote,
)

from trading_adapters.base import AdapterError, PreflightResult, VenueAdapter

KALSHI_DEMO_BASE = "https://demo-api.kalshi.co/trade-api/v2"
KALSHI_PROD_BASE = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_PROD_HOSTS = (
    "api.elections.kalshi.com",
    "trading-api.kalshi.com",
    "api.kalshi.com",
)


def load_private_key(
    pem: str | None = None,
    path: str | None = None,
) -> RSAPrivateKey:
    raw = pem or os.getenv("KALSHI_PRIVATE_KEY_PEM")
    key_path = path or os.getenv("KALSHI_PRIVATE_KEY_PATH")
    if not raw and key_path:
        raw = Path(key_path).read_text()
    if not raw:
        raise AdapterError(
            "Kalshi credentials missing: set KALSHI_PRIVATE_KEY_PEM or KALSHI_PRIVATE_KEY_PATH"
        )
    # Support escaped newlines from env files
    raw = raw.replace("\\n", "\n")
    key = serialization.load_pem_private_key(raw.encode(), password=None)
    if not isinstance(key, RSAPrivateKey):
        raise AdapterError("Kalshi private key must be RSA")
    return key


def sign_kalshi_request(
    private_key: RSAPrivateKey,
    timestamp_ms: str,
    method: str,
    path: str,
) -> str:
    """RSA-PSS SHA256 signature over `{timestamp}{METHOD}{path}` (no query string)."""
    path_only = path.split("?")[0]
    message = f"{timestamp_ms}{method.upper()}{path_only}".encode()
    signature = private_key.sign(
        message,
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode()


def assert_base_url_allowed(base_url: str, *, allow_production: bool) -> None:
    host = httpx.URL(base_url).host or ""
    is_prod = any(host == h or host.endswith("." + h) for h in KALSHI_PROD_HOSTS)
    # Also treat non-demo kalshi hosts as production
    if "demo-api" not in host and "kalshi" in host:
        is_prod = True
    if is_prod and not allow_production:
        raise AdapterError(
            f"Kalshi production URL refused ({base_url}). "
            "Set KALSHI_ALLOW_PRODUCTION=true to opt in explicitly."
        )


class KalshiAdapter(VenueAdapter):
    venue = Venue.KALSHI

    def __init__(
        self,
        *,
        api_key_id: str | None = None,
        private_key: RSAPrivateKey | None = None,
        base_url: str | None = None,
        allow_production: bool | None = None,
        client: httpx.AsyncClient | None = None,
        mode: ExecutionMode = ExecutionMode.DEMO,
    ) -> None:
        self.api_key_id = api_key_id or os.getenv("KALSHI_API_KEY_ID")
        if not self.api_key_id:
            raise AdapterError("KALSHI_API_KEY_ID is required")

        allow = (
            allow_production
            if allow_production is not None
            else os.getenv("KALSHI_ALLOW_PRODUCTION", "false").lower() in ("1", "true", "yes")
        )
        self.base_url = (base_url or os.getenv("KALSHI_BASE_URL") or KALSHI_DEMO_BASE).rstrip("/")
        assert_base_url_allowed(self.base_url, allow_production=allow)

        self._private_key = private_key or load_private_key()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(base_url=self.base_url, timeout=30.0)
        self.mode = mode if mode != ExecutionMode.LIVE else (
            ExecutionMode.LIVE if allow else ExecutionMode.DEMO
        )
        self._orders: dict[str, OrderIntent] = {}

    def _auth_headers(self, method: str, path: str) -> dict[str, str]:
        # Path for signing includes the /trade-api/v2 prefix used by Kalshi
        full_path = path if path.startswith("/trade-api/") else f"/trade-api/v2{path}"
        if self.base_url.endswith("/trade-api/v2") and not path.startswith("/trade-api/"):
            # httpx client base already includes /trade-api/v2; request path is relative
            sign_path = f"/trade-api/v2{path}"
        else:
            sign_path = full_path
        ts = str(int(time.time() * 1000))
        sig = sign_kalshi_request(self._private_key, ts, method, sign_path)
        return {
            "KALSHI-ACCESS-KEY": self.api_key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": sig,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = self._auth_headers(method, path)
        response = await self._client.request(
            method,
            path,
            params=params,
            json=json_body,
            headers=headers,
        )
        if response.status_code >= 400:
            raise AdapterError(
                f"Kalshi {method} {path} failed: {response.status_code} {response.text[:500]}"
            )
        if not response.content:
            return {}
        return response.json()

    async def get_quote(self, symbol: str) -> VenueQuote:
        # Market ticker lookup
        data = await self._request("GET", f"/markets/{symbol}")
        market = data.get("market") or data
        yes_bid = _cents_to_decimal(market.get("yes_bid"))
        yes_ask = _cents_to_decimal(market.get("yes_ask"))
        no_bid = _cents_to_decimal(market.get("no_bid"))
        no_ask = _cents_to_decimal(market.get("no_ask"))
        last = _cents_to_decimal(market.get("last_price"))
        return VenueQuote(
            venue=Venue.KALSHI,
            symbol=market.get("ticker") or symbol,
            asset_class=AssetClass.BINARY_EVENT,
            bid=yes_bid,
            ask=yes_ask,
            last=last,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=no_bid,
            no_ask=no_ask,
            fee_bps=Decimal(7),
            expiry=_parse_ts(market.get("close_time") or market.get("expiration_time")),
            settlement_source=market.get("settlement_source"),
            raw=market,
        )

    async def get_positions(self) -> list[Position]:
        data = await self._request("GET", "/portfolio/positions")
        positions: list[Position] = []
        for item in data.get("market_positions") or data.get("positions") or []:
            qty = Decimal(str(item.get("position") or item.get("total_traded") or 0))
            if qty == 0:
                continue
            avg = _cents_to_decimal(item.get("average_price")) or Decimal(0)
            positions.append(
                Position(
                    venue=Venue.KALSHI,
                    symbol=item.get("ticker") or item.get("market_ticker") or "",
                    asset_class=AssetClass.BINARY_EVENT,
                    quantity=abs(qty),
                    avg_cost=avg,
                    market_value=None,
                    outcome=BinaryOutcome.YES if qty > 0 else BinaryOutcome.NO,
                    mode=self.mode,
                    metadata=item,
                )
            )
        return positions

    async def get_balance(self) -> Decimal:
        data = await self._request("GET", "/portfolio/balance")
        # Kalshi returns balance in cents
        balance_cents = data.get("balance")
        if balance_cents is None:
            balance_cents = (data.get("portfolio") or {}).get("balance", 0)
        return Decimal(str(balance_cents)) / Decimal(100)

    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        if intent.asset_class != AssetClass.BINARY_EVENT:
            return PreflightResult(ok=False, messages=["Kalshi only supports binary event markets"])
        if intent.limit_price is None:
            return PreflightResult(ok=False, messages=["limit_price required"])
        balance = await self.get_balance()
        notional = intent.quantity * intent.limit_price
        fee = notional * Decimal("0.07")  # rough demo fee estimate
        ok = intent.side == OrderSide.SELL or (notional + fee) <= balance
        return PreflightResult(
            ok=ok,
            estimated_cost_usd=notional,
            estimated_fee_usd=fee,
            buying_power_after_usd=balance - notional - fee if intent.side == OrderSide.BUY else balance,
            messages=[] if ok else [f"insufficient balance: {balance}"],
            raw={"balance": str(balance)},
        )

    async def place_order(self, intent: OrderIntent) -> Fill | OrderIntent:
        pre = await self.preflight_order(intent)
        if not pre.ok:
            raise AdapterError("; ".join(pre.messages) or "preflight failed")

        # Kalshi prices are in cents (1-99)
        price_cents = int((intent.limit_price or Decimal(0)) * 100)
        action = "buy" if intent.side == OrderSide.BUY else "sell"
        yes_or_no = (intent.outcome or BinaryOutcome.YES).value

        body = {
            "ticker": intent.symbol,
            "action": action,
            "side": yes_or_no,
            "type": "limit",
            "count": int(intent.quantity),
            "yes_price": price_cents if yes_or_no == "yes" else None,
            "no_price": price_cents if yes_or_no == "no" else None,
            "client_order_id": intent.id,
        }
        # Drop None values
        body = {k: v for k, v in body.items() if v is not None}

        data = await self._request("POST", "/portfolio/orders", json_body=body)
        order = data.get("order") or data
        venue_order_id = str(order.get("order_id") or order.get("id") or uuid4())
        status = str(order.get("status") or "").lower()

        updated = intent.model_copy(
            update={
                "venue_order_id": venue_order_id,
                "state": OrderState.FILLED
                if status in ("executed", "filled")
                else OrderState.SUBMITTED,
            }
        )
        self._orders[venue_order_id] = updated

        if updated.state == OrderState.FILLED:
            fill_price = intent.limit_price or Decimal(0)
            return Fill(
                order_id=intent.id,
                venue=Venue.KALSHI,
                symbol=intent.symbol,
                side=intent.side,
                quantity=intent.quantity,
                price=fill_price,
                fee_usd=pre.estimated_fee_usd or Decimal(0),
                mode=self.mode,
                venue_fill_id=str(order.get("fill_id") or venue_order_id),
                metadata=order,
            )
        return updated

    async def cancel_order(self, venue_order_id: str) -> bool:
        await self._request("DELETE", f"/portfolio/orders/{venue_order_id}")
        if venue_order_id in self._orders:
            self._orders[venue_order_id] = self._orders[venue_order_id].transition(
                OrderState.CANCELED
            )
        return True

    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        data = await self._request("GET", f"/portfolio/orders/{venue_order_id}")
        order = data.get("order") or data
        status = str(order.get("status") or "").lower()
        state = OrderState.SUBMITTED
        if status in ("executed", "filled"):
            state = OrderState.FILLED
        elif status in ("canceled", "cancelled"):
            state = OrderState.CANCELED
        elif status in ("resting", "pending", "open"):
            state = OrderState.SUBMITTED

        base = self._orders.get(venue_order_id)
        if base is None:
            return OrderIntent(
                id=str(order.get("client_order_id") or venue_order_id),
                strategy_id="kalshi",
                venue=Venue.KALSHI,
                symbol=str(order.get("ticker") or ""),
                asset_class=AssetClass.BINARY_EVENT,
                side=OrderSide.BUY if order.get("action") == "buy" else OrderSide.SELL,
                quantity=Decimal(str(order.get("remaining_count") or order.get("count") or 1)),
                limit_price=_cents_to_decimal(order.get("yes_price") or order.get("no_price")),
                mode=self.mode,
                state=state,
                venue_order_id=venue_order_id,
                outcome=BinaryOutcome.YES
                if order.get("side") == "yes"
                else BinaryOutcome.NO,
            )
        return base.transition(state)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _cents_to_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    # Kalshi may return cents as int or already-dollar float
    num = Decimal(str(value))
    if num > 1:
        return num / Decimal(100)
    return num


def _parse_ts(value: Any):
    if not value:
        return None
    from datetime import datetime

    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
