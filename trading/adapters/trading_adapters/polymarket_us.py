"""Polymarket US async REST adapter — docs.polymarket.us API surface only.

Env (preferred Phase 3 names, with Phase 1 stub aliases):
  POLYMARKET_US_KEY_ID / POLYMARKET_US_API_KEY
  POLYMARKET_US_SECRET_KEY / POLYMARKET_US_API_SECRET
  POLYMARKET_US_BASE_URL       — default https://api.polymarket.us
  POLYMARKET_US_GATEWAY_URL    — default https://gateway.polymarket.us (public books)
  POLYMARKET_US_ALLOW_LIVE     — must be true for live order submission

Safety:
  - Strictly refuses international CLOB hosts (clob.polymarket.com, etc.)
  - Defaults to paper/dry-run; refuses live place_order unless ALLOW_LIVE
  - Binary share prices constrained to $0.01–$0.99
"""

from __future__ import annotations

import base64
import os
import time
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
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

POLYMARKET_US_API_BASE = "https://api.polymarket.us"
POLYMARKET_US_GATEWAY_BASE = "https://gateway.polymarket.us"
POLYMARKET_US_FEE_BPS = Decimal("0")

# International / non-US CLOB hosts — never allowed for this adapter.
_FORBIDDEN_HOST_FRAGMENTS = (
    "clob.polymarket.com",
    "clob-staging.polymarket.com",
    "gamma-api.polymarket.com",
    "strapi-matic.poly.market",
)


