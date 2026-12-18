"""Policy YAML integration for protected symbols and crypto edge floor."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from trading_core.config import (
    DEFAULT_CRYPTO_MIN_EDGE_PCT,
    load_crypto_min_edge_from_policy,
    load_protected_symbols_from_policy,
)


def test_loads_protected_symbols_from_sleeve_policy() -> None:
    repo = Path(__file__).resolve().parents[3]
    policy = repo / "config" / "public-sleeve-policy.yaml"
    assert policy.is_file()
    symbols = load_protected_symbols_from_policy(policy)
    assert "NVDA" in symbols
    assert "KO" in symbols
    assert "MSFT" in symbols


def test_loads_crypto_min_edge_ten_percent() -> None:
    repo = Path(__file__).resolve().parents[3]
    policy = repo / "config" / "public-sleeve-policy.yaml"
    edge = load_crypto_min_edge_from_policy(policy)
    assert edge == Decimal("10.0")
    assert edge == DEFAULT_CRYPTO_MIN_EDGE_PCT
