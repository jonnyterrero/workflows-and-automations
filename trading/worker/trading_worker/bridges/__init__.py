"""Research signal bridges — translate standalone package outputs into OrderIntents."""

from trading_worker.bridges.intelligence_agent import IntelligenceAgentBridge
from trading_worker.bridges.pilot_engine import PilotEngineBridge

__all__ = ["IntelligenceAgentBridge", "PilotEngineBridge"]
