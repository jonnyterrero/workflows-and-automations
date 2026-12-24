"""Attribute ledger/API rows to Kalshi / Polymarket US / OKX US / Public.com.

Paper execution stores venue=paper on positions and fills. Platform origin is
inferred from strategy_id, then symbol heuristics, then a non-paper venue.
Ambiguous rows stay Unattributed rather than guessed.
"""

from __future__ import annotations

from typing import Any

# Dashboard platform tabs (excluding All).
PLATFORM_IDS: tuple[str, ...] = (
    "kalshi",
    "polymarket_us",
    "okx_us",
    "public",
)

PLATFORM_LABELS: dict[str, str] = {
    "all": "All",
    "kalshi": "Kalshi",
    "polymarket_us": "Polymarket US",
    "okx_us": "OKX US",
    "public": "Public.com",
    "demo": "Demo",
    "unattributed": "Unattributed",
}

STRATEGY_TO_PLATFORM: dict[str, str] = {
    "stage0_kalshi": "kalshi",
    "stage0_polymarket_us": "polymarket_us",
    "stage0_okx_crypto": "okx_us",
    "stage0_public_rebalance": "public",
    # stage0_demo: fall through to symbol (KXETHD-DEMO / PMUS-DEMO).
    "bridge_pilot_engine": "public",
    "bridge_intelligence_agent": "public",
}

# Liquid equity sleeve used by Stage 0 Public rebalance / trade helper.
_PUBLIC_ETFS: frozenset[str] = frozenset(
    {
        "SPY",
        "VOO",
        "QQQ",
        "QQQM",
        "IWM",
        "BND",
        "AGG",
        "TLT",
        "GLD",
        "SLV",
        "IBIT",
        "FBTC",
        "SMH",
        "SOXX",
        "XLE",
        "XLF",
        "ARKK",
    }
)

_CRYPTO_BASES: frozenset[str] = frozenset(
    {"BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "AVAX", "LINK", "MATIC", "DOT"}
)

# Feed health keys relevant to each platform view.
FEEDS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    "kalshi": ("kalshi",),
    "polymarket_us": ("polymarket",),
    "okx_us": ("okx", "coinbase"),
    "public": ("equity", "polygon"),
}


def normalize_intel_venue(venue: str | None) -> str | None:
    """Map intel snapshot venue strings onto dashboard platform ids."""
    v = (venue or "").strip().lower()
    if not v:
        return None
    if v in ("polymarket", "polymarket_us"):
        return "polymarket_us"
    if v == "kalshi":
        return "kalshi"
    if v in ("okx", "okx_us"):
        return "okx_us"
    if v in ("public", "public_com"):
        return "public"
    return None


def attribute_platform(
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    venue: str | None = None,
    intel_venue: str | None = None,
) -> dict[str, str]:
    """Return ``{platform, attribution}`` for a row.

    ``attribution`` is a short reason code for debugging (strategy_id, symbol_demo,
    venue, symbol_heuristic, intel_venue, unattributed).
    """
    sid = (strategy_id or "").strip()
    if sid and sid in STRATEGY_TO_PLATFORM:
        return {
            "platform": STRATEGY_TO_PLATFORM[sid],
            "attribution": f"strategy_id:{sid}",
        }

    intel = normalize_intel_venue(intel_venue)
    if intel:
        return {"platform": intel, "attribution": f"intel_venue:{intel_venue}"}

    sym = (symbol or "").strip()
    sym_u = sym.upper()
    if sym_u:
        # Demo paper binaries → sensible home venue.
        if sym_u == "KXETHD-DEMO" or (sym_u.startswith("KX") and sym_u.endswith("-DEMO")):
            return {"platform": "kalshi", "attribution": "demo_symbol:kalshi"}
        if sym_u == "PMUS-DEMO" or (sym_u.startswith("PMUS") and sym_u.endswith("-DEMO")):
            return {"platform": "polymarket_us", "attribution": "demo_symbol:polymarket_us"}
        if sym_u.endswith("-DEMO"):
            return {"platform": "demo", "attribution": "demo_symbol"}

        if sym_u.startswith("KX") or sym_u.startswith("KALSHI"):
            return {"platform": "kalshi", "attribution": "symbol:kalshi"}

        if sym_u.startswith("PMUS") or (
            "-" in sym and len(sym) > 24 and not _looks_like_crypto_pair(sym_u)
        ):
            # Long hyphenated Polymarket slugs (not BTC-USD).
            if not _looks_like_crypto_pair(sym_u) and not sym_u in _PUBLIC_ETFS:
                return {"platform": "polymarket_us", "attribution": "symbol:polymarket_slug"}

        if _looks_like_crypto_pair(sym_u):
            return {"platform": "okx_us", "attribution": "symbol:crypto"}

        base = sym_u.split("-")[0].split("/")[0]
        if base in _PUBLIC_ETFS or sym_u in _PUBLIC_ETFS:
            return {"platform": "public", "attribution": "symbol:etf"}

    venue_n = (venue or "").strip().lower()
    if venue_n and venue_n not in ("paper", "unknown", ""):
        mapped = normalize_intel_venue(venue_n) or (
            venue_n if venue_n in PLATFORM_IDS else None
        )
        if mapped:
            return {"platform": mapped, "attribution": f"venue:{venue_n}"}
        if venue_n == "demo":
            return {"platform": "demo", "attribution": "venue:demo"}

    if sid == "stage0_demo":
        return {"platform": "demo", "attribution": "strategy_id:stage0_demo"}

    return {"platform": "unattributed", "attribution": "unattributed"}


