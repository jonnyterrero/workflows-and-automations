"""Research signal bridge unit tests."""

from __future__ import annotations

from decimal import Decimal

from trading_core.models import ExecutionMode, OrderSide, Venue

from trading_worker.bridges.intelligence_agent import IntelligenceAgentBridge
from trading_worker.bridges.pilot_engine import PilotEngineBridge


def test_intelligence_bridge_maps_buy_signal() -> None:
    bridge = IntelligenceAgentBridge(mode=ExecutionMode.PAPER, venue=Venue.PAPER)
    intents = bridge.to_order_intents(
        {
            "symbol": "BTC-USDT",
            "direction": "buy",
            "score": 55,
            "confidence": 0.8,
            "reasoning": "momentum + news",
            "price": "95000",
        },
        equity_usd=Decimal(1000),
    )
    assert len(intents) == 1
    assert intents[0].side == OrderSide.BUY
    assert intents[0].expected_edge_pct >= Decimal(10)
    assert intents[0].metadata["source"] == "trading-intelligence-agent"


def test_intelligence_bridge_filters_low_confidence() -> None:
    bridge = IntelligenceAgentBridge(min_confidence=0.5)
    intents = bridge.to_order_intents(
        {"symbol": "AAPL", "direction": "buy", "score": 40, "confidence": 0.2, "price": "190"}
    )
    assert intents == []


def test_intelligence_bridge_envelope() -> None:
    bridge = IntelligenceAgentBridge()
    intents = bridge.to_order_intents(
        {
            "signals": [
                {
                    "symbol": "ETH-USDT",
                    "direction": "bullish",
                    "score": 30,
                    "confidence": 0.7,
                    "price": "3500",
                }
            ]
        }
    )
    assert len(intents) == 1


def test_pilot_bridge_requires_approval_by_default() -> None:
    bridge = PilotEngineBridge(mode=ExecutionMode.PAPER)
    intents = bridge.to_order_intents(
        {
            "status": "proposed",
            "orders": [
                {"symbol": "MSFT", "side": "buy", "quantity": "1", "limit_price": "400"}
            ],
        }
    )
    assert intents == []


def test_pilot_bridge_shadow_converts_approved_batch() -> None:
    bridge = PilotEngineBridge(mode=ExecutionMode.PAPER, venue=Venue.PUBLIC)
    intents = bridge.to_shadow_intents(
        {
            "status": "approved",
            "orders": [
                {
                    "symbol": "MSFT",
                    "side": "buy",
                    "weight_delta": "0.02",
                    "limit_price": "400",
                    "rationale": "13F increase",
                }
            ],
        },
        equity_usd=Decimal(1000),
    )
    assert len(intents) == 1
    assert intents[0].side == OrderSide.BUY
    assert intents[0].metadata["source"] == "pilot-engine"


def test_pilot_bridge_skips_protected_sells() -> None:
    bridge = PilotEngineBridge(mode=ExecutionMode.PAPER)
    intents = bridge.to_shadow_intents(
        [
            {
                "symbol": "AAPL",
                "side": "sell",
                "quantity": "1",
                "limit_price": "190",
            }
        ]
    )
    assert intents == []
