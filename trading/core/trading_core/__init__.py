"""Shared autonomous trading core: domain models, risk engine, and ledger."""

from trading_core.agent_state import (
    CRYPTO_OVERLAP_SYMBOLS,
    SAFE_POLICY_DEFAULTS,
    TECH_SEMI_OVERLAP_SYMBOLS,
    AgentStateLoader,
    AgentStateSnapshot,
    ResolvedPolicyLimits,
)
from trading_core.config import PlatformSettings, RiskConfig
from trading_core.journal import JournalRecord, TradingJournal
from trading_core.ledger import Ledger
from trading_core.models import (
    AssetClass,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    OrderState,
    Position,
    RiskVerdict,
    Venue,
    VenueQuote,
)
from trading_core.risk import RiskEngine, SimplePortfolio, StrategyStats, SymbolExposure

__all__ = [
    "CRYPTO_OVERLAP_SYMBOLS",
    "SAFE_POLICY_DEFAULTS",
    "TECH_SEMI_OVERLAP_SYMBOLS",
    "AgentStateLoader",
    "AgentStateSnapshot",
    "AssetClass",
    "ExecutionMode",
    "Fill",
    "JournalRecord",
    "Ledger",
    "OrderIntent",
    "OrderSide",
    "OrderState",
    "PlatformSettings",
    "Position",
    "ResolvedPolicyLimits",
    "RiskConfig",
    "RiskEngine",
    "RiskVerdict",
    "SimplePortfolio",
    "StrategyStats",
    "SymbolExposure",
    "TradingJournal",
    "Venue",
    "VenueQuote",
]

__version__ = "0.4.0"