def _env(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value is not None and value != "":
            return value
    return default


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def load_ed25519_private_key(secret_key: str) -> Ed25519PrivateKey:
    """Decode Polymarket US secret key (base64) into an Ed25519 private key."""
    raw = secret_key.strip()
    try:
        decoded = base64.b64decode(raw)
    except Exception as exc:
        raise AdapterError("POLYMARKET_US_SECRET_KEY must be base64-encoded") from exc
    if len(decoded) < 32:
        raise AdapterError("POLYMARKET_US_SECRET_KEY too short for Ed25519")
    return Ed25519PrivateKey.from_private_bytes(decoded[:32])


def sign_polymarket_us_request(
    private_key: Ed25519PrivateKey,
    timestamp_ms: str,
    method: str,
    path: str,
) -> str:
    """Ed25519 signature over `{timestamp}{METHOD}{path}` (no query string)."""
    path_only = path.split("?")[0]
    message = f"{timestamp_ms}{method.upper()}{path_only}".encode()
    return base64.b64encode(private_key.sign(message)).decode()


def assert_us_only_base_url(base_url: str) -> None:
    """Refuse international Polymarket CLOB hosts for US/Florida compliance."""
    host = (httpx.URL(base_url).host or "").lower()
    for fragment in _FORBIDDEN_HOST_FRAGMENTS:
        if fragment in host or host.endswith(fragment):
            raise AdapterError(
                f"Polymarket international CLOB refused ({base_url}). "
                "Use docs.polymarket.us hosts (api.polymarket.us / gateway.polymarket.us)."
            )
    # Also refuse bare polymarket.com non-US API hosts that are not *.polymarket.us
    if "polymarket.com" in host and "polymarket.us" not in host:
        raise AdapterError(
            f"Polymarket non-US host refused ({base_url}). "
            "Configure POLYMARKET_US_BASE_URL to a *.polymarket.us endpoint."
        )


class PolymarketUSAdapter(VenueAdapter):
    venue = Venue.POLYMARKET_US

    def __init__(
        self,
        *,
        key_id: str | None = None,
        secret_key: str | None = None,
        base_url: str | None = None,
        gateway_url: str | None = None,
        allow_live: bool | None = None,
        client: httpx.AsyncClient | None = None,
        gateway_client: httpx.AsyncClient | None = None,
        mode: ExecutionMode = ExecutionMode.PAPER,
        fee_bps: Decimal = POLYMARKET_US_FEE_BPS,
        dry_run: bool | None = None,
    ) -> None:
        self.key_id = key_id if key_id is not None else _env(
            "POLYMARKET_US_KEY_ID",
            "POLYMARKET_US_API_KEY",
            "POLYMARKET_KEY_ID",
        )
        secret = secret_key if secret_key is not None else _env(
            "POLYMARKET_US_SECRET_KEY",
            "POLYMARKET_US_API_SECRET",
            "POLYMARKET_SECRET_KEY",
        )
        if not self.key_id or not secret:
            raise AdapterError(
                "Polymarket US credentials missing: set POLYMARKET_US_KEY_ID and "
                "POLYMARKET_US_SECRET_KEY"
            )

        if allow_live is None:
            allow_live = _truthy(_env("POLYMARKET_US_ALLOW_LIVE", default="false"))
        self.allow_live = bool(allow_live)

        self.base_url = (
            base_url
            or _env("POLYMARKET_US_BASE_URL", default=POLYMARKET_US_API_BASE)
            or POLYMARKET_US_API_BASE
        ).rstrip("/")
        self.gateway_url = (
            gateway_url
            or _env("POLYMARKET_US_GATEWAY_URL", default=POLYMARKET_US_GATEWAY_BASE)
            or POLYMARKET_US_GATEWAY_BASE
        ).rstrip("/")
        assert_us_only_base_url(self.base_url)
        assert_us_only_base_url(self.gateway_url)

        self._private_key = load_ed25519_private_key(secret)
        self.fee_bps = fee_bps
        # Default dry-run unless explicitly live-opted and mode is LIVE.
        if dry_run is None:
            dry_run = not (self.allow_live and mode == ExecutionMode.LIVE)
        self.dry_run = bool(dry_run)
        self.mode = (
            ExecutionMode.LIVE
            if (mode == ExecutionMode.LIVE and self.allow_live and not self.dry_run)
            else (ExecutionMode.DEMO if mode == ExecutionMode.DEMO else ExecutionMode.PAPER)
        )
        if mode == ExecutionMode.LIVE and not self.allow_live:
            self.mode = ExecutionMode.DEMO

        self._owns_client = client is None
        self._owns_gateway = gateway_client is None
        self._client = client or httpx.AsyncClient(base_url=self.base_url, timeout=30.0)
        self._gateway = gateway_client or httpx.AsyncClient(
            base_url=self.gateway_url, timeout=30.0
        )
        self._orders: dict[str, OrderIntent] = {}
        self._error_streak = 0

    @property
    def error_streak(self) -> int:
        return self._error_streak

    def _auth_headers(self, method: str, path: str) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        sig = sign_polymarket_us_request(self._private_key, ts, method, path)
        return {
            "X-PM-Access-Key": self.key_id,
            "X-PM-Timestamp": ts,
            "X-PM-Signature": sig,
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
        auth: bool = True,
        use_gateway: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        client = self._gateway if use_gateway else self._client
        headers: dict[str, str] = {"Accept": "application/json", "Content-Type": "application/json"}
        if auth:
            # Sign the path without query string (Polymarket US auth contract).
            headers = self._auth_headers(method, path)
        if extra_headers:
            headers.update(extra_headers)

        try:
            response = await client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            self._error_streak += 1
            raise AdapterError(
                f"Polymarket US transport error on {method} {path}: {exc}"
            ) from exc

        if response.status_code >= 400:
            self._error_streak += 1
            raise AdapterError(
                f"Polymarket US {method} {path} failed: "
                f"{response.status_code} {response.text[:500]}"
            )

        if not response.content:
            self._error_streak = 0
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            self._error_streak += 1
            raise AdapterError(f"Polymarket US {method} {path} returned non-JSON") from exc
        self._error_streak = 0
        return payload if isinstance(payload, dict) else {"data": payload}

    async def get_quote(self, symbol: str) -> VenueQuote:
        data = await self._request(
            "GET",
            f"/v1/markets/{symbol}/book",
            auth=False,
            use_gateway=True,
        )
        market = data.get("marketData") or data.get("market") or data
        bids = market.get("bids") or []
        offers = market.get("offers") or market.get("asks") or []
        stats = market.get("stats") or {}

        yes_bid = _px(bids[0] if bids else None)
        yes_ask = _px(offers[0] if offers else None)
        last = _px(stats.get("lastTradePx") or stats.get("currentPx") or stats.get("closePx"))

        # Clamp / derive NO book from YES when not provided separately.
        no_bid = (Decimal("1") - yes_ask) if yes_ask is not None else None
        no_ask = (Decimal("1") - yes_bid) if yes_bid is not None else None

        return VenueQuote(
            venue=Venue.POLYMARKET_US,
            symbol=str(market.get("marketSlug") or symbol),
            asset_class=AssetClass.BINARY_EVENT,
            bid=yes_bid,
            ask=yes_ask,
            last=last,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            no_bid=_clamp_binary(no_bid),
            no_ask=_clamp_binary(no_ask),
            fee_bps=self.fee_bps,
            raw=market,
        )

    async def get_positions(self) -> list[Position]:
        data = await self._request("GET", "/v1/portfolio/positions")
        positions_map = data.get("positions") or {}
        if isinstance(positions_map, list):
            # Some mocks / future shapes may return a list.
            iterable = {
                str(item.get("marketSlug") or item.get("slug") or i): item
                for i, item in enumerate(positions_map)
            }
        else:
            iterable = positions_map

        positions: list[Position] = []
        for slug, item in iterable.items():
            qty = _dec(item.get("netPositionDecimal") or item.get("netPosition") or 0) or Decimal(0)
            if qty == 0:
                continue
            cost = _amount(item.get("cost"))
            cash_value = _amount(item.get("cashValue"))
            avg = (cost / abs(qty)) if cost is not None and qty != 0 else Decimal(0)
            meta = item.get("marketMetadata") or {}
            outcome_raw = str(meta.get("outcome") or "").lower()
            outcome = BinaryOutcome.YES
            if "no" in outcome_raw:
                outcome = BinaryOutcome.NO
            elif qty < 0:
                outcome = BinaryOutcome.NO
            positions.append(
                Position(
                    venue=Venue.POLYMARKET_US,
                    symbol=str(slug),
                    asset_class=AssetClass.BINARY_EVENT,
                    quantity=abs(qty),
                    avg_cost=avg,
                    market_value=cash_value,
                    outcome=outcome,
                    mode=self.mode,
                    metadata=item if isinstance(item, dict) else {"raw": item},
                )
            )
        return positions

    async def get_balance(self) -> Decimal:
        data = await self._request("GET", "/v1/account/balances")
        balances = data.get("balances") or []
        for row in balances:
            currency = str(row.get("currency") or "").upper()
            if currency in ("", "USD", "USDC"):
                bp = _dec(row.get("buyingPower"))
                if bp is not None:
                    return bp
                bal = _dec(row.get("currentBalance"))
                if bal is not None:
                    return bal
        if balances:
            bp = _dec(balances[0].get("buyingPower") or balances[0].get("currentBalance"))
            if bp is not None:
                return bp
        return Decimal(0)

    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        if intent.asset_class != AssetClass.BINARY_EVENT:
            return PreflightResult(
                ok=False, messages=["Polymarket US adapter is binary-event only"]
            )
        if intent.limit_price is None:
            return PreflightResult(ok=False, messages=["limit_price required"])
        if intent.limit_price < Decimal("0.01") or intent.limit_price > Decimal("0.99"):
            return PreflightResult(
                ok=False, messages=["binary limit_price must be in [$0.01, $0.99]"]
            )
        if intent.mode == ExecutionMode.LIVE and not self.allow_live:
            return PreflightResult(
                ok=False,
                messages=["live trading disabled; set POLYMARKET_US_ALLOW_LIVE=true"],
            )

        # Prefer venue preview when available; fall back to local estimate.
        try:
            preview = await self._request(
                "POST",
                "/v1/order/preview",
                json_body=self._order_body_v1(intent),
                extra_headers={"Idempotency-Key": f"preflight-{intent.id}"},
            )
            cost = _amount(preview.get("estimatedCost") or preview.get("cost"))
            fee = _amount(preview.get("estimatedFee") or preview.get("fee"))
            balance = await self.get_balance()
            notional = cost if cost is not None else intent.quantity * intent.limit_price
            fee = fee if fee is not None else Decimal(0)
            ok = intent.side == OrderSide.SELL or (notional + fee) <= balance
            return PreflightResult(
                ok=ok,
                estimated_cost_usd=notional,
                estimated_fee_usd=fee,
                buying_power_after_usd=(
                    balance - notional - fee if intent.side == OrderSide.BUY else balance
                ),
                messages=[] if ok else [f"insufficient balance: {balance}"],
                raw=preview,
            )
        except AdapterError:
            balance = await self.get_balance()
            notional = intent.quantity * intent.limit_price
            fee = notional * self.fee_bps / Decimal(10000)
            ok = intent.side == OrderSide.SELL or (notional + fee) <= balance
            return PreflightResult(
                ok=ok,
                estimated_cost_usd=notional,
                estimated_fee_usd=fee,
                buying_power_after_usd=(
                    balance - notional - fee if intent.side == OrderSide.BUY else balance
                ),
                messages=[] if ok else [f"insufficient balance: {balance}"],
                raw={"balance": str(balance), "dry_run": self.dry_run},
            )

    async def place_order(self, intent: OrderIntent) -> Fill | OrderIntent:
        if intent.mode == ExecutionMode.LIVE and not self.allow_live:
            raise AdapterError(
                "Polymarket US live trading refused without POLYMARKET_US_ALLOW_LIVE=true"
            )
        if self.dry_run and intent.mode == ExecutionMode.LIVE:
            raise AdapterError(
                "Polymarket US dry-run active; refuse live submission "
                "(set POLYMARKET_US_ALLOW_LIVE=true and mode=LIVE with graduation)"
            )

        pre = await self.preflight_order(intent)
        if not pre.ok:
            raise AdapterError("; ".join(pre.messages) or "preflight failed")

        # Prefer YES-book v2 when trading YES; fall back to v1 intents for NO.
        if intent.outcome == BinaryOutcome.NO:
            body = self._order_body_v1(intent)
            path = "/v1/orders"
        else:
            body = self._order_body_v2(intent)
            path = "/v2/orders"

        data = await self._request(
            "POST",
            path,
            json_body=body,
            extra_headers={"Idempotency-Key": intent.id},
        )
        order = data.get("order") or data
        venue_order_id = str(order.get("id") or order.get("orderId") or uuid4())
        status = str(order.get("status") or order.get("state") or "").lower()

        updated = intent.model_copy(
            update={
                "venue_order_id": venue_order_id,
                "state": OrderState.FILLED
                if status in ("executed", "filled", "order_state_filled")
                else OrderState.SUBMITTED,
            }
        )
        self._orders[venue_order_id] = updated

        if updated.state == OrderState.FILLED:
            return Fill(
                order_id=intent.id,
                venue=Venue.POLYMARKET_US,
                symbol=intent.symbol,
                side=intent.side,
                quantity=intent.quantity,
                price=intent.limit_price or Decimal(0),
                fee_usd=pre.estimated_fee_usd or Decimal(0),
                mode=self.mode,
                venue_fill_id=str(order.get("fillId") or venue_order_id),
                metadata=order if isinstance(order, dict) else {"raw": order},
            )
        return updated

    async def cancel_order(self, venue_order_id: str) -> bool:
        await self._request("POST", f"/v1/order/{venue_order_id}/cancel")
        if venue_order_id in self._orders:
            self._orders[venue_order_id] = self._orders[venue_order_id].transition(
                OrderState.CANCELED
            )
        return True

    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        data = await self._request("GET", f"/v1/order/{venue_order_id}")
        order = data.get("order") or data
        status = str(order.get("status") or order.get("state") or "").lower()
        state = _map_pm_state(status)
        base = self._orders.get(venue_order_id)
        if base is None:
            side_raw = str(order.get("side") or order.get("intent") or "").upper()
            side = OrderSide.BUY if "BUY" in side_raw or side_raw == "BID" else OrderSide.SELL
            price = _amount(order.get("price")) or _dec(order.get("limitPrice"))
            return OrderIntent(
                id=str(order.get("clientOrderId") or venue_order_id),
                strategy_id="polymarket_us",
                venue=Venue.POLYMARKET_US,
                symbol=str(order.get("marketSlug") or order.get("symbol") or ""),
                asset_class=AssetClass.BINARY_EVENT,
                side=side,
                quantity=_dec(order.get("quantity") or order.get("qty") or 1) or Decimal(1),
                limit_price=price,
                mode=self.mode,
                state=state,
                venue_order_id=venue_order_id,
                outcome=BinaryOutcome.YES,
            )
        updated = base.transition(state)
        self._orders[venue_order_id] = updated
        return updated

    def _order_body_v2(self, intent: OrderIntent) -> dict[str, Any]:
        # YES-book: BID buys YES, ASK sells YES
        side = "BID" if intent.side == OrderSide.BUY else "ASK"
        return {
            "marketSlug": intent.symbol,
            "side": side,
            "price": {"value": str(intent.limit_price), "currency": "USD"},
            "quantity": str(intent.quantity),
            "time_in_force": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
        }

    def _order_body_v1(self, intent: OrderIntent) -> dict[str, Any]:
        if intent.outcome == BinaryOutcome.NO:
            if intent.side == OrderSide.BUY:
                intent_str = "ORDER_INTENT_BUY_SHORT"
            else:
                intent_str = "ORDER_INTENT_SELL_SHORT"
        else:
            intent_str = (
                "ORDER_INTENT_BUY_LONG"
                if intent.side == OrderSide.BUY
                else "ORDER_INTENT_SELL_LONG"
            )
        return {
            "marketSlug": intent.symbol,
            "intent": intent_str,
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": str(intent.limit_price), "currency": "USD"},
            "quantity": float(intent.quantity),
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATED",
        }

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
        if self._owns_gateway:
            await self._gateway.aclose()


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return _dec(value.get("value"))
    return Decimal(str(value))


def _amount(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return _dec(value.get("value"))
    return _dec(value)


def _px(level: Any) -> Decimal | None:
    if level is None:
        return None
    if isinstance(level, dict):
        return _clamp_binary(_amount(level.get("px") or level.get("price")))
    return _clamp_binary(_dec(level))


def _clamp_binary(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    if value < Decimal("0.01") or value > Decimal("0.99"):
        # Soft-clamp derived NO prices that can land on 0.00 / 1.00 at extremes.
        return min(max(value, Decimal("0.01")), Decimal("0.99"))
    return value


def _map_pm_state(status: str) -> OrderState:
    normalized = status.lower()
    if normalized in ("executed", "filled", "order_state_filled"):
        return OrderState.FILLED
    if normalized in ("canceled", "cancelled", "order_state_canceled", "order_state_cancelled"):
        return OrderState.CANCELED
    if normalized in ("rejected", "order_state_rejected"):
        return OrderState.REJECTED
    return OrderState.SUBMITTED
