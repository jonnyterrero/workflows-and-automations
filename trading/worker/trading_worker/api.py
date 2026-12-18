"""FastAPI health/status/dashboard endpoints for cloud observability."""

from __future__ import annotations

import os
import secrets
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

if TYPE_CHECKING:
    from trading_worker.runner import AutonomousWorker, WorkerState

_bearer = HTTPBearer(auto_error=False)
_DASHBOARD_PATH = Path(__file__).with_name("dashboard.html")


def create_app(state: WorkerState, worker: AutonomousWorker | None = None) -> FastAPI:
    app = FastAPI(title="Autonomous Trading Worker", version="0.2.0")

    def _admin_token() -> str:
        if worker is not None:
            return (worker.settings.admin_api_token or "").strip()
        return (os.getenv("ADMIN_API_TOKEN") or "").strip()

    def _is_cloud() -> bool:
        if worker is not None:
            return worker.settings.is_cloud()
        return bool(
            os.getenv("RAILWAY_ENVIRONMENT")
            or os.getenv("RAILWAY_SERVICE_NAME")
            or os.getenv("CLOUD_MODE", "").lower() in ("1", "true", "yes")
        )

    async def require_admin(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> None:
        token = _admin_token()
        if not token:
            if _is_cloud():
                raise HTTPException(
                    status_code=403,
                    detail="ADMIN_API_TOKEN required in cloud mode",
                )
            # Local / paper without token: allow (dev convenience)
            return
        provided = credentials.credentials if credentials else ""
        if not provided or not secrets.compare_digest(provided, token):
            raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        html = _DASHBOARD_PATH.read_text(encoding="utf-8")
        return HTMLResponse(html)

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
            "daily_pnl_usd": str(state.daily_pnl_usd),
            "drawdown_pct": str(state.drawdown_pct),
            "loops_completed": state.loops_completed,
            "last_error": state.last_error,
            "strategy_errors": dict(state.strategy_errors),
            "running": state.running,
        }

    @app.get("/positions")
    async def positions() -> dict[str, Any]:
        if worker is None:
            return {"positions": []}
        rows = await worker.ledger.list_positions(worker.settings.execution_mode)
        # Prefer live adapter positions when available
        live: list[dict[str, Any]] = []
        for adapter in worker.adapters_by_venue.values():
            try:
                for pos in await adapter.get_positions():
                    live.append(pos.model_dump(mode="json"))
            except Exception:
                continue
        ledger_rows = [p.model_dump(mode="json") for p in rows]
        return {"positions": live or ledger_rows, "source": "adapter" if live else "ledger"}

    @app.get("/intents")
    async def intents(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
        if worker is None:
            return {"intents": []}
        rows = await worker.ledger.list_recent_orders(limit)
        return {
            "intents": [
                {
                    "id": r.id,
                    "strategy_id": r.strategy_id,
                    "venue": r.venue.value,
                    "symbol": r.symbol,
                    "side": r.side.value,
                    "quantity": str(r.quantity),
                    "limit_price": str(r.limit_price) if r.limit_price is not None else None,
                    "state": r.state.value,
                    "reject_reason": r.reject_reason,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]
        }

    @app.get("/risk")
    async def risk() -> dict[str, Any]:
        graduation: list[dict[str, Any]] = []
        portfolio_daily = state.daily_pnl_usd
        drawdown = state.drawdown_pct
        if worker is not None:
            cfg = worker.risk.config
            graduation = await worker.ledger.graduation_progress(
                state.active_strategies,
                min_trades=cfg.graduation_min_trades,
                min_expectancy_usd=cfg.graduation_min_expectancy_usd,
                max_drawdown_pct=cfg.graduation_max_drawdown_pct,
            )
            portfolio = await worker.ledger.get_portfolio(
                worker.settings.execution_mode,
                fallback_equity=worker.settings.starting_paper_equity_usd,
            )
            portfolio_daily = portfolio.daily_pnl_usd
            peak = portfolio.peak_equity_usd or portfolio.equity_usd
            if peak > 0:
                drawdown = max(
                    Decimal(0),
                    (peak - portfolio.equity_usd) / peak * Decimal(100),
                )
            state.daily_pnl_usd = portfolio_daily
            state.drawdown_pct = drawdown

        return {
            "kill_switch": {
                "active": state.kill_switch_active,
                "reason": state.kill_switch_reason,
            },
            "daily_pnl_usd": str(portfolio_daily),
            "drawdown_pct": str(drawdown),
            "equity_usd": str(state.equity_usd),
            "graduation": graduation,
        }

    @app.post("/admin/reset-kill-switch")
    async def reset_kill_switch(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        """Explicit operator reset of the persisted kill switch."""
        _ = request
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
