"""Polymarket + Kalshi Intel Engine — public market snapshots & Trade Helpers.

Fetches live active markets from public APIs (Gamma + Kalshi elections host),
normalizes them into structured records, computes probability deltas vs the
previous ledger snapshot, and emits Trade Helper signals for liquid, tight-
spread markets. Never places orders. Venue timeouts must not crash a tick.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

logger = logging.getLogger("trading_worker.intel")

POLYMARKET_GAMMA_URL = "https://gamma-api.polymarket.com/markets"
KALSHI_PUBLIC_URL = "https://api.elections.kalshi.com/trade-api/v2/markets"

DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_LIMIT = 25

# Liquidity / spread gates for Trade Helper signals
MIN_HELPER_LIQUIDITY = Decimal("5000")
MIN_HELPER_VOLUME_24H = Decimal("1000")
MAX_HELPER_SPREAD = Decimal("0.08")
MIN_HELPER_DELTA = Decimal("0.02")

CATEGORIES = ("macro", "crypto", "equities", "politics", "sports", "other")

_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "macro": (
        "fed",
        "fomc",
        "cpi",
        "inflation",
        "interest rate",
        "gdp",
        "recession",
        "treasury",
        "unemployment",
        "jobs report",
        "rate cut",
        "rate hike",
        "powell",
    ),
    "crypto": (
        "bitcoin",
        "btc",
        "ethereum",
        "eth",
        "crypto",
        "solana",
        "sol",
        "defi",
        "token",
        "nft",
    ),
    "equities": (
        "stock",
        "nasdaq",
        "s&p",
        "spx",
        "equity",
        "earnings",
        "ipo",
        "nvidia",
        "apple",
        "tesla",
        "dow",
    ),
    "politics": (
        "election",
        "president",
        "senate",
        "congress",
        "trump",
        "biden",
        "harris",
        "vote",
        "governor",
        "primary",
        "democrat",
        "republican",
        "parliament",
    ),
    "sports": (
        "nfl",
        "nba",
        "mlb",
        "nhl",
        "soccer",
        "football",
        "basketball",
        "world cup",
        "super bowl",
        "championship",
        "ufc",
        "tennis",
        "olympics",
    ),
}


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _clamp_prob(value: Decimal) -> Decimal:
    return min(max(value, Decimal("0")), Decimal("1"))


def classify_category(text: str) -> str:
    """Heuristic category from question / title text."""
    hay = (text or "").lower()
    scores: dict[str, int] = {c: 0 for c in CATEGORIES if c != "other"}
    for category, keywords in _CATEGORY_KEYWORDS.items():
        for kw in keywords:
            if kw in hay:
                scores[category] += 1
    best = max(scores, key=lambda k: scores[k])
    if scores[best] <= 0:
        return "other"
    return best


@dataclass
class MarketIntelRecord:
    venue: str
    market_id: str
    slug: str | None
    ticker: str | None
    question: str
    category: str
    yes_price: Decimal
    no_price: Decimal
    spread: Decimal
    volume_24h: Decimal | None
    liquidity: Decimal | None
    captured_at: datetime
    delta_prob: Decimal | None = None

    @property
    def symbol_or_slug(self) -> str:
        if self.venue == "kalshi":
            return (self.ticker or self.market_id or "").upper()
        return self.slug or self.market_id

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in (
            "yes_price",
            "no_price",
            "spread",
            "volume_24h",
            "liquidity",
            "delta_prob",
        ):
            val = data.get(key)
            data[key] = str(val) if val is not None else None
        data["captured_at"] = self.captured_at.isoformat()
        data["symbol_or_slug"] = self.symbol_or_slug
        return data


@dataclass
class TradeHelperSignal:
    venue: str
    symbol_or_slug: str
    thesis: str
    implied_prob: Decimal
    delta_prob: Decimal | None
    suggested_side: str
    confidence: float
    risk_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "symbol_or_slug": self.symbol_or_slug,
            "thesis": self.thesis,
            "implied_prob": str(self.implied_prob),
            "delta_prob": str(self.delta_prob) if self.delta_prob is not None else None,
            "suggested_side": self.suggested_side,
            "confidence": self.confidence,
            "risk_note": self.risk_note,
        }


@dataclass
class IntelRefreshResult:
    batch_id: str
    captured_at: datetime
    snapshots: list[MarketIntelRecord] = field(default_factory=list)
    signals: list[TradeHelperSignal] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    polymarket_count: int = 0
    kalshi_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "captured_at": self.captured_at.isoformat(),
            "snapshots": [s.to_dict() for s in self.snapshots],
            "signals": [s.to_dict() for s in self.signals],
            "errors": list(self.errors),
            "polymarket_count": self.polymarket_count,
            "kalshi_count": self.kalshi_count,
        }

    def liquid_symbols(self, venue: str, *, limit: int = 5) -> list[str]:
        """Pick liquid, tight-spread market identifiers for a venue."""
        rows = [s for s in self.snapshots if s.venue == venue]
        rows.sort(
            key=lambda r: (
                -(r.liquidity or Decimal(0)),
                -(r.volume_24h or Decimal(0)),
                r.spread,
            )
        )
        out: list[str] = []
        for row in rows:
            sym = row.symbol_or_slug
            if not sym or len(sym) > 64:
                continue
            if row.spread > MAX_HELPER_SPREAD:
                continue
            out.append(sym)
            if len(out) >= limit:
                break
        return out


def parse_polymarket_market(raw: dict[str, Any], *, captured_at: datetime) -> MarketIntelRecord | None:
    """Normalize a Gamma market object into a MarketIntelRecord."""
    market_id = str(raw.get("id") or raw.get("conditionId") or "").strip()
    slug = str(raw.get("slug") or "").strip() or None
    question = str(raw.get("question") or raw.get("title") or "").strip()
    if not market_id and not slug:
        return None
    if not question:
        question = slug or market_id

    yes = no = None
    prices_raw = raw.get("outcomePrices") or raw.get("outcome_prices")
    if isinstance(prices_raw, str):
        try:
            arr = json.loads(prices_raw)
        except json.JSONDecodeError:
            arr = []
        if arr:
            yes = _dec(arr[0])
        if len(arr) > 1:
            no = _dec(arr[1])
    elif isinstance(prices_raw, list) and prices_raw:
        yes = _dec(prices_raw[0])
        if len(prices_raw) > 1:
            no = _dec(prices_raw[1])

    if yes is None:
        yes = _dec(raw.get("lastTradePrice") or raw.get("probability") or raw.get("bestBid"))
    if yes is None:
        return None
    yes = _clamp_prob(yes)
    if no is None:
        no = _clamp_prob(Decimal("1") - yes)
    else:
        no = _clamp_prob(no)

    best_bid = _dec(raw.get("bestBid"))
    best_ask = _dec(raw.get("bestAsk"))
    if best_bid is not None and best_ask is not None and best_ask >= best_bid:
        spread = _clamp_prob(best_ask - best_bid)
        yes = _clamp_prob((best_bid + best_ask) / 2)
        no = _clamp_prob(Decimal("1") - yes)
    else:
        # Approximate a one-cent book around mid when Gamma omits bid/ask.
        spread = Decimal("0.02")

    volume = _dec(raw.get("volume24hr") or raw.get("volume24h") or raw.get("volume"))
    liquidity = _dec(raw.get("liquidity") or raw.get("liquidityNum") or raw.get("liquidityClob"))

    return MarketIntelRecord(
        venue="polymarket",
        market_id=market_id or (slug or "unknown"),
        slug=slug,
        ticker=None,
        question=question,
        category=classify_category(question),
        yes_price=yes,
        no_price=no,
        spread=spread,
        volume_24h=volume,
        liquidity=liquidity,
        captured_at=captured_at,
    )


def parse_kalshi_market(raw: dict[str, Any], *, captured_at: datetime) -> MarketIntelRecord | None:
    """Normalize a Kalshi public market object into a MarketIntelRecord."""
    ticker = str(raw.get("ticker") or "").strip().upper() or None
    market_id = str(raw.get("event_ticker") or raw.get("ticker") or "").strip()
    if not ticker and not market_id:
        return None
    question = str(
        raw.get("title") or raw.get("subtitle") or raw.get("yes_sub_title") or ticker or market_id
    ).strip()

    def _cents_to_prob(v: Decimal | None) -> Decimal | None:
        if v is None:
            return None
        if v > 1:
            v = v / Decimal("100")
        return _clamp_prob(v)

    yes_bid = _cents_to_prob(_dec(raw.get("yes_bid")))
    yes_ask = _cents_to_prob(_dec(raw.get("yes_ask")))
    last = _cents_to_prob(_dec(raw.get("last_price") or raw.get("yes_price")))

    if yes_bid is not None and yes_ask is not None and yes_ask >= yes_bid:
        yes = _clamp_prob((yes_bid + yes_ask) / 2)
        spread = _clamp_prob(yes_ask - yes_bid)
    elif last is not None:
        yes = last
        spread = Decimal("0.02")
    else:
        return None
    no = _clamp_prob(Decimal("1") - yes)

    volume = _dec(raw.get("volume_24h") or raw.get("volume"))
    # Kalshi volume often in contracts; liquidity proxy from open interest / dollar volume.
    liquidity = _dec(raw.get("open_interest") or raw.get("liquidity") or raw.get("dollar_volume"))

    return MarketIntelRecord(
        venue="kalshi",
        market_id=market_id or ticker or "unknown",
        slug=None,
        ticker=ticker,
        question=question,
        category=classify_category(question),
        yes_price=yes,
        no_price=no,
        spread=spread,
        volume_24h=volume,
        liquidity=liquidity,
        captured_at=captured_at,
    )


def apply_probability_deltas(
    records: list[MarketIntelRecord],
    previous: dict[tuple[str, str], Decimal],
) -> list[MarketIntelRecord]:
    """Attach delta_prob vs previous snapshot keyed by (venue, market_id)."""
    for row in records:
        prior = previous.get((row.venue, row.market_id))
        if prior is None and row.slug:
            prior = previous.get((row.venue, row.slug))
        if prior is None and row.ticker:
            prior = previous.get((row.venue, row.ticker.upper()))
        if prior is not None:
            row.delta_prob = row.yes_price - prior
        else:
            row.delta_prob = None
    return records


def generate_trade_helpers(
    records: list[MarketIntelRecord],
    *,
    max_signals: int = 10,
) -> list[TradeHelperSignal]:
    """Build Trade Helper signals for liquid, tight-spread markets."""
    candidates: list[tuple[float, TradeHelperSignal]] = []
    for row in records:
        liq = row.liquidity or Decimal(0)
        vol = row.volume_24h or Decimal(0)
        if row.spread > MAX_HELPER_SPREAD:
            continue
        if liq < MIN_HELPER_LIQUIDITY and vol < MIN_HELPER_VOLUME_24H:
            # Allow macro/crypto with slightly lower bars when delta is meaningful.
            if row.category not in ("macro", "crypto"):
                continue
            if abs(row.delta_prob or Decimal(0)) < MIN_HELPER_DELTA:
                continue

        delta = row.delta_prob
        implied = row.yes_price
        # Prefer YES when underpriced vs 0.5 or rising; NO when overpriced / falling.
        if delta is not None and abs(delta) >= MIN_HELPER_DELTA:
            suggested = "yes" if delta > 0 else "no"
            thesis = (
                f"{row.category} mover: {row.question[:120]} "
                f"(Δprob={delta:+.3f}, mid={implied})"
            )
            confidence = min(0.9, 0.45 + float(abs(delta)) * 4 + float(liq > 0) * 0.1)
        elif implied <= Decimal("0.40"):
            suggested = "yes"
            thesis = (
                f"Underpriced YES on liquid {row.venue} {row.category} market: "
                f"{row.question[:120]} (mid={implied}, spread={row.spread})"
            )
            confidence = min(0.75, 0.4 + float(Decimal("0.50") - implied))
        elif implied >= Decimal("0.60"):
            suggested = "no"
            thesis = (
                f"Rich YES / lean NO on liquid {row.venue} {row.category} market: "
                f"{row.question[:120]} (mid={implied}, spread={row.spread})"
            )
            confidence = min(0.75, 0.4 + float(implied - Decimal("0.50")))
        else:
            continue

        risk = (
            "Paper / decision-support only — prediction markets can gap; "
            "confirm liquidity and settlement rules before any live opt-in."
        )
        if row.category in ("macro", "crypto"):
            risk += f" {row.category.title()} read-through may correlate with risk assets."

        signal = TradeHelperSignal(
            venue=row.venue,
            symbol_or_slug=row.symbol_or_slug,
            thesis=thesis,
            implied_prob=implied,
            delta_prob=delta,
            suggested_side=suggested,
            confidence=round(confidence, 3),
            risk_note=risk,
        )
        score = confidence + (0.15 if row.category in ("macro", "crypto") else 0.0)
        score += float(min(liq, Decimal("100000")) / Decimal("100000")) * 0.1
        candidates.append((score, signal))

    candidates.sort(key=lambda t: t[0], reverse=True)
    return [sig for _, sig in candidates[:max_signals]]


class IntelEngine:
    """Async fetcher + normalizer for Polymarket Gamma and Kalshi public markets."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        limit: int = DEFAULT_LIMIT,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.enabled = enabled
        self.timeout_seconds = timeout_seconds
        self.limit = limit
        self._client = client
        self._owns_client = client is None
        self.last_result: IntelRefreshResult | None = None

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                headers={"User-Agent": "trading-worker-intel-engine/0.1"},
                follow_redirects=True,
            )
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def fetch_polymarket(self) -> tuple[list[MarketIntelRecord], str | None]:
        captured_at = datetime.now(UTC)
        try:
            client = await self._http()
            resp = await client.get(
                POLYMARKET_GAMMA_URL,
                params={
                    "active": "true",
                    "closed": "false",
                    "limit": self.limit,
                    "order": "volume24hr",
                    "ascending": "false",
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            markets = payload if isinstance(payload, list) else payload.get("markets") or []
            records: list[MarketIntelRecord] = []
            for raw in markets:
                if not isinstance(raw, dict):
                    continue
                parsed = parse_polymarket_market(raw, captured_at=captured_at)
                if parsed is not None:
                    records.append(parsed)
            return records[: self.limit], None
        except Exception as exc:  # noqa: BLE001 — isolate venue failures per tick
            msg = f"polymarket: {exc}"
            logger.warning("intel polymarket fetch failed: %s", exc)
            return [], msg

    async def fetch_kalshi(self) -> tuple[list[MarketIntelRecord], str | None]:
        captured_at = datetime.now(UTC)
        try:
            client = await self._http()
            resp = await client.get(
                KALSHI_PUBLIC_URL,
                params={"status": "open", "limit": self.limit},
            )
            resp.raise_for_status()
            payload = resp.json()
            markets = payload.get("markets") or []
            records: list[MarketIntelRecord] = []
            for raw in markets:
                if not isinstance(raw, dict):
                    continue
                parsed = parse_kalshi_market(raw, captured_at=captured_at)
                if parsed is not None:
                    records.append(parsed)
            return records[: self.limit], None
        except Exception as exc:  # noqa: BLE001 — isolate venue failures per tick
            msg = f"kalshi: {exc}"
            logger.warning("intel kalshi fetch failed: %s", exc)
            return [], msg

    async def refresh(
        self,
        *,
        previous_yes_prices: dict[tuple[str, str], Decimal] | None = None,
        persist=None,
    ) -> IntelRefreshResult:
        """Fetch both venues, compute deltas, optionally persist via ledger helper.

        ``persist`` is an optional async callable ``(batch_id, records) -> None``.
        """
        batch_id = str(uuid.uuid4())
        captured_at = datetime.now(UTC)
        result = IntelRefreshResult(batch_id=batch_id, captured_at=captured_at)

        if not self.enabled:
            result.errors.append("LIVE_FEEDS_ENABLED=false; intel refresh skipped")
            self.last_result = result
            return result

        (pm_rows, pm_err), (kx_rows, kx_err) = await asyncio.gather(
            self.fetch_polymarket(),
            self.fetch_kalshi(),
        )
        if pm_err:
            result.errors.append(pm_err)
        if kx_err:
            result.errors.append(kx_err)

        records = list(pm_rows) + list(kx_rows)
        apply_probability_deltas(records, previous_yes_prices or {})
        result.snapshots = records
        result.polymarket_count = len(pm_rows)
        result.kalshi_count = len(kx_rows)
        result.signals = generate_trade_helpers(records)

        if persist is not None and records:
            try:
                await persist(batch_id, records)
            except Exception as exc:  # noqa: BLE001 — persistence must not crash tick
                msg = f"persist: {exc}"
                logger.warning("intel persist failed: %s", exc)
                result.errors.append(msg)

        self.last_result = result
        return result
