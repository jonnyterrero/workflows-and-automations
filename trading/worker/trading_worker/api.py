"""Lightweight FastAPI health/status endpoints for cloud observability."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import FastAPI

if TYPE_CHECKING:
    from trading_worker.runner import AutonomousWorker, WorkerState


def create_app(state: WorkerState, worker: AutonomousWorker | None = None) -> FastAPI:
    app = FastAPI(title="Autonomous Trading Worker", version="0.1.0")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok" if state.running or state.loops_completed >= 0 else "starting",
            "running": state.running,
        }

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return {
            "mode": state.mode.value,
            "active_strategies": state.active_strategies,
            "kill_switch": {
                "active": state.kill_switch_active,
                "reason": state.kill_switch_reason,
            },
            "equity_usd": str(state.equity_usd),
            "cash_usd": str(state.cash_usd),
            "loops_completed": state.loops_completed,
            "last_error": state.last_error,
            "running": state.running,
        }

    @app.post("/admin/reset-kill-switch")
    async def reset_kill_switch() -> dict[str, Any]:
        """Explicit operator reset of the persisted kill switch."""
        if worker is None:
            return {"ok": False, "error": "worker not attached"}
        worker.risk.reset_kill_switch()
        await worker.ledger.set_kill_switch(False, reason="operator_reset")
        state.kill_switch_active = False
        state.kill_switch_reason = None
        await worker.ledger.record_risk_event(
            "kill_switch_reset",
            "operator reset via /admin/reset-kill-switch",
            kill_switch=False,
        )
        return {"ok": True, "kill_switch_active": False}

    return app
