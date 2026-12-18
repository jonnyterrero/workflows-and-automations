"""AgentStateLoader: null limits never unlimited, defaults, staleness."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import yaml

from trading_core.agent_state import (
    SAFE_POLICY_DEFAULTS,
    AgentStateLoader,
)


def _write_bundle(
    root: Path,
    *,
    watchlist: dict | None = None,
    holdings: dict | None = None,
    policy: dict | None = None,
) -> None:
    (root / "trading").mkdir(parents=True, exist_ok=True)
    (root / "investment-portfolio").mkdir(parents=True, exist_ok=True)
    if watchlist is not None:
        (root / "trading" / "watchlist.yaml").write_text(
            yaml.safe_dump(watchlist), encoding="utf-8"
        )
    if holdings is not None:
        (root / "investment-portfolio" / "holdings.yaml").write_text(
            yaml.safe_dump(holdings), encoding="utf-8"
        )
    if policy is not None:
        (root / "investment-portfolio" / "policy.yaml").write_text(
            yaml.safe_dump(policy), encoding="utf-8"
        )


def test_defaults_when_not_mounted() -> None:
    snap = AgentStateLoader(root=None, repo=None).load()
    symbols = {w.symbol for w in snap.watchlist}
    assert {"VOO", "VXUS", "QQQM", "SMH", "NLR", "GLD", "IBIT", "SGOV"} <= symbols
    assert {"BTC-USD", "ETH-USD", "SOL-USD"} <= symbols
    assert snap.loaded_from == "defaults"
    assert snap.policy.max_crypto_pct == SAFE_POLICY_DEFAULTS["max_crypto_pct"]
    assert snap.policy.max_crypto_combined_pct == SAFE_POLICY_DEFAULTS[
        "max_crypto_combined_pct"
    ]
    assert snap.policy.source_had_null_limits is True
    assert any("null" in w.lower() or "default" in w.lower() for w in snap.warnings)


def test_empty_templates_null_limits_never_unlimited(tmp_path: Path) -> None:
    _write_bundle(
        tmp_path,
        watchlist={
            "equities": [{"symbol": "VOO", "role": "core"}],
            "crypto": [{"symbol": "BTC-USD", "role": "satellite"}],
        },
        holdings={"as_of": None, "source": None, "positions": [], "cash": []},
        policy={
            "limits": {
                "max_single_position_pct": None,
                "max_sector_pct": None,
                "max_crypto_pct": None,
                "max_illiquid_pct": None,
                "min_cash_pct": None,
            },
            "risk": {
                "max_drawdown_tolerance_pct": None,
                "liquidity_floor_usd": None,
            },
        },
    )
    snap = AgentStateLoader(root=tmp_path).load()
    assert snap.loaded_from.startswith("dir:")
    # null → safe defaults, never None / unlimited
    assert snap.policy.max_crypto_pct == SAFE_POLICY_DEFAULTS["max_crypto_pct"]
    assert snap.policy.max_single_position_pct == SAFE_POLICY_DEFAULTS[
        "max_single_position_pct"
    ]
    assert snap.policy.max_crypto_combined_pct > 0
    assert snap.policy.source_had_null_limits is True
    assert "max_crypto_pct" in snap.policy.unset_keys
    assert snap.stale is True
    assert any("as_of_missing" in w for w in snap.warnings)
    assert any("holdings_empty" in w for w in snap.warnings)


def test_populated_yaml_and_fresh_as_of(tmp_path: Path) -> None:
    as_of = datetime.now(UTC) - timedelta(hours=2)
    _write_bundle(
        tmp_path,
        watchlist={
            "equities": [
                {"symbol": "VOO", "role": "core"},
                {"symbol": "IBIT", "role": "satellite"},
            ],
            "crypto": [{"symbol": "ETH-USD", "role": "satellite"}],
        },
        holdings={
            "as_of": as_of.isoformat(),
            "source": "test",
            "positions": [
                {
                    "symbol": "VOO",
                    "quantity": 10,
                    "mark_price": 500,
                    "account": "public-taxable",
                }
            ],
            "cash": [{"account": "public-taxable", "amount": 250, "currency": "USD"}],
        },
        policy={
            "limits": {
                "max_single_position_pct": 12,
                "max_sector_pct": 35,
                "max_crypto_pct": 8,
                "max_illiquid_pct": 10,
                "min_cash_pct": 5,
            },
            "risk": {"max_drawdown_tolerance_pct": 20, "liquidity_floor_usd": 1000},
        },
    )
    snap = AgentStateLoader(root=tmp_path, stale_after_days=7).load()
    assert snap.stale is False
    assert snap.staleness_days == 0
    assert snap.policy.max_crypto_pct == Decimal("8")
    assert snap.policy.max_crypto_combined_pct == Decimal("8")
    assert "max_crypto_pct" not in snap.policy.unset_keys
    assert len(snap.positions) == 1
    assert snap.positions[0].market_value == Decimal("5000")
    assert snap.total_marked_equity() == Decimal("5250")
    assert {w.symbol for w in snap.watchlist} == {"VOO", "IBIT", "ETH-USD"}


def test_staleness_detection_old_as_of(tmp_path: Path) -> None:
    old = datetime.now(UTC) - timedelta(days=40)
    _write_bundle(
        tmp_path,
        watchlist={"equities": [{"symbol": "VOO", "role": "core"}], "crypto": []},
        holdings={
            "as_of": old.isoformat(),
            "source": "stale-fixture",
            "positions": [{"symbol": "VOO", "quantity": 1, "mark_price": 100}],
            "cash": [],
        },
        policy={"limits": {"max_crypto_pct": 10}},
    )
    snap = AgentStateLoader(root=tmp_path, stale_after_days=7).load()
    assert snap.stale is True
    assert snap.staleness_days is not None and snap.staleness_days >= 39
    assert any("holdings_stale" in w for w in snap.warnings)
