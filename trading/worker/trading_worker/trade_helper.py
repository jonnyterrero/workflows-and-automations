"""Trade Helper Mode — decision-support setups (never places orders).

Shares the Intel Engine (Polymarket + Kalshi), Live Market Feeds (OKX US spot
crypto + Yahoo Finance ETFs/equities), and Risk Engine sizing rules. Output is
structured setups persisted to the ledger ``trade_setups`` table.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from trading_core.risk import RiskEngine

if TYPE_CHECKING:
    from trading_adapters.feeds import LiveMarketFeeds

    from trading_worker.intel import IntelEngine, MarketIntelRecord, TradeHelperSignal

logger = logging.getLogger("trading_worker.trade_helper")

# Venues allowed in Trade Helper setups (US-facing / paper-mapped).
HELPER_VENUES = frozenset({"okx_us", "public", "kalshi", "polymarket_us"})

DEFAULT_REFRESH_COOLDOWN_SECONDS = 45.0
DEFAULT_TARGET_RR = Decimal("2.0")  # target : risk
DEFAULT_STOP_PCT = Decimal("0.03")  # 3% stop for directional spot/ETF
DEFAULT_BINARY_EDGE = Decimal("0.08")  # +8¢ target / -4¢ stop on binaries

CRYPTO_WATCH = ("BTC-USD", "ETH-USD", "SOL-USD")
ETF_WATCH = ("VOO", "QQQM", "SMH", "IBIT", "GLD")


@dataclass
class TradeSetup:
    """Structured Trade Helper setup — decision support only."""

    setup_id: str
    venue: str
    symbol: str
    direction: str  # BUY / YES / NO
    thesis: str
    entry: Decimal
    target_exit: Decimal
    stop_loss: Decimal
    position_size_usd: Decimal
    risk_reward_ratio: Decimal
    confidence: float
    catalysts: list[str] = field(default_factory=list)
    risk_note: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    batch_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in (
            "entry",
            "target_exit",
            "stop_loss",
            "position_size_usd",
            "risk_reward_ratio",
        ):
            data[key] = str(data[key])
        data["confidence"] = float(self.confidence)
        data["created_at"] = self.created_at.isoformat()
        return data


def _clamp_confidence(value: float) -> float:
    return max(0.0, min(1.0, round(value, 3)))


def _map_intel_venue(venue: str) -> str:
    v = (venue or "").lower().strip()
    if v in ("polymarket", "polymarket_us"):
        return "polymarket_us"
    if v == "kalshi":
        return "kalshi"
    return v


def _size_usd(risk: RiskEngine, equity: Decimal) -> Decimal:
    """Max position size from risk engine: % equity capped by stage1 ceiling."""
    if equity <= 0:
        equity = Decimal("1000")
    max_by_pct = equity * risk.config.max_position_pct_equity / Decimal("100")
    return min(max_by_pct, risk.config.stage1_max_order_usd).quantize(Decimal("0.01"))


def setup_from_intel_signal(
    signal: TradeHelperSignal,
    *,
    equity: Decimal,
    risk: RiskEngine,
    batch_id: str | None = None,
    created_at: datetime | None = None,
) -> TradeSetup | None:
    """Convert an Intel TradeHelperSignal into a sized TradeSetup."""
    venue = _map_intel_venue(signal.venue)
    if venue not in HELPER_VENUES:
        return None

    entry = Decimal(signal.implied_prob)
    direction = "YES" if signal.suggested_side.lower() in ("yes", "y", "buy") else "NO"
    if direction == "YES":
        target = min(entry + DEFAULT_BINARY_EDGE, Decimal("0.95"))
        stop = max(entry - (DEFAULT_BINARY_EDGE / 2), Decimal("0.05"))
        risk_amt = entry - stop
        reward = target - entry
    else:
        # NO side: entry is YES mid; NO mid ≈ 1 - entry
        no_entry = (Decimal("1") - entry).quantize(Decimal("0.0001"))
        target_no = min(no_entry + DEFAULT_BINARY_EDGE, Decimal("0.95"))
        stop_no = max(no_entry - (DEFAULT_BINARY_EDGE / 2), Decimal("0.05"))
        entry = no_entry
        target = target_no
        stop = stop_no
        risk_amt = entry - stop
        reward = target - entry

    if risk_amt <= 0:
        return None
    rr = (reward / risk_amt).quantize(Decimal("0.01"))
    size = _size_usd(risk, equity)
    now = created_at or datetime.now(UTC)
    catalysts = [
        f"{signal.venue}:{signal.symbol_or_slug}",
        f"implied={signal.implied_prob}",
    ]
    if signal.delta_prob is not None:
        catalysts.append(f"delta={signal.delta_prob:+.4f}")

    return TradeSetup(
        setup_id=str(uuid.uuid4()),
        venue=venue,
        symbol=signal.symbol_or_slug,
        direction=direction,
        thesis=signal.thesis,
        entry=entry,
        target_exit=target,
        stop_loss=stop,
        position_size_usd=size,
        risk_reward_ratio=rr,
        confidence=_clamp_confidence(float(signal.confidence)),
        catalysts=catalysts,
        risk_note=signal.risk_note
        or (
            "Paper / decision-support only — leverage off; never auto-executes. "
            "Confirm liquidity and settlement rules before any live opt-in."
        ),
        created_at=now,
        batch_id=batch_id,
    )


def setup_from_spot_quote(
    *,
    venue: str,
    symbol: str,
    last: Decimal,
    equity: Decimal,
    risk: RiskEngine,
    catalysts: list[str] | None = None,
    thesis: str | None = None,
    confidence: float = 0.55,
    batch_id: str | None = None,
    created_at: datetime | None = None,
) -> TradeSetup | None:
    """Directional BUY setup with stop/target from Risk Engine R:R defaults."""
    if venue not in HELPER_VENUES or last <= 0:
        return None
    stop = (last * (Decimal("1") - DEFAULT_STOP_PCT)).quantize(Decimal("0.0001"))
    risk_amt = last - stop
    if risk_amt <= 0:
        return None
    reward = risk_amt * DEFAULT_TARGET_RR
    target = (last + reward).quantize(Decimal("0.0001"))
    size = _size_usd(risk, equity)
    now = created_at or datetime.now(UTC)
    return TradeSetup(
        setup_id=str(uuid.uuid4()),
        venue=venue,
        symbol=symbol.upper(),
        direction="BUY",
        thesis=thesis
        or (
            f"Live-feed {venue} read on {symbol.upper()} @ {last}; "
            f"risk {DEFAULT_STOP_PCT * 100}% / target R:R {DEFAULT_TARGET_RR}"
        ),
        entry=last,
        target_exit=target,
        stop_loss=stop,
        position_size_usd=size,
        risk_reward_ratio=DEFAULT_TARGET_RR,
        confidence=_clamp_confidence(confidence),
        catalysts=list(catalysts or [f"feed:{venue}:{symbol.upper()}"]),
        risk_note=(
            "Paper / decision-support only — leverage off; never places orders. "
            "Stop/target are rule-based, not a forecast."
        ),
        created_at=now,
        batch_id=batch_id,
    )


class TradeHelperEngine:
    """Generate + cache Trade Helper setups from intel + live feeds."""

    def __init__(
        self,
        *,
        risk: RiskEngine | None = None,
        feeds: LiveMarketFeeds | None = None,
        intel: IntelEngine | None = None,
        refresh_cooldown_seconds: float = DEFAULT_REFRESH_COOLDOWN_SECONDS,
    ) -> None:
        self.risk = risk or RiskEngine()
        self.feeds = feeds
        self.intel = intel
        self.refresh_cooldown_seconds = refresh_cooldown_seconds
        self._last_refresh_monotonic: float = 0.0
        self.last_batch_id: str | None = None
        self.last_setups: list[TradeSetup] = []
        self.last_errors: list[str] = []

    def cooldown_remaining(self) -> float:
        elapsed = time.monotonic() - self._last_refresh_monotonic
        remaining = self.refresh_cooldown_seconds - elapsed
        return max(0.0, remaining)

    async def generate(
        self,
        *,
        equity_usd: Decimal,
        intel_records: list[MarketIntelRecord] | None = None,
        force: bool = False,
    ) -> list[TradeSetup]:
        """Build fresh setups. Honors cooldown unless ``force`` and cache empty."""
        remaining = self.cooldown_remaining()
        if (
            not force
            and remaining > 0
            and self.last_setups
        ):
            return list(self.last_setups)

        batch_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        setups: list[TradeSetup] = []
        errors: list[str] = []

        # --- Prediction-market helpers from intel ---
        signals: list[Any] = []
        if self.intel is not None and self.intel.last_result is not None:
            signals = list(self.intel.last_result.signals)
        if not signals and intel_records is not None:
            from trading_worker.intel import generate_trade_helpers

            signals = generate_trade_helpers(intel_records)

        for sig in signals:
            setup = setup_from_intel_signal(
                sig,
                equity=equity_usd,
                risk=self.risk,
                batch_id=batch_id,
                created_at=now,
            )
            if setup is not None:
                setups.append(setup)

        # --- Spot crypto (OKX US) + ETF/equity (Public / Yahoo) via live feeds ---
        feeds_on = bool(self.feeds is not None and self.feeds.enabled)
        if feeds_on and self.feeds is not None:
            for sym in CRYPTO_WATCH:
                try:
                    quote = await self.feeds.get_quote(sym)
                    if quote is None or quote.last is None:
                        continue
                    catalysts = [f"okx_us:{sym}", "live_feed"]
                    # Attach overlapping prediction catalysts when present.
                    for sig in signals[:3]:
                        catalysts.append(
                            f"intel:{getattr(sig, 'venue', '?')}:{getattr(sig, 'symbol_or_slug', '?')}"
                        )
                    setup = setup_from_spot_quote(
                        venue="okx_us",
                        symbol=sym,
                        last=Decimal(quote.last),
                        equity=equity_usd,
                        risk=self.risk,
                        catalysts=catalysts,
                        confidence=0.52,
                        batch_id=batch_id,
                        created_at=now,
                    )
                    if setup is not None:
                        setups.append(setup)
                except Exception as exc:  # noqa: BLE001 — isolate feed failures
                    errors.append(f"okx_us:{sym}: {exc}")
                    logger.debug("trade helper crypto quote failed: %s", exc)

            for sym in ETF_WATCH:
                try:
                    quote = await self.feeds.get_quote(sym)
                    if quote is None or quote.last is None:
                        continue
                    setup = setup_from_spot_quote(
                        venue="public",
                        symbol=sym,
                        last=Decimal(quote.last),
                        equity=equity_usd,
                        risk=self.risk,
                        catalysts=[f"yahoo:{sym}", "live_feed"],
                        confidence=0.5,
                        batch_id=batch_id,
                        created_at=now,
                    )
                    if setup is not None:
                        setups.append(setup)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"public:{sym}: {exc}")
                    logger.debug("trade helper etf quote failed: %s", exc)
        elif not feeds_on:
            errors.append("LIVE_FEEDS_ENABLED=false; spot/ETF setups skipped")

        # Prefer highest confidence; cap list length for API/dashboard.
        setups.sort(key=lambda s: s.confidence, reverse=True)
        setups = setups[:15]

        self.last_batch_id = batch_id
        self.last_setups = setups
        self.last_errors = errors
        self._last_refresh_monotonic = time.monotonic()
        return list(setups)
