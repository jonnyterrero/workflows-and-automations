"""Platform and risk configuration loaded from env / YAML policy."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from trading_core.models import ExecutionMode, Venue

# Symbols belonging to Public.com automated plans — never sell autonomously.
# Sourced from config/public-sleeve-policy.yaml automated_plans.known.
DEFAULT_PROTECTED_SYMBOLS: frozenset[str] = frozenset(
    {
        # dividend / defensive basket
        "SO",
        "PFE",
        "KO",
        "XOM",
        "PM",
        "ABBV",
        "COP",
        "MCD",
        "HD",
        "PEP",
        "BX",
        "BMY",
        "ABT",
        "MO",
        "VZ",
        "PG",
        "CVX",
        "MDT",
        "AMGN",
        "MRK",
        # Pelosi / congress tracker
        "PANW",
        "AVGO",
        "GOOGL",
        "CRWD",
        "AMZN",
        "INTC",
        "VST",
        "TEM",
        "NVDA",
        "AAPL",
        "SCHO",
        "UBER",
        "MSFT",
    }
)

# public-sleeve-policy.yaml crypto_rules.min_expected_move_to_justify_trade_pct
DEFAULT_CRYPTO_MIN_EDGE_PCT = Decimal("10.0")

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_POLICY_PATH = REPO_ROOT / "config" / "public-sleeve-policy.yaml"


class RiskConfig(BaseSettings):
    """Hard programmatic guardrails for autonomous execution."""

    model_config = SettingsConfigDict(
        env_prefix="RISK_",
        env_file=".env",
        extra="ignore",
    )

    # Position sizing
    max_position_pct_equity: Decimal = Decimal("5.0")
    stage1_max_order_usd: Decimal = Decimal("50")
    stage0_allow_zero_equity: bool = True

    # Circuit breakers
    daily_loss_limit_usd: Decimal = Decimal("30")
    daily_loss_limit_pct: Decimal = Decimal("3.0")
    max_drawdown_pct: Decimal = Decimal("15.0")

    # Edge / fee floors (crypto inherits 10% from public-sleeve-policy)
    crypto_min_edge_pct: Decimal = DEFAULT_CRYPTO_MIN_EDGE_PCT
    equity_min_edge_pct: Decimal = Decimal("0.5")
    binary_min_edge_pct: Decimal = Decimal("2.0")
    venue_fee_thresholds_bps: dict[str, Decimal] = Field(
        default_factory=lambda: {
            Venue.KALSHI.value: Decimal("7"),
            Venue.OKX_US.value: Decimal("10"),
            Venue.POLYMARKET_US.value: Decimal("0"),
            Venue.PUBLIC.value: Decimal("0"),
            Venue.PAPER.value: Decimal("5"),
        }
    )

    # Protected positions
    protected_symbols: frozenset[str] = DEFAULT_PROTECTED_SYMBOLS

    # LIVE safety lock + Stage 0 → Stage 1 graduation
    live_enabled: bool = False
    graduation_min_trades: int = 20
    graduation_min_expectancy_usd: Decimal = Decimal("0")
    graduation_max_drawdown_pct: Decimal = Decimal("10.0")

    @field_validator("protected_symbols", mode="before")
    @classmethod
    def _parse_protected(cls, value: Any) -> frozenset[str]:
        if value is None:
            return DEFAULT_PROTECTED_SYMBOLS
        if isinstance(value, str):
            return frozenset(s.strip().upper() for s in value.split(",") if s.strip())
        if isinstance(value, (list, set, frozenset, tuple)):
            return frozenset(str(s).upper() for s in value)
        return DEFAULT_PROTECTED_SYMBOLS

    def min_edge_for_asset(self, asset_class: str) -> Decimal:
        mapping = {
            "crypto": self.crypto_min_edge_pct,
            "equity": self.equity_min_edge_pct,
            "binary_event": self.binary_min_edge_pct,
        }
        return mapping.get(asset_class, self.equity_min_edge_pct)

    def fee_threshold_bps(self, venue: Venue | str) -> Decimal:
        key = venue.value if isinstance(venue, Venue) else str(venue)
        return self.venue_fee_thresholds_bps.get(key, Decimal("0"))


class PlatformSettings(BaseSettings):
    """Top-level platform settings for worker + adapters."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
    )

    execution_mode: ExecutionMode = ExecutionMode.PAPER
    database_url: str = "sqlite+aiosqlite:///./data/trading_core.db"
    loop_interval_seconds: float = 30.0
    health_host: str = "0.0.0.0"
    health_port: int = 8080
    starting_paper_equity_usd: Decimal = Decimal("1000")
    # ENABLED_STRATEGIES preferred; STRATEGY_IDS kept for Phase 1 compat
    enabled_strategies: str = ""
    strategy_ids: str = "stage0_demo"
    live_enabled: bool = False  # LIVE_ENABLED / mirrors RISK_LIVE_ENABLED
    kalshi_allow_production: bool = False
    okx_allow_live: bool = False
    polymarket_us_allow_live: bool = False
    public_allow_live: bool = False
    policy_path: str = str(DEFAULT_POLICY_PATH)
    admin_api_token: str = ""
    alert_webhook_url: str = ""
    cloud_mode: bool = False  # CLOUD_MODE / RAILWAY_ENVIRONMENT present
    adapter_error_alert_threshold: int = 3
    # Optional bridge inputs for stage0_public_rebalance (JSON file paths)
    public_bridge_batch_path: str = ""
    public_intelligence_signals_path: str = ""

    # Phase 4 — agent-state + live public feeds
    live_feeds_enabled: bool = False  # LIVE_FEEDS_ENABLED
    agent_state_dir: str = ""  # AGENT_STATE_DIR
    agent_state_repo: str = ""  # AGENT_STATE_REPO e.g. jonnyterrero/agent-state
    github_token: str = ""  # GITHUB_TOKEN (read-only fetch)
    trading_journal_path: str = ""  # TRADING_JOURNAL_PATH
    polygon_api_key: str = ""  # POLYGON_API_KEY (optional equity quotes)

    def risk_config(self) -> RiskConfig:
        return RiskConfig(live_enabled=self.live_enabled or RiskConfig().live_enabled)

    def resolved_strategy_ids(self) -> list[str]:
        raw = self.enabled_strategies.strip() or self.strategy_ids.strip() or "stage0_demo"
        return [s.strip() for s in raw.split(",") if s.strip()]

    def is_cloud(self) -> bool:
        import os

        if self.cloud_mode:
            return True
        return bool(
            os.getenv("RAILWAY_ENVIRONMENT")
            or os.getenv("RAILWAY_SERVICE_NAME")
            or os.getenv("RENDER")
            or os.getenv("VERCEL")
            or os.getenv("CLOUD_MODE", "").lower() in ("1", "true", "yes")
        )


