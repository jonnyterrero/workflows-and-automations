"""Public.com Trading API async REST adapter.

Env:
  PUBLIC_API_TOKEN / PUBLIC_API_SECRET_KEY  — Personal Access Token secret
  PUBLIC_ACCOUNT_ID                        — default brokerage 5OH85517
  PUBLIC_BASE_URL                          — default https://api.public.com
  PUBLIC_ALLOW_LIVE                        — must be true for live execution
  PUBLIC_TOKEN_VALIDITY_MINUTES            — access-token TTL (default 60)

Safety (config/public-sleeve-policy.yaml):
  - Hard-blocks forbidden high-yield cash account 2OG64143
  - Defaults to tradeable brokerage 5OH85517
  - Limit-only / no-options / no-shorting
  - Protected-position sell protection (dividend basket + Pelosi/congress tracker)
  - Live locked unless PUBLIC_ALLOW_LIVE=true (+ shared RiskEngine graduation)
"""

from __future__ import annotations

import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import yaml
from trading_core.config import (
    DEFAULT_POLICY_PATH,
    DEFAULT_PROTECTED_SYMBOLS,
    load_protected_symbols_from_policy,
)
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

PUBLIC_DEFAULT_BASE = "https://api.public.com"
PUBLIC_TRADEABLE_ACCOUNT_ID = "5OH85517"
PUBLIC_FORBIDDEN_ACCOUNT_ID = "2OG64143"
PUBLIC_FEE_BPS = Decimal("0")


