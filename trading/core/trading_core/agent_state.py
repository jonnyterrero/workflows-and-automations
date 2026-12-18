"""Loader for jonnyterrero/agent-state watchlist / holdings / policy conventions.

Semantics (strict):
- A ``null`` policy limit means *untested / unset*, never unlimited.
- Empty or missing ``as_of`` on holdings is treated as stale and reported.
- Default watchlist seeds Jonny's 8 ETFs + 3 crypto pairs when no files mount.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger("trading_core.agent_state")

# Jonny's real universe from agent-state trading/watchlist.yaml
DEFAULT_EQUITY_WATCHLIST: tuple[dict[str, str], ...] = (
    {"symbol": "VOO", "role": "core", "note": "S&P 500 core"},
    {"symbol": "VXUS", "role": "core", "note": "ex-US developed + EM"},
    {
        "symbol": "QQQM",
        "role": "core",
        "note": "Nasdaq 100, overlaps VOO — watch concentration",
    },
    {"symbol": "SMH", "role": "satellite", "note": "semis, high beta"},
    {"symbol": "NLR", "role": "satellite", "note": "nuclear/uranium thematic"},
    {"symbol": "GLD", "role": "diversifier", "note": ""},
    {
        "symbol": "IBIT",
        "role": "satellite",
        "note": "spot BTC ETF — counts toward crypto exposure cap",
    },
    {"symbol": "SGOV", "role": "cash_proxy", "note": "short T-bills; liquidity sleeve"},
)

DEFAULT_CRYPTO_WATCHLIST: tuple[dict[str, str], ...] = (
    {"symbol": "BTC-USD", "role": "satellite", "note": ""},
    {"symbol": "ETH-USD", "role": "satellite", "note": ""},
    {"symbol": "SOL-USD", "role": "speculative", "note": ""},
)

# Safe Stage 0 defaults when agent-state policy limits are null / unset.
# Never treat null as unlimited.
SAFE_POLICY_DEFAULTS: dict[str, Decimal] = {
    "max_single_position_pct": Decimal("10"),
    "max_sector_pct": Decimal("40"),
    "max_crypto_pct": Decimal("10"),
    "max_illiquid_pct": Decimal("15"),
    "min_cash_pct": Decimal("5"),
    "max_drawdown_tolerance_pct": Decimal("15"),
    "liquidity_floor_usd": Decimal("0"),
    # Overlap concentration warning thresholds (soft unless breach hard caps)
    "max_tech_semi_overlap_pct": Decimal("50"),
    "max_crypto_combined_pct": Decimal("10"),
}

# Overlap groups from watchlist comments
CRYPTO_OVERLAP_SYMBOLS: frozenset[str] = frozenset(
    {
        "IBIT",
        "BTC",
        "BTC-USD",
        "BTC-USDT",
        "ETH",
        "ETH-USD",
        "ETH-USDT",
        "SOL",
        "SOL-USD",
        "SOL-USDT",
        "UNI",
        "UNI-USD",
        "UNI-USDT",
        "ADA",
        "ADA-USD",
        "ADA-USDT",
    }
)

TECH_SEMI_OVERLAP_SYMBOLS: frozenset[str] = frozenset({"VOO", "QQQM", "SMH"})

# Holdings older than this many days without refresh are flagged stale.
DEFAULT_STALE_AFTER_DAYS = 7


class WatchlistItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str
    role: str = "satellite"
    note: str = ""
    asset_class: str = "equity"  # equity | crypto

    @property
    def normalized_symbol(self) -> str:
        return self.symbol.upper().strip()


class HoldingPosition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str
    quantity: Decimal = Decimal("0")
    account: str | None = None
    cost_basis_total: Decimal | None = None
    basis_method: str | None = None
    mark_price: Decimal | None = None
    mark_ts: str | None = None
    thesis: str | None = None
    opened: str | None = None
    venue: str | None = None

    @property
    def market_value(self) -> Decimal | None:
        if self.mark_price is None:
            return None
        return self.quantity * self.mark_price


class CashBalance(BaseModel):
    model_config = ConfigDict(extra="ignore")

    account: str | None = None
    amount: Decimal = Decimal("0")
    currency: str = "USD"


class ResolvedPolicyLimits(BaseModel):
    """Policy limits after null → safe-default resolution."""

    model_config = ConfigDict(extra="ignore")

    max_single_position_pct: Decimal
    max_sector_pct: Decimal
    max_crypto_pct: Decimal
    max_illiquid_pct: Decimal
    min_cash_pct: Decimal
    max_drawdown_tolerance_pct: Decimal
    liquidity_floor_usd: Decimal
    max_tech_semi_overlap_pct: Decimal
    max_crypto_combined_pct: Decimal
    # Which keys were null in source and fell back to safe defaults
    unset_keys: list[str] = Field(default_factory=list)
    source_had_null_limits: bool = False


class AgentStateSnapshot(BaseModel):
    """Normalized view of agent-state files for the worker / risk engine."""

    model_config = ConfigDict(extra="ignore")

    watchlist: list[WatchlistItem] = Field(default_factory=list)
    positions: list[HoldingPosition] = Field(default_factory=list)
    cash: list[CashBalance] = Field(default_factory=list)
    policy: ResolvedPolicyLimits
    as_of: datetime | None = None
    as_of_raw: str | None = None
    holdings_source: str | None = None
    loaded_from: str = "defaults"
    stale: bool = False
    staleness_days: int | None = None
    warnings: list[str] = Field(default_factory=list)
    loaded_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def equity_symbols(self) -> list[str]:
        return [w.normalized_symbol for w in self.watchlist if w.asset_class == "equity"]

    def crypto_symbols(self) -> list[str]:
        return [w.normalized_symbol for w in self.watchlist if w.asset_class == "crypto"]

    def total_marked_equity(self) -> Decimal:
        total = Decimal("0")
        for pos in self.positions:
            mv = pos.market_value
            if mv is not None:
                total += mv
        for c in self.cash:
            total += c.amount
        return total


@dataclass
class AgentStateLoader:
    """Load agent-state YAML from a local dir or optional read-only GitHub fetch."""

    root: Path | None = None
    repo: str | None = None  # e.g. "jonnyterrero/agent-state"
    github_token: str | None = None
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    _cache: AgentStateSnapshot | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> AgentStateLoader:
        root_raw = (os.getenv("AGENT_STATE_DIR") or "").strip()
        repo = (os.getenv("AGENT_STATE_REPO") or "").strip() or None
        token = (os.getenv("GITHUB_TOKEN") or "").strip() or None
        root = Path(root_raw) if root_raw else None
        return cls(root=root, repo=repo, github_token=token)

    def load(self, *, force: bool = False) -> AgentStateSnapshot:
        if self._cache is not None and not force:
            return self._cache

        warnings: list[str] = []
        data = self._load_yaml_bundle(warnings)
        snapshot = self._build_snapshot(data, warnings)
        self._cache = snapshot
        return snapshot

    def _load_yaml_bundle(self, warnings: list[str]) -> dict[str, Any]:
        if self.root is not None and self.root.is_dir():
            return {
                "watchlist": self._read_local_yaml(self.root / "trading" / "watchlist.yaml"),
                "holdings": self._read_local_yaml(
                    self.root / "investment-portfolio" / "holdings.yaml"
                ),
                "policy": self._read_local_yaml(
                    self.root / "investment-portfolio" / "policy.yaml"
                ),
                "loaded_from": f"dir:{self.root}",
            }

        if self.repo:
            try:
                return {
                    "watchlist": self._fetch_github_yaml("trading/watchlist.yaml"),
                    "holdings": self._fetch_github_yaml(
                        "investment-portfolio/holdings.yaml"
                    ),
                    "policy": self._fetch_github_yaml(
                        "investment-portfolio/policy.yaml"
                    ),
                    "loaded_from": f"github:{self.repo}",
                }
            except Exception as exc:
                warnings.append(f"github_fetch_failed: {exc}; using defaults")
                logger.warning("agent-state GitHub fetch failed: %s", exc)

        warnings.append("agent_state_not_mounted: seeding default watchlist")
        return {
            "watchlist": None,
            "holdings": None,
            "policy": None,
            "loaded_from": "defaults",
        }

    @staticmethod
    def _read_local_yaml(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        return data if isinstance(data, dict) else None

    def _fetch_github_yaml(self, path: str) -> dict[str, Any] | None:
        """Read-only contents API fetch; never writes back to agent-state."""
        if not self.repo:
            return None
        url = f"https://api.github.com/repos/{self.repo}/contents/{path}"
        headers = {
            "Accept": "application/vnd.github.raw+json",
            "User-Agent": "trading-core-agent-state-loader",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} for {path}") from exc
        data = yaml.safe_load(raw)
        return data if isinstance(data, dict) else None

    def _build_snapshot(
        self,
        bundle: dict[str, Any],
        warnings: list[str],
    ) -> AgentStateSnapshot:
        watchlist = self._parse_watchlist(bundle.get("watchlist"), warnings)
        holdings_raw = bundle.get("holdings") or {}
        positions, cash = self._parse_holdings(holdings_raw)
        as_of, as_of_raw = self._parse_as_of(holdings_raw.get("as_of"))
        holdings_source = holdings_raw.get("source")
        if holdings_source is not None:
            holdings_source = str(holdings_source)

        stale, staleness_days, stale_msgs = self._staleness(
            as_of,
            positions_empty=len(positions) == 0,
        )
        warnings.extend(stale_msgs)

        policy = self._resolve_policy(bundle.get("policy") or {}, warnings)

        return AgentStateSnapshot(
            watchlist=watchlist,
            positions=positions,
            cash=cash,
            policy=policy,
            as_of=as_of,
            as_of_raw=as_of_raw,
            holdings_source=holdings_source,
            loaded_from=str(bundle.get("loaded_from") or "defaults"),
            stale=stale,
            staleness_days=staleness_days,
            warnings=warnings,
        )

    def _parse_watchlist(
        self,
        raw: dict[str, Any] | None,
        warnings: list[str],
    ) -> list[WatchlistItem]:
        if not raw:
            return self._default_watchlist()

        items: list[WatchlistItem] = []
        for row in raw.get("equities") or []:
            if not isinstance(row, dict) or not row.get("symbol"):
                continue
            items.append(
                WatchlistItem(
                    symbol=str(row["symbol"]).upper(),
                    role=str(row.get("role") or "satellite"),
                    note=str(row.get("note") or ""),
                    asset_class="equity",
                )
            )
        for row in raw.get("crypto") or []:
            if not isinstance(row, dict) or not row.get("symbol"):
                continue
            items.append(
                WatchlistItem(
                    symbol=str(row["symbol"]).upper(),
                    role=str(row.get("role") or "satellite"),
                    note=str(row.get("note") or ""),
                    asset_class="crypto",
                )
            )
        if not items:
            warnings.append("watchlist_empty: seeding defaults")
            return self._default_watchlist()
        return items

    @staticmethod
    def _default_watchlist() -> list[WatchlistItem]:
        items = [
            WatchlistItem(asset_class="equity", **row)  # type: ignore[arg-type]
            for row in DEFAULT_EQUITY_WATCHLIST
        ]
        items.extend(
            WatchlistItem(asset_class="crypto", **row)  # type: ignore[arg-type]
            for row in DEFAULT_CRYPTO_WATCHLIST
        )
        return items

    @staticmethod
    def _parse_holdings(
        raw: dict[str, Any],
    ) -> tuple[list[HoldingPosition], list[CashBalance]]:
        positions: list[HoldingPosition] = []
        for row in raw.get("positions") or []:
            if not isinstance(row, dict) or not row.get("symbol"):
                continue
            positions.append(HoldingPosition.model_validate(row))
        cash: list[CashBalance] = []
        for row in raw.get("cash") or []:
            if not isinstance(row, dict):
                continue
            cash.append(CashBalance.model_validate(row))
        return positions, cash

    @staticmethod
    def _parse_as_of(value: Any) -> tuple[datetime | None, str | None]:
        if value is None or value == "":
            return None, None
        raw = str(value)
        try:
            # Support Z and offset forms
            normalized = raw.replace("Z", "+00:00")
            dt = datetime.fromisoformat(normalized)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt, raw
        except ValueError:
            return None, raw

    def _staleness(
        self,
        as_of: datetime | None,
        *,
        positions_empty: bool,
    ) -> tuple[bool, int | None, list[str]]:
        msgs: list[str] = []
        if positions_empty:
            msgs.append(
                "holdings_empty: positions=[] — treat marks as unavailable; "
                "do not present as live prices"
            )
        if as_of is None:
            msgs.append(
                "as_of_missing: holdings as_of is null/unset — data is untested/stale"
            )
            return True, None, msgs

        now = datetime.now(UTC)
        age = now - as_of.astimezone(UTC)
        days = max(0, int(age.total_seconds() // 86400))
        if days >= self.stale_after_days:
            msgs.append(
                f"holdings_stale: as_of={as_of.isoformat()}, {days} days stale "
                f"(threshold={self.stale_after_days})"
            )
            return True, days, msgs
        return False, days, msgs

    def _resolve_policy(
        self,
        raw: dict[str, Any],
        warnings: list[str],
    ) -> ResolvedPolicyLimits:
        limits_raw = raw.get("limits") or {}
        risk_raw = raw.get("risk") or {}
        unset: list[str] = []

        def _pick(key: str, *sources: dict[str, Any]) -> Decimal:
            for src in sources:
                if key in src and src[key] is not None:
                    return Decimal(str(src[key]))
            unset.append(key)
            return SAFE_POLICY_DEFAULTS[key]

        max_crypto = _pick("max_crypto_pct", limits_raw)
        # Combined crypto (IBIT + spot) uses explicit override or mirrors max_crypto_pct.
        if (
            limits_raw.get("max_crypto_combined_pct") is not None
            or risk_raw.get("max_crypto_combined_pct") is not None
        ):
            max_crypto_combined = _pick(
                "max_crypto_combined_pct", limits_raw, risk_raw
            )
        elif "max_crypto_pct" not in unset:
            max_crypto_combined = max_crypto
        else:
            unset.append("max_crypto_combined_pct")
            max_crypto_combined = SAFE_POLICY_DEFAULTS["max_crypto_combined_pct"]

        resolved = ResolvedPolicyLimits(
            max_single_position_pct=_pick("max_single_position_pct", limits_raw),
            max_sector_pct=_pick("max_sector_pct", limits_raw),
            max_crypto_pct=max_crypto,
            max_illiquid_pct=_pick("max_illiquid_pct", limits_raw),
            min_cash_pct=_pick("min_cash_pct", limits_raw),
            max_drawdown_tolerance_pct=_pick(
                "max_drawdown_tolerance_pct", risk_raw, limits_raw
            ),
            liquidity_floor_usd=_pick("liquidity_floor_usd", risk_raw, limits_raw),
            max_tech_semi_overlap_pct=_pick(
                "max_tech_semi_overlap_pct", limits_raw, risk_raw
            ),
            max_crypto_combined_pct=max_crypto_combined,
            unset_keys=list(dict.fromkeys(unset)),
            source_had_null_limits=bool(unset),
        )

        if resolved.source_had_null_limits:
            warnings.append(
                "policy_null_limits: null means untested — applied safe defaults for: "
                + ", ".join(resolved.unset_keys)
            )
        return resolved


def normalize_crypto_symbol(symbol: str) -> str:
    """Map venue symbols onto the crypto overlap set (BTC-USDT → BTC, etc.)."""
    s = symbol.upper().strip()
    for suffix in ("-USD", "-USDT", "-USDC", "/USD", "/USDT"):
        if s.endswith(suffix):
            return s[: -len(suffix)]
    return s


def is_crypto_overlap_symbol(symbol: str) -> bool:
    s = symbol.upper().strip()
    if s in CRYPTO_OVERLAP_SYMBOLS:
        return True
    return normalize_crypto_symbol(s) in {
        "BTC",
        "ETH",
        "SOL",
        "UNI",
        "ADA",
        "IBIT",
    }


def is_tech_semi_overlap_symbol(symbol: str) -> bool:
    return symbol.upper().strip() in TECH_SEMI_OVERLAP_SYMBOLS


def exposure_pct(notional: Decimal, equity: Decimal) -> Decimal:
    if equity <= 0:
        return Decimal("0")
    return (notional / equity) * Decimal("100")


def snapshot_to_dict(snapshot: AgentStateSnapshot) -> dict[str, Any]:
    """JSON-friendly portfolio payload for /portfolio."""
    return json.loads(snapshot.model_dump_json())