def load_protected_symbols_from_policy(path: Path | str | None = None) -> frozenset[str]:
    """Parse automated_plans.known[].positions from public-sleeve-policy.yaml."""
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    if not policy_path.is_file():
        return DEFAULT_PROTECTED_SYMBOLS
    with policy_path.open() as fh:
        data = yaml.safe_load(fh) or {}
    symbols: set[str] = set()
    plans = (data.get("automated_plans") or {}).get("known") or []
    for plan in plans:
        for sym in plan.get("positions") or []:
            symbols.add(str(sym).upper())
    crypto_min = (
        (data.get("crypto_rules") or {}).get("min_expected_move_to_justify_trade_pct")
    )
    _ = crypto_min  # consumed by RiskConfig default; available for callers
    return frozenset(symbols) if symbols else DEFAULT_PROTECTED_SYMBOLS


def load_crypto_min_edge_from_policy(path: Path | str | None = None) -> Decimal:
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    if not policy_path.is_file():
        return DEFAULT_CRYPTO_MIN_EDGE_PCT
    with policy_path.open() as fh:
        data = yaml.safe_load(fh) or {}
    value = (data.get("crypto_rules") or {}).get("min_expected_move_to_justify_trade_pct")
    if value is None:
        return DEFAULT_CRYPTO_MIN_EDGE_PCT
    return Decimal(str(value))


@lru_cache
def get_settings() -> PlatformSettings:
    return PlatformSettings()