def _looks_like_crypto_pair(sym_u: str) -> bool:
    if "-" not in sym_u and "/" not in sym_u:
        return False
    parts = sym_u.replace("/", "-").split("-")
    if len(parts) < 2:
        return False
    base, quote = parts[0], parts[1]
    if base in _CRYPTO_BASES and quote in ("USD", "USDT", "USDC", "EUR"):
        return True
    return False


def enrich_row(
    row: dict[str, Any],
    *,
    strategy_id: str | None = None,
    symbol: str | None = None,
    venue: str | None = None,
    kind: str = "default",
) -> dict[str, Any]:
    """Copy row and attach platform + attribution fields.

    ``kind``: ``intel`` uses snapshot venue mapping; ``helper`` uses setup venue;
    ``default`` uses strategy_id then symbol then venue.
    """
    out = dict(row)
    sid = strategy_id if strategy_id is not None else row.get("strategy_id")
    sym = symbol if symbol is not None else (
        row.get("symbol") or row.get("symbol_or_slug") or row.get("slug") or row.get("ticker")
    )
    ven = venue if venue is not None else row.get("venue")
    if kind == "intel":
        meta = attribute_platform(intel_venue=str(ven) if ven else None, symbol=str(sym) if sym else None)
    elif kind == "helper":
        # Trade helper venues are already target platforms (kalshi, polymarket_us, …).
        meta = attribute_platform(venue=str(ven) if ven else None, symbol=str(sym) if sym else None)
    else:
        meta = attribute_platform(
            strategy_id=str(sid) if sid else None,
            symbol=str(sym) if sym else None,
            venue=str(ven) if ven else None,
        )
    out["platform"] = meta["platform"]
    out["attribution"] = meta["attribution"]
    return out


def filter_feeds_for_platform(
    feed_health: dict[str, Any] | None,
    platform: str,
) -> dict[str, Any]:
    """Subset feed_health.feeds for a platform view."""
    if not feed_health or platform == "all":
        return dict(feed_health or {})
    keys = FEEDS_BY_PLATFORM.get(platform, ())
    feeds = (feed_health.get("feeds") or {}) if isinstance(feed_health, dict) else {}
    return {
        **{k: v for k, v in feed_health.items() if k != "feeds"},
        "feeds": {k: feeds[k] for k in keys if k in feeds},
    }


def platform_live_flag(venue_live_flags: dict[str, Any] | None, platform: str) -> bool:
    """Live must stay false in paper; still report the configured flag for visibility."""
    flags = venue_live_flags or {}
    if platform == "all":
        return any(bool(v) for v in flags.values())
    return bool(flags.get(platform, False))


# Platforms that have prediction-market intel snapshots.
INTEL_PLATFORMS: frozenset[str] = frozenset({"kalshi", "polymarket_us"})


def aggregate_realized_by_platform(
    by_strategy: dict[str, Any],
) -> dict[str, Any]:
    """Map strategy_id → Decimal realized into platform buckets (+ unattributed)."""
    from decimal import Decimal

    out: dict[str, Decimal] = {pid: Decimal("0") for pid in PLATFORM_IDS}
    out["unattributed"] = Decimal("0")
    out["demo"] = Decimal("0")
    for sid, raw in by_strategy.items():
        amount = Decimal(str(raw))
        meta = attribute_platform(strategy_id=str(sid) if sid else None)
        plat = meta["platform"]
        if plat not in out:
            out[plat] = Decimal("0")
        out[plat] += amount
    return out
