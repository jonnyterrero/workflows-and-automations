"""Public read-only market data feeds for Stage 0 paper pricing.

All endpoints are read-only. No order submission. When ``LIVE_FEEDS_ENABLED`` is
false (default), callers should skip network I/O. On any network/timeout error
the feed returns ``None`` so PaperAdapter can fall back to simulated quotes.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from trading_core.models import AssetClass, Venue, VenueQuote

logger = logging.getLogger("trading_adapters.feeds")

DEFAULT_CRYPTO_SYMBOLS = ("BTC", "ETH", "SOL", "UNI", "ADA")
DEFAULT_EQUITY_SYMBOLS = (
    "VOO",
    "VXUS",
    "QQQM",
    "SMH",
    "NLR",
    "GLD",
    "IBIT",
    "SGOV",
)

OKX_PUBLIC_TICKER = "https://www.okx.com/api/v5/market/ticker"
COINBASE_PUBLIC_TICKER = "https://api.exchange.coinbase.com/products/{product}/ticker"
KALSHI_PUBLIC_MARKETS = "https://api.elections.kalshi.com/trade-api/v2/markets"
POLYMARKET_GAMMA_MARKETS = "https://gamma-api.polymarket.com/markets"
STOOQ_QUOTE = "https://stooq.com/q/l/?s={symbol}&f=sd2t2ohlcv&h&e=csv"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
POLYGON_PREV = "https://api.polygon.io/v2/aggs/ticker/{symbol}/prev"


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _normalize_crypto(symbol: str) -> str:
    s = symbol.upper().strip()
    for suffix in ("-USD", "-USDT", "-USDC", "/USD", "/USDT"):
        if s.endswith(suffix):
            return s[: -len(suffix)]
    return s


def is_crypto_feed_symbol(symbol: str) -> bool:
    """True only for real crypto pairs (BTC-USD, ETH-USDT, …) — never event slugs."""
    s = symbol.upper().strip()
    base = _normalize_crypto(s)
    if base in DEFAULT_CRYPTO_SYMBOLS:
        return True
    # Explicit short pair form only (reject WILL-CHINA-INVADE-…-USDT style garbage).
    for suffix in ("-USD", "-USDT", "-USDC", "/USD", "/USDT"):
        if s.endswith(suffix):
            root = s[: -len(suffix)]
            return root in DEFAULT_CRYPTO_SYMBOLS or (
                1 <= len(root) <= 10 and root.isalpha()
            )
    return False


def looks_like_prediction_market(symbol: str) -> bool:
    """Heuristic: Kalshi tickers / Polymarket slugs must not hit OKX/Coinbase."""
    s = symbol.upper().strip()
    if s.startswith(("KX", "PMUS", "PM-")):
        return True
    # Long hyphenated Polymarket-style slugs
    if "-" in s and (len(s) > 20 or s.count("-") >= 3):
        return True
    return False


@dataclass
class FeedHealth:
    name: str
    ok: bool
    detail: str = ""
    last_success_at: datetime | None = None
    last_error: str | None = None


@dataclass
class LiveMarketFeeds:
    """Async public market data client with per-feed health tracking."""

    enabled: bool = False
    timeout_seconds: float = 8.0
    polygon_api_key: str | None = None
    _client: httpx.AsyncClient | None = field(default=None, repr=False)
    health: dict[str, FeedHealth] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("okx", "coinbase", "kalshi", "polymarket", "equity", "polygon"):
            self.health[name] = FeedHealth(name=name, ok=False, detail="not_queried")

    @classmethod
    def from_env(cls) -> LiveMarketFeeds:
        enabled = os.getenv("LIVE_FEEDS_ENABLED", "").lower() in ("1", "true", "yes")
        polygon = (os.getenv("POLYGON_API_KEY") or "").strip() or None
        return cls(enabled=enabled, polygon_api_key=polygon)

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                headers={"User-Agent": "trading-adapters-live-feeds/0.4"},
                follow_redirects=True,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "feeds": {
                name: {
                    "ok": h.ok,
                    "detail": h.detail,
                    "last_success_at": (
                        h.last_success_at.isoformat() if h.last_success_at else None
                    ),
                    "last_error": h.last_error,
                }
                for name, h in self.health.items()
            },
        }

    def _mark_ok(self, name: str, detail: str = "ok") -> None:
        self.health[name] = FeedHealth(
            name=name,
            ok=True,
            detail=detail,
            last_success_at=datetime.now(UTC),
        )

    def _mark_err(self, name: str, err: str) -> None:
        prev = self.health.get(name)
        self.health[name] = FeedHealth(
            name=name,
            ok=False,
            detail="error",
            last_success_at=prev.last_success_at if prev else None,
            last_error=err[:300],
        )

    async def get_crypto_quote(self, symbol: str) -> VenueQuote | None:
        """OKX public ticker with Coinbase public fallback."""
        if not self.enabled:
            return None
        if not is_crypto_feed_symbol(symbol):
            # Never query OKX/Coinbase for prediction-market event slugs.
            return None
        base = _normalize_crypto(symbol)
        okx = await self._okx_ticker(f"{base}-USDT")
        if okx is not None:
            return okx.model_copy(update={"symbol": symbol.upper()})
        cb = await self._coinbase_ticker(f"{base}-USD")
        if cb is not None:
            return cb.model_copy(update={"symbol": symbol.upper()})
        return None

    async def _okx_ticker(self, inst_id: str) -> VenueQuote | None:
        try:
            client = await self._http()
            resp = await client.get(OKX_PUBLIC_TICKER, params={"instId": inst_id})
            resp.raise_for_status()
            payload = resp.json()
            rows = payload.get("data") or []
            if not rows:
                self._mark_err("okx", f"empty ticker for {inst_id}")
                return None
            row = rows[0]
            bid = _dec(row.get("bidPx"))
            ask = _dec(row.get("askPx"))
            last = _dec(row.get("last"))
            if last is None and bid is None and ask is None:
                self._mark_err("okx", f"no prices for {inst_id}")
                return None
            self._mark_ok("okx", f"ticker {inst_id}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=inst_id.replace("-USDT", "-USD"),
                asset_class=AssetClass.CRYPTO,
                bid=bid,
                ask=ask,
                last=last,
                volume_24h=_dec(row.get("vol24h")),
                fee_bps=Decimal("10"),
                raw={"source": "okx_public", "instId": inst_id, "row": row},
            )
        except Exception as exc:
            self._mark_err("okx", str(exc))
            logger.debug("okx ticker failed: %s", exc)
            return None

    async def _coinbase_ticker(self, product: str) -> VenueQuote | None:
        try:
            client = await self._http()
            url = COINBASE_PUBLIC_TICKER.format(product=product)
            resp = await client.get(url)
            resp.raise_for_status()
            row = resp.json()
            bid = _dec(row.get("bid"))
            ask = _dec(row.get("ask"))
            last = _dec(row.get("price"))
            if last is None and bid is None and ask is None:
                self._mark_err("coinbase", f"no prices for {product}")
                return None
            self._mark_ok("coinbase", f"ticker {product}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=product,
                asset_class=AssetClass.CRYPTO,
                bid=bid,
                ask=ask,
                last=last,
                fee_bps=Decimal("10"),
                raw={"source": "coinbase_public", "product": product, "row": row},
            )
        except Exception as exc:
            self._mark_err("coinbase", str(exc))
            logger.debug("coinbase ticker failed: %s", exc)
            return None

    @staticmethod
    def _stooq_enabled() -> bool:
        """Stooq is often 404; opt-in only so logs stay clean. Yahoo is default."""
        return (os.getenv("STOOQ_ENABLED") or "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

    async def get_equity_quote(self, symbol: str) -> VenueQuote | None:
        """Polygon (if key) → Yahoo; Stooq only when ``STOOQ_ENABLED=true``."""
        if not self.enabled:
            return None
        sym = symbol.upper().strip()
        if self.polygon_api_key:
            q = await self._polygon_prev(sym)
            if q is not None:
                return q
        if self._stooq_enabled():
            q = await self._stooq_quote(sym)
            if q is not None:
                return q
        return await self._yahoo_quote(sym)

    async def _polygon_prev(self, symbol: str) -> VenueQuote | None:
        try:
            client = await self._http()
            url = POLYGON_PREV.format(symbol=symbol)
            resp = await client.get(url, params={"apiKey": self.polygon_api_key})
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results") or []
            if not results:
                self._mark_err("polygon", f"empty prev for {symbol}")
                return None
            row = results[0]
            close = _dec(row.get("c"))
            if close is None:
                self._mark_err("polygon", f"no close for {symbol}")
                return None
            # Approximate a 1bp spread around prior close for paper fills
            slip = close * Decimal("0.0001")
            self._mark_ok("polygon", f"prev {symbol}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=symbol,
                asset_class=AssetClass.EQUITY,
                bid=close - slip,
                ask=close + slip,
                last=close,
                fee_bps=Decimal("0"),
                raw={"source": "polygon_prev", "row": row},
            )
        except Exception as exc:
            self._mark_err("polygon", str(exc))
            logger.debug("polygon quote failed: %s", exc)
            return None

    async def _stooq_quote(self, symbol: str) -> VenueQuote | None:
        try:
            client = await self._http()
            # Stooq US tickers use lowercase + .us suffix
            stooq_sym = f"{symbol.lower()}.us"
            url = STOOQ_QUOTE.format(symbol=stooq_sym)
            resp = await client.get(url)
            resp.raise_for_status()
            text = resp.text.strip()
            lines = [ln for ln in text.splitlines() if ln.strip()]
            if len(lines) < 2:
                self._mark_err("equity", f"stooq empty for {symbol}")
                return None
            # CSV: Symbol,Date,Time,Open,High,Low,Close,Volume
            cols = [c.strip() for c in lines[1].split(",")]
            if len(cols) < 7:
                self._mark_err("equity", f"stooq bad csv for {symbol}")
                return None
            close = _dec(cols[6])
            if close is None or close <= 0:
                self._mark_err("equity", f"stooq no close for {symbol}")
                return None
            slip = close * Decimal("0.0001")
            self._mark_ok("equity", f"stooq {symbol}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=symbol,
                asset_class=AssetClass.EQUITY,
                bid=close - slip,
                ask=close + slip,
                last=close,
                volume_24h=_dec(cols[7]) if len(cols) > 7 else None,
                fee_bps=Decimal("0"),
                raw={"source": "stooq", "row": cols},
            )
        except Exception as exc:
            self._mark_err("equity", f"stooq: {exc}")
            logger.debug("stooq quote failed: %s", exc)
            return None

    async def _yahoo_quote(self, symbol: str) -> VenueQuote | None:
        try:
            client = await self._http()
            url = YAHOO_CHART.format(symbol=symbol)
            resp = await client.get(url, params={"interval": "1d", "range": "1d"})
            resp.raise_for_status()
            payload = resp.json()
            result = (payload.get("chart") or {}).get("result") or []
            if not result:
                self._mark_err("equity", f"yahoo empty for {symbol}")
                return None
            meta = result[0].get("meta") or {}
            price = _dec(meta.get("regularMarketPrice") or meta.get("previousClose"))
            if price is None or price <= 0:
                self._mark_err("equity", f"yahoo no price for {symbol}")
                return None
            slip = price * Decimal("0.0001")
            self._mark_ok("equity", f"yahoo {symbol}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=symbol,
                asset_class=AssetClass.EQUITY,
                bid=price - slip,
                ask=price + slip,
                last=price,
                fee_bps=Decimal("0"),
                raw={"source": "yahoo", "meta": meta},
            )
        except Exception as exc:
            self._mark_err("equity", f"yahoo: {exc}")
            logger.debug("yahoo quote failed: %s", exc)
            return None

    async def get_kalshi_markets(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Read-only Kalshi public markets listing (elections host is public)."""
        if not self.enabled:
            return []
        try:
            client = await self._http()
            resp = await client.get(
                KALSHI_PUBLIC_MARKETS,
                params={"limit": limit, "status": "open"},
            )
            resp.raise_for_status()
            payload = resp.json()
            markets = payload.get("markets") or []
            self._mark_ok("kalshi", f"{len(markets)} markets")
            return list(markets)
        except Exception as exc:
            self._mark_err("kalshi", str(exc))
            logger.debug("kalshi markets failed: %s", exc)
            return []

    async def get_kalshi_quote(self, ticker: str) -> VenueQuote | None:
        if not self.enabled:
            return None
        try:
            client = await self._http()
            resp = await client.get(
                KALSHI_PUBLIC_MARKETS,
                params={"ticker": ticker, "limit": 1},
            )
            resp.raise_for_status()
            markets = (resp.json() or {}).get("markets") or []
            if not markets:
                # Fallback: scan open markets for ticker match
                markets = [
                    m
                    for m in await self.get_kalshi_markets(limit=100)
                    if str(m.get("ticker") or "").upper() == ticker.upper()
                ]
            if not markets:
                self._mark_err("kalshi", f"no market {ticker}")
                return None
            m = markets[0]

            def _kalshi_price(dollar_key: str, cent_key: str) -> Decimal | None:
                dollars = _dec(m.get(dollar_key))
                if dollars is not None:
                    return min(max(dollars, Decimal("0.01")), Decimal("0.99"))
                cents = _dec(m.get(cent_key))
                if cents is None:
                    return None
                if cents > 1:
                    cents = cents / Decimal("100")
                return min(max(cents, Decimal("0.01")), Decimal("0.99"))

            yb = _kalshi_price("yes_bid_dollars", "yes_bid")
            ya = _kalshi_price("yes_ask_dollars", "yes_ask")
            lt = _kalshi_price("last_price_dollars", "last_price") or yb or ya
            if lt is None:
                return None
            self._mark_ok("kalshi", f"ticker {ticker}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=ticker.upper(),
                asset_class=AssetClass.BINARY_EVENT,
                bid=yb,
                ask=ya,
                last=lt,
                yes_bid=yb,
                yes_ask=ya,
                no_bid=(Decimal("1") - ya) if ya else None,
                no_ask=(Decimal("1") - yb) if yb else None,
                fee_bps=Decimal("7"),
                settlement_source="kalshi_public",
                raw={"source": "kalshi_public", "market": m},
            )
        except Exception as exc:
            self._mark_err("kalshi", str(exc))
            return None

    async def get_polymarket_markets(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Read-only Gamma API — research / cross-venue odds only, never orders."""
        if not self.enabled:
            return []
        try:
            client = await self._http()
            resp = await client.get(
                POLYMARKET_GAMMA_MARKETS,
                params={"limit": limit, "active": "true", "closed": "false"},
            )
            resp.raise_for_status()
            payload = resp.json()
            markets = payload if isinstance(payload, list) else payload.get("markets") or []
            self._mark_ok("polymarket", f"{len(markets)} markets")
            return list(markets)[:limit]
        except Exception as exc:
            self._mark_err("polymarket", str(exc))
            logger.debug("polymarket gamma failed: %s", exc)
            return []

    async def get_polymarket_quote(self, slug_or_id: str) -> VenueQuote | None:
        if not self.enabled:
            return None
        try:
            client = await self._http()
            resp = await client.get(
                POLYMARKET_GAMMA_MARKETS,
                params={"slug": slug_or_id},
            )
            if resp.status_code >= 400:
                resp = await client.get(
                    POLYMARKET_GAMMA_MARKETS,
                    params={"id": slug_or_id},
                )
            resp.raise_for_status()
            payload = resp.json()
            markets = payload if isinstance(payload, list) else [payload]
            if not markets:
                self._mark_err("polymarket", f"no market {slug_or_id}")
                return None
            m = markets[0]
            # outcomePrices often JSON string "[\"0.45\",\"0.55\"]"
            prices_raw = m.get("outcomePrices") or m.get("outcome_prices")
            yes = no = None
            if isinstance(prices_raw, str):
                import json

                try:
                    arr = json.loads(prices_raw)
                    if arr:
                        yes = _dec(arr[0])
                    if len(arr) > 1:
                        no = _dec(arr[1])
                except json.JSONDecodeError:
                    pass
            elif isinstance(prices_raw, list) and prices_raw:
                yes = _dec(prices_raw[0])
                if len(prices_raw) > 1:
                    no = _dec(prices_raw[1])
            if yes is None:
                yes = _dec(m.get("lastTradePrice") or m.get("probability"))
            if yes is None:
                return None
            yes = min(max(yes, Decimal("0.01")), Decimal("0.99"))
            if no is None:
                no = min(max(Decimal("1") - yes, Decimal("0.01")), Decimal("0.99"))
            slip = Decimal("0.01")
            # Preserve Gamma slug casing (lookups are case-sensitive).
            market_sym = str(m.get("slug") or slug_or_id)
            self._mark_ok("polymarket", f"market {market_sym}")
            return VenueQuote(
                venue=Venue.PAPER,
                symbol=market_sym,
                asset_class=AssetClass.BINARY_EVENT,
                bid=max(yes - slip, Decimal("0.01")),
                ask=min(yes + slip, Decimal("0.99")),
                last=yes,
                yes_bid=max(yes - slip, Decimal("0.01")),
                yes_ask=min(yes + slip, Decimal("0.99")),
                no_bid=max(no - slip, Decimal("0.01")),
                no_ask=min(no + slip, Decimal("0.99")),
                fee_bps=Decimal("0"),
                settlement_source="polymarket_gamma",
                raw={"source": "polymarket_gamma", "market": m},
            )
        except Exception as exc:
            self._mark_err("polymarket", str(exc))
            return None

    async def get_quote(self, symbol: str, *, asset_hint: str | None = None) -> VenueQuote | None:
        """Route symbol to the appropriate public feed."""
        if not self.enabled:
            return None
        raw = symbol.strip()
        sym = raw.upper()
        hint = (asset_hint or "").lower()
        if hint == "crypto" or is_crypto_feed_symbol(sym):
            return await self.get_crypto_quote(sym)
        if hint == "binary_event" or looks_like_prediction_market(raw):
            if sym.startswith("KX"):
                return await self.get_kalshi_quote(sym)
            # Gamma market slugs are lowercase; do not uppercase the lookup key.
            return await self.get_polymarket_quote(raw)
        # Equities / ETFs (watchlist + common)
        if hint == "equity" or sym in DEFAULT_EQUITY_SYMBOLS or "-" not in sym:
            return await self.get_equity_quote(sym)
        # Unknown hyphenated symbols are not crypto — do not hit OKX/Coinbase.
        return None