def _env(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value is not None and value != "":
            return value
    return default


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def load_forbidden_account_ids(path: Path | str | None = None) -> frozenset[str]:
    """Load forbidden account ids from public-sleeve-policy.yaml (fallback hardcoded)."""
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    ids: set[str] = {PUBLIC_FORBIDDEN_ACCOUNT_ID}
    if policy_path.is_file():
        with policy_path.open() as fh:
            data = yaml.safe_load(fh) or {}
        for row in (data.get("accounts") or {}).get("forbidden") or []:
            account_id = str(row.get("id") or "").strip()
            if account_id:
                ids.add(account_id)
    return frozenset(ids)


def load_tradeable_account_id(path: Path | str | None = None) -> str:
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    if policy_path.is_file():
        with policy_path.open() as fh:
            data = yaml.safe_load(fh) or {}
        tradeable = (data.get("accounts") or {}).get("tradeable") or {}
        account_id = str(tradeable.get("id") or "").strip()
        if account_id:
            return account_id
    return PUBLIC_TRADEABLE_ACCOUNT_ID


def assert_account_allowed(
    account_id: str,
    *,
    forbidden: frozenset[str] | None = None,
) -> None:
    blocked = forbidden or frozenset({PUBLIC_FORBIDDEN_ACCOUNT_ID})
    if account_id.strip() in blocked:
        raise AdapterError(
            f"Public.com account {account_id} is forbidden "
            f"(RESTRICTED_NO_TRADING / high-yield). "
            f"Use tradeable brokerage {PUBLIC_TRADEABLE_ACCOUNT_ID}."
        )


def infer_instrument_type(symbol: str, asset_class: AssetClass | None = None) -> str:
    if asset_class == AssetClass.CRYPTO:
        return "CRYPTO"
    if asset_class == AssetClass.EQUITY:
        return "EQUITY"
    # Heuristic: crypto pairs or common tickers with USD suffix
    upper = symbol.upper()
    if "-" in upper or upper.endswith("USD") or upper in {"BTC", "ETH", "SOL", "UNI", "ADA"}:
        return "CRYPTO"
    return "EQUITY"


class PublicAdapter(VenueAdapter):
    venue = Venue.PUBLIC

    def __init__(
        self,
        *,
        api_token: str | None = None,
        account_id: str | None = None,
        base_url: str | None = None,
        allow_live: bool | None = None,
        client: httpx.AsyncClient | None = None,
        mode: ExecutionMode = ExecutionMode.PAPER,
        fee_bps: Decimal = PUBLIC_FEE_BPS,
        protected_symbols: frozenset[str] | None = None,
        policy_path: str | Path | None = None,
        access_token: str | None = None,
        token_validity_minutes: int | None = None,
    ) -> None:
        self.api_token = api_token if api_token is not None else _env(
            "PUBLIC_API_TOKEN",
            "PUBLIC_API_SECRET_KEY",
        )
        if not self.api_token and access_token is None:
            raise AdapterError(
                "Public credentials missing: set PUBLIC_API_TOKEN "
                "(or PUBLIC_API_SECRET_KEY)"
            )

        policy = Path(policy_path) if policy_path else DEFAULT_POLICY_PATH
        self.forbidden_accounts = load_forbidden_account_ids(policy)
        default_account = load_tradeable_account_id(policy)
        self.account_id = (
            account_id
            if account_id is not None
            else (_env("PUBLIC_ACCOUNT_ID", default=default_account) or default_account)
        )
        assert_account_allowed(self.account_id, forbidden=self.forbidden_accounts)

        if allow_live is None:
            allow_live = _truthy(_env("PUBLIC_ALLOW_LIVE", default="false"))
        self.allow_live = bool(allow_live)

        self.base_url = (
            base_url or _env("PUBLIC_BASE_URL", default=PUBLIC_DEFAULT_BASE) or PUBLIC_DEFAULT_BASE
        ).rstrip("/")
        self.fee_bps = fee_bps
        self.mode = (
            ExecutionMode.LIVE
            if (mode == ExecutionMode.LIVE and self.allow_live)
            else (ExecutionMode.DEMO if mode == ExecutionMode.DEMO else ExecutionMode.PAPER)
        )
        if mode == ExecutionMode.LIVE and not self.allow_live:
            self.mode = ExecutionMode.DEMO

        self.protected_symbols = protected_symbols or load_protected_symbols_from_policy(policy)
        if not self.protected_symbols:
            self.protected_symbols = DEFAULT_PROTECTED_SYMBOLS

        self._token_validity_minutes = token_validity_minutes or int(
            _env("PUBLIC_TOKEN_VALIDITY_MINUTES", default="60") or "60"
        )
        self._access_token = access_token
        self._token_expires_at = 0.0 if access_token is None else time.time() + 3600
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(base_url=self.base_url, timeout=30.0)
        self._orders: dict[str, OrderIntent] = {}
        self._portfolio_cache: dict[str, Any] | None = None
        self._error_streak = 0

    @property
    def error_streak(self) -> int:
        return self._error_streak

    async def _ensure_access_token(self) -> str:
        if self._access_token and time.time() < self._token_expires_at - 30:
            return self._access_token
        if not self.api_token:
            raise AdapterError("Public API token secret missing for refresh")
        try:
            response = await self._client.post(
                "/userapiauthservice/personal/access-tokens",
                json={
                    "validityInMinutes": self._token_validity_minutes,
                    "secret": self.api_token,
                },
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            self._error_streak += 1
            raise AdapterError(f"Public auth transport error: {exc}") from exc
        if response.status_code >= 400:
            self._error_streak += 1
            raise AdapterError(
                f"Public auth failed: {response.status_code} {response.text[:500]}"
            )
        payload = response.json()
        token = payload.get("accessToken") or payload.get("access_token")
        if not token:
            self._error_streak += 1
            raise AdapterError("Public auth response missing accessToken")
        self._access_token = str(token)
        self._token_expires_at = time.time() + (self._token_validity_minutes * 60)
        self._error_streak = 0
        return self._access_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {"Accept": "application/json", "Content-Type": "application/json"}
        if auth:
            token = await self._ensure_access_token()
            headers["Authorization"] = f"Bearer {token}"

        try:
            response = await self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            self._error_streak += 1
            raise AdapterError(f"Public transport error on {method} {path}: {exc}") from exc

        if response.status_code >= 400:
            self._error_streak += 1
            raise AdapterError(
                f"Public {method} {path} failed: {response.status_code} {response.text[:500]}"
            )
        if not response.content:
            self._error_streak = 0
            return {}
        try:
            payload = response.json()
        except ValueError as exc:
            self._error_streak += 1
            raise AdapterError(f"Public {method} {path} returned non-JSON") from exc
        self._error_streak = 0
        return payload if isinstance(payload, dict) else {"data": payload}

    async def _portfolio(self, *, refresh: bool = False) -> dict[str, Any]:
        if self._portfolio_cache is not None and not refresh:
            return self._portfolio_cache
        data = await self._request(
            "GET",
            f"/userapigateway/trading/{self.account_id}/portfolio/v2",
        )
        self._portfolio_cache = data
        return data

    async def get_quote(self, symbol: str) -> VenueQuote:
        instrument_type = infer_instrument_type(symbol)
        data = await self._request(
            "POST",
            f"/userapigateway/marketdata/{self.account_id}/quotes",
            json_body={
                "instruments": [{"symbol": symbol.upper(), "type": instrument_type}],
            },
        )
        quotes = data.get("quotes") or []
        if not quotes:
            raise AdapterError(f"Public: no quote for {symbol}")
        row = quotes[0]
        if str(row.get("outcome") or "SUCCESS").upper() not in ("SUCCESS", ""):
            raise AdapterError(f"Public quote failed for {symbol}: {row.get('outcome')}")

        instrument = row.get("instrument") or {}
        itype = str(instrument.get("type") or instrument_type).upper()
        asset_class = AssetClass.CRYPTO if itype == "CRYPTO" else AssetClass.EQUITY
        bid = _dec(row.get("bid"))
        ask = _dec(row.get("ask"))
        last = _dec(row.get("last"))
        vol = _dec(row.get("volume"))
        return VenueQuote(
            venue=Venue.PUBLIC,
            symbol=str(instrument.get("symbol") or symbol).upper(),
            asset_class=asset_class,
            bid=bid,
            ask=ask,
            last=last,
            volume_24h=vol,
            fee_bps=self.fee_bps,
            raw=row,
        )

    async def get_positions(self) -> list[Position]:
        data = await self._portfolio(refresh=True)
        positions: list[Position] = []
        for item in data.get("positions") or []:
            instrument = item.get("instrument") or {}
            symbol = str(instrument.get("symbol") or "").upper()
            qty = _dec(item.get("quantity") or 0) or Decimal(0)
            if not symbol or qty == 0:
                continue
            itype = str(instrument.get("type") or "EQUITY").upper()
            asset_class = AssetClass.CRYPTO if itype == "CRYPTO" else AssetClass.EQUITY
            cost = item.get("costBasis") or {}
            avg = _dec(cost.get("unitCost")) or Decimal(0)
            mv = _dec(item.get("currentValue"))
            positions.append(
                Position(
                    venue=Venue.PUBLIC,
                    symbol=symbol,
                    asset_class=asset_class,
                    quantity=qty,
                    avg_cost=avg,
                    market_value=mv,
                    mode=self.mode,
                    metadata=item,
                )
            )
        return positions

    async def get_balance(self) -> Decimal:
        data = await self._portfolio(refresh=True)
        bp = data.get("buyingPower") or {}
        # Prefer cash-only buying power per sleeve policy (never_exceed: cashOnlyBuyingPower).
        cash_only = _dec(bp.get("cashOnlyBuyingPower"))
        if cash_only is not None:
            return cash_only
        cash = _dec(data.get("cash"))
        if cash is not None:
            return cash
        buying = _dec(bp.get("buyingPower"))
        return buying or Decimal(0)

    def _guard_intent_policy(self, intent: OrderIntent) -> list[str]:
        messages: list[str] = []
        # Hard-block forbidden account at every order boundary.
        try:
            assert_account_allowed(self.account_id, forbidden=self.forbidden_accounts)
        except AdapterError as exc:
            messages.append(str(exc))

        if intent.asset_class == AssetClass.BINARY_EVENT:
            messages.append("Public adapter does not support binary event markets")

        # Limit-only
        if intent.limit_price is None or intent.limit_price <= 0:
            messages.append("limit_price required (market orders prohibited)")

        # No options
        itype = str((intent.metadata or {}).get("instrument_type") or "").upper()
        if itype in ("OPTION", "OPTIONS"):
            messages.append("options trading prohibited by public-sleeve-policy")

        # No shorting: SELL only to close (openCloseIndicator CLOSE); refuse sell-to-open.
        oci = str((intent.metadata or {}).get("open_close_indicator") or "").upper()
        if intent.side == OrderSide.SELL and oci in ("OPEN", "SELL_TO_OPEN"):
            messages.append("shorting prohibited (no sell-to-open)")

        # Protected positions — never sell automated-plan holdings.
        if intent.side == OrderSide.SELL and intent.symbol.upper() in self.protected_symbols:
            messages.append(
                f"protected position: refusing sell of {intent.symbol.upper()} "
                "(automated plan / dividend basket / congress tracker)"
            )

        if intent.mode == ExecutionMode.LIVE and not self.allow_live:
            messages.append("live trading disabled; set PUBLIC_ALLOW_LIVE=true")

        return messages

    async def preflight_order(self, intent: OrderIntent) -> PreflightResult:
        policy_msgs = self._guard_intent_policy(intent)
        if policy_msgs:
            return PreflightResult(ok=False, messages=policy_msgs)

        instrument_type = infer_instrument_type(intent.symbol, intent.asset_class)
        body = {
            "instrument": {"symbol": intent.symbol.upper(), "type": instrument_type},
            "orderSide": intent.side.value.upper(),
            "orderType": "LIMIT",
            "expiration": {"timeInForce": "DAY"},
            "quantity": str(intent.quantity),
            "limitPrice": str(intent.limit_price),
            "equityMarketSession": "CORE",
            "validateOrder": True,
            "useMargin": False,
        }
        # Never send openCloseIndicator=OPEN on sells (shorting).
        if intent.side == OrderSide.SELL:
            body["openCloseIndicator"] = "CLOSE"

        try:
            preview = await self._request(
                "POST",
                f"/userapigateway/trading/{self.account_id}/preflight/single-leg",
                json_body=body,
            )
        except AdapterError as exc:
            return PreflightResult(ok=False, messages=[str(exc)])

        cost = _dec(preview.get("estimatedCost") or preview.get("orderValue")) or (
            intent.quantity * (intent.limit_price or Decimal(0))
        )
        fee = _dec(preview.get("estimatedCommission") or preview.get("estimatedExecutionFee")) or Decimal(0)
        balance = await self.get_balance()
        ok = intent.side == OrderSide.SELL or cost + fee <= balance
        msgs: list[str] = []
        if not ok:
            msgs.append(f"insufficient cash-only buying power: need {cost + fee}, have {balance}")
        return PreflightResult(
            ok=ok,
            estimated_cost_usd=cost,
            estimated_fee_usd=fee,
            buying_power_after_usd=(
                balance - cost - fee if intent.side == OrderSide.BUY else balance
            ),
            messages=msgs,
            raw=preview,
        )

    async def place_order(self, intent: OrderIntent) -> Fill | OrderIntent:
        if intent.mode == ExecutionMode.LIVE and not self.allow_live:
            raise AdapterError("Public live trading refused without PUBLIC_ALLOW_LIVE=true")

        policy_msgs = self._guard_intent_policy(intent)
        if policy_msgs:
            raise AdapterError("; ".join(policy_msgs))

        pre = await self.preflight_order(intent)
        if not pre.ok:
            raise AdapterError("; ".join(pre.messages) or "preflight failed")

        instrument_type = infer_instrument_type(intent.symbol, intent.asset_class)
        order_id = intent.id if _is_uuid(intent.id) else str(uuid4())
        body: dict[str, Any] = {
            "orderId": order_id,
            "instrument": {"symbol": intent.symbol.upper(), "type": instrument_type},
            "orderSide": intent.side.value.upper(),
            "orderType": "LIMIT",
            "expiration": {"timeInForce": "DAY"},
            "quantity": str(intent.quantity),
            "limitPrice": str(intent.limit_price),
            "equityMarketSession": "CORE",
        }
        if intent.side == OrderSide.SELL:
            body["openCloseIndicator"] = "CLOSE"

        data = await self._request(
            "POST",
            f"/userapigateway/trading/{self.account_id}/order",
            json_body=body,
        )
        venue_order_id = str(data.get("orderId") or order_id)
        self._portfolio_cache = None  # invalidate after mutation

        updated = intent.model_copy(
            update={
                "venue_order_id": venue_order_id,
                "state": OrderState.SUBMITTED,
                "id": order_id,
            }
        )
        self._orders[venue_order_id] = updated

        try:
            status = await self.get_order_status(venue_order_id)
        except AdapterError:
            return updated

        if status.state == OrderState.FILLED:
            fill_price = intent.limit_price or Decimal(0)
            return Fill(
                order_id=order_id,
                venue=Venue.PUBLIC,
                symbol=intent.symbol.upper(),
                side=intent.side,
                quantity=intent.quantity,
                price=fill_price,
                fee_usd=pre.estimated_fee_usd or Decimal(0),
                mode=self.mode,
                venue_fill_id=venue_order_id,
                metadata={"venue_order_id": venue_order_id, **(data if isinstance(data, dict) else {})},
            )
        return status

    async def cancel_order(self, venue_order_id: str) -> bool:
        await self._request(
            "DELETE",
            f"/userapigateway/trading/{self.account_id}/order/{venue_order_id}",
        )
        if venue_order_id in self._orders:
            self._orders[venue_order_id] = self._orders[venue_order_id].transition(
                OrderState.CANCELED
            )
        self._portfolio_cache = None
        return True

    async def get_order_status(self, venue_order_id: str) -> OrderIntent:
        data = await self._request(
            "GET",
            f"/userapigateway/trading/{self.account_id}/order/{venue_order_id}",
        )
        status = _map_public_state(str(data.get("status") or ""))
        cached = self._orders.get(venue_order_id)
        if cached is None:
            instrument = data.get("instrument") or {}
            side = OrderSide.BUY if str(data.get("side") or "").upper() == "BUY" else OrderSide.SELL
            itype = str(instrument.get("type") or "EQUITY").upper()
            return OrderIntent(
                id=venue_order_id,
                strategy_id="public",
                venue=Venue.PUBLIC,
                symbol=str(instrument.get("symbol") or "").upper(),
                asset_class=AssetClass.CRYPTO if itype == "CRYPTO" else AssetClass.EQUITY,
                side=side,
                quantity=_dec(data.get("quantity") or data.get("filledQuantity") or 1) or Decimal(1),
                limit_price=_dec(data.get("limitPrice")),
                mode=self.mode,
                state=status,
                venue_order_id=venue_order_id,
            )
        updated = cached.transition(status)
        self._orders[venue_order_id] = updated
        return updated

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(str(value))


def _is_uuid(value: str) -> bool:
    parts = value.split("-")
    return len(parts) == 5 and len(value) == 36


def _map_public_state(status: str) -> OrderState:
    normalized = status.upper()
    if normalized in ("FILLED",):
        return OrderState.FILLED
    if normalized in ("CANCELLED", "QUEUED_CANCELLED", "EXPIRED"):
        return OrderState.CANCELED
    if normalized in ("REJECTED",):
        return OrderState.REJECTED
    return OrderState.SUBMITTED
