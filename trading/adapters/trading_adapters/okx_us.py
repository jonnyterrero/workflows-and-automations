"""OKX US async REST adapter — defaults to Demo with simulated-trading header.

Env (preferred Phase 2 names, with OKX_US_* aliases from Phase 1 stub):
  OKX_API_KEY / OKX_US_API_KEY
  OKX_SECRET_KEY / OKX_US_API_SECRET
  OKX_PASSPHRASE / OKX_US_PASSPHRASE
  OKX_BASE_URL / OKX_US_BASE_URL     — default https://www.okx.com
  OKX_SIMULATED / OKX_US_SIMULATED   — "1" (default) sends x-simulated-trading: 1
  OKX_ALLOW_LIVE / OKX_US_ALLOW_LIVE — must be true for non-demo / live trading

Safety:
  - Trade-only (no withdrawal / transfer endpoints)
  - Refuses non-demo trading unless explicitly opted in
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
from trading_core.models import (
    AssetClass,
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

OKX_DEFAULT_BASE = "https://www.okx.com"
OKX_DEMO_FEE_BPS = Decimal("10")

# Paths that must never be called by this adapter (funds leaving the account).
_FORBIDDEN_PATH_FRAGMENTS = (
    "/asset/withdrawal",
    "/asset/transfer",
    "/asset/withdrawal-history",
    "/finance/",
)


def _env(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value is not None and value != "":
            return value
    return default


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def sign_okx_request(
    secret_key: str,
    timestamp: str,
    method: str,
    request_path: str,
    body: str = "",
) -> str:
    """HMAC-SHA256 signature; returns Base64 digest over `{ts}{METHOD}{path}{body}`."""
    prehash = f"{timestamp}{method.upper()}{request_path}{body}"
    digest = hmac.new(
        secret_key.encode("utf-8"),
        prehash.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


def assert_demo_or_live_allowed(
    *,
    simulated: bool,
    allow_live: bool,
) -> None:
    if not simulated and not allow_live:
        raise AdapterError(
            "OKX live/non-demo trading refused. Keep OKX_SIMULATED=1 for demo, "
            "or set OKX_ALLOW_LIVE=true to opt in explicitly."
        )


def assert_trade_only_path(path: str) -> None:
    lowered = path.lower()
    for fragment in _FORBIDDEN_PATH_FRAGMENTS:
        if fragment in lowered:
            raise AdapterError(
                f"OKXUSAdapter is trade-only; refusing path containing '{fragment}'"
            )


class OKXUSAdapter(VenueAdapter):
    venue = Venue.OKX_US

    def __init__(
        self,
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        passphrase: str | None = None,
        base_url: str | None = None,
        simulated: bool | None = None,
        allow_live: bool | None = None,
        client: httpx.AsyncClient | None = None,
        mode: ExecutionMode = ExecutionMode.DEMO,
        fee_bps: Decimal = OKX_DEMO_FEE_BPS,
    ) -> None:
        self.api_key = api_key if api_key is not None else _env("OKX_API_KEY", "OKX_US_API_KEY")
        self.secret_key = (
            secret_key if secret_key is not None else _env("OKX_SECRET_KEY", "OKX_US_API_SECRET")
        )
        self.passphrase = (
            passphrase if passphrase is not None else _env("OKX_PASSPHRASE", "OKX_US_PASSPHRASE")
        )
        if not self.api_key or not self.secret_key or not self.passphrase:
            raise AdapterError(
                "OKX credentials missing: set OKX_API_KEY, OKX_SECRET_KEY, and OKX_PASSPHRASE "
                "(or OKX_US_* aliases)"
            )

        if simulated is None:
            simulated = _truthy(_env("OKX_SIMULATED", "OKX_US_SIMULATED", default="1"))
        if allow_live is None:
            allow_live = _truthy(_env("OKX_ALLOW_LIVE", "OKX_US_ALLOW_LIVE", default="false"))

        self.simulated = bool(simulated)
        self.allow_live = bool(allow_live)
        assert_demo_or_live_allowed(simulated=self.simulated, allow_live=self.allow_live)

        self.base_url = (
            base_url or _env("OKX_BASE_URL", "OKX_US_BASE_URL", default=OKX_DEFAULT_BASE) or OKX_DEFAULT_BASE
        ).rstrip("/")
        self.fee_bps = fee_bps
        self.mode = (
            ExecutionMode.DEMO
            if self.simulated
            else (ExecutionMode.LIVE if mode == ExecutionMode.LIVE else mode)
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(base_url=self.base_url, timeout=30.0)
        self._orders: dict[str, OrderIntent] = {}
        self._error_streak = 0

    @property
    def error_streak(self) -> int:
        return self._error_streak

    def _timestamp(self) -> str:
        # OKX requires ISO8601 UTC with milliseconds, e.g. 2020-12-08T09:08:57.715Z
        return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _auth_headers(self, method: str, request_path: str, body: str = "") -> dict[str, str]:
        ts = self._timestamp()
        sign = sign_okx_request(self.secret_key, ts, method, request_path, body)
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": sign,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.simulated:
            headers["x-simulated-trading"] = "1"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        assert_trade_only_path(path)
        # OKX signs the full path including query string when present.
        request_path = path
        if params:
            query = httpx.QueryParams(params)
            request_path = f"{path}?{query}"

        body = ""
        if json_body is not None:
            body = json.dumps(json_body, separators=(",", ":"))

        headers: dict[str, str] = {"Accept": "application/json", "Content-Type": "application/json"}
        if auth:
            headers = self._auth_headers(method, request_path, body)
        elif self.simulated:
            # Demo flag on public market calls keeps paper/demo routing consistent.
            headers["x-simulated-trading"] = "1"

        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                content=body.encode() if body else None,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            self._error_streak += 1
            raise AdapterError(f"OKX transport error on {method} {path}: {exc}") from exc

        if response.status_code >= 400:
            self._error_streak += 1
            raise AdapterError(
                f"OKX {method} {path} failed: {response.status_code} {response.text[:500]}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            self._error_streak += 1
            raise AdapterError(f"OKX {method} {path} returned non-JSON") from exc

        code = str(payload.get("code", "0"))
        if code != "0":
            self._error_streak += 1
            raise AdapterError(
                f"OKX {method} {path} error code={code} msg={payload.get('msg')}"
            )

        self._error_streak = 0
        return payload

    async def get_quote(self, symbol: str) -> VenueQuote:
        ticker_payload = await self._request(
            "GET",
            "/api/v5/market/ticker",
            params={"instId": symbol},
            auth=False,
        )
        ticker_rows = ticker_payload.get("data") or []
        if not ticker_rows:
            raise AdapterError(f"OKX: no ticker for {symbol}")
        ticker = ticker_rows[0]

        book_payload = await self._request(
            "GET",
            "/api/v5/market/books",
            params={"instId": symbol, "sz": "5"},
            auth=False,
        )
        book_rows = book_payload.get("data") or []
        book = book_rows[0] if book_rows else {}
        bids = book.get("bids") or []
        asks = book.get("asks") or []

        bid = _dec((bids[0][0] if bids else None) or ticker.get("bidPx"))
        ask = _dec((asks[0][0] if asks else None) or ticker.get("askPx"))
        last = _dec(ticker.get("last"))
        vol = _dec(ticker.get("vol24h") or ticker.get("volCcy24h"))

        return VenueQuote(
            venue=Venue.OKX_US,
            symbol=ticker.get("instId") or symbol,
            asset_class=AssetClass.CRYPTO,
            bid=bid,
            ask=ask,
            last=last,
            volume_24h=vol,
            fee_bps=self.fee_bps,
            raw={"ticker": ticker, "book": book},
        )

    async def get_positions(self) -> list[Position]:
        # Spot balances with non-zero holdings act as positions.
        data = await self._request("GET", "/api/v5/account/balance")
        rows = data.get("data") or []
        positions: list[Position] = []
        details = []
        if rows:
            details = rows[0].get("details") or []
        for item in details:
            avail = _dec(item.get("availBal") or item.get("cashBal") or 0) or Decimal(0)
            if avail == 0:
                continue
            ccy = str(item.get("ccy") or "")
            if ccy.upper() in ("USD", "USDT", "USDC"):
                continue
            symbol = f"{ccy}-USDT"
            eq_usd = _dec(item.get("eqUsd"))
            avg = (eq_usd / avail) if eq_usd and avail else Decimal(0)
            positions.append(
                Position(
                    venue=Venue.OKX_US,
                    symbol=symbol,
                    asset_class=AssetClass.CRYPTO,
                    quantity=avail,
                    avg_cost=avg,
                    market_value=eq_usd,
                    mode=self.mode,
                    metadata=item,
                )
            )
        return positions

    async def get_balance(self) -> Decimal:
        data = await self._request("GET", "/api/v5/account/balance")
        rows = data.get("data") or []
        if not rows:
            return Decimal(0)
        # Prefer USD/USDT available cash from details; fall back to totalEq.
        details = rows[0].get("details") or []
        for item in details:
            ccy = str(item.get("ccy") or "").upper()
            if ccy in ("USDT", "USD", "USDC"):
                bal = _dec(item.get("availBal") or item.get("cashBal"))
                if bal is not None:
                    return bal
        total = _dec(rows[0].get("totalEq"))
        return total or Decimal(0)

    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        if intent.asset_class != AssetClass.CRYPTO:
            return PreflightResult(ok=False, messages=["OKX US adapter is crypto-only"])
        if intent.limit_price is None or intent.limit_price <= 0:
            return PreflightResult(ok=False, messages=["limit_price required"])
        if not self.simulated and not self.allow_live:
            return PreflightResult(
                ok=False,
                messages=["live trading disabled; set OKX_ALLOW_LIVE=true"],
            )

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
            raw={"balance": str(balance), "simulated": self.simulated},
        )

    async def place_order(self, intent: OrderIntent) -> Fill | OrderIntent:
        if not self.simulated and not self.allow_live:
            raise AdapterError("OKX live trading refused without OKX_ALLOW_LIVE=true")

        pre = await self.preflight_order(intent)
        if not pre.ok:
            raise AdapterError("; ".join(pre.messages) or "preflight failed")

        body = {
            "instId": intent.symbol,
            "tdMode": "cash",
            "side": intent.side.value,
            "ordType": "limit",
            "sz": _fmt_sz(intent.quantity),
            "px": _fmt_sz(intent.limit_price or Decimal(0)),
            "clOrdId": intent.id.replace("-", "")[:32],
        }
        data = await self._request("POST", "/api/v5/trade/order", json_body=body)
        rows = data.get("data") or []
        row = rows[0] if rows else {}
        venue_order_id = str(row.get("ordId") or row.get("clOrdId") or uuid4())
        s_code = str(row.get("sCode") or "0")
        if s_code != "0":
            raise AdapterError(f"OKX order rejected: sCode={s_code} sMsg={row.get('sMsg')}")

        updated = intent.model_copy(
            update={
                "venue_order_id": venue_order_id,
                "state": OrderState.SUBMITTED,
            }
        )
        self._orders[venue_order_id] = updated

        # Demo/spot limit orders may rest; check status for immediate fill.
        try:
            status = await self.get_order_status(venue_order_id)
        except AdapterError:
            return updated

        if status.state == OrderState.FILLED:
            fill_price = intent.limit_price or Decimal(0)
            return Fill(
                order_id=intent.id,
                venue=Venue.OKX_US,
                symbol=intent.symbol,
                side=intent.side,
                quantity=intent.quantity,
                price=fill_price,
                fee_usd=pre.estimated_fee_usd or Decimal(0),
                mode=self.mode,
                venue_fill_id=venue_order_id,
                metadata={"venue_order_id": venue_order_id, **row},
            )
        return status

    async def cancel_order(self, venue_order_id: str) -> bool:
        # OKX cancel requires instId; look up cached order or require metadata.
        cached = self._orders.get(venue_order_id)
        if cached is None:
            raise AdapterError(
                f"OKX cancel requires known order context for {venue_order_id}; "
                "call get_order_status first or place via this adapter"
            )
        body = {"instId": cached.symbol, "ordId": venue_order_id}
        await self._request("POST", "/api/v5/trade/cancel-order", json_body=body)
        self._orders[venue_order_id] = cached.transition(OrderState.CANCELED)
        return True

    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        cached = self._orders.get(venue_order_id)
        if cached is None:
            raise AdapterError(f"OKX: unknown local order {venue_order_id}")
        data = await self._request(
            "GET",
            "/api/v5/trade/order",
            params={"instId": cached.symbol, "ordId": venue_order_id},
        )
        rows = data.get("data") or []
        row = rows[0] if rows else {}
        state = _map_okx_state(str(row.get("state") or ""))
        updated = cached.transition(state)
        self._orders[venue_order_id] = updated
        return updated

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _fmt_sz(value: Decimal) -> str:
    # OKX rejects scientific notation; normalize to plain decimal string.
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _map_okx_state(state: str) -> OrderState:
    normalized = state.lower()
    if normalized in ("filled", "fully_fill"):
        return OrderState.FILLED
    if normalized in ("canceled", "cancelled"):
        return OrderState.CANCELED
    if normalized in ("live", "partially_filled", "partially_fill"):
        return OrderState.SUBMITTED
    return OrderState.SUBMITTED
