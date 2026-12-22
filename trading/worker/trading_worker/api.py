"""FastAPI health/status/dashboard endpoints for cloud observability."""

from __future__ import annotations

import os
import secrets
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

if TYPE_CHECKING:
    from trading_worker.runner import AutonomousWorker, WorkerState

_bearer = HTTPBearer(auto_error=False)
_DASHBOARD_PATH = Path(__file__).with_name("dashboard.html")


def create_app(state: WorkerState, worker: AutonomousWorker | None = None) -> FastAPI:
    app = FastAPI(title="Autonomous Trading Worker", version="0.4.0")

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
        venues = list(state.active_venues)
        if worker is not None and not venues:
            venues = [v.value for v in worker.adapters_by_venue]
        # Keep feed_health + commander controls accurate across warm instances.
        if worker is not None:
            await worker._hydrate_control_state()
            if worker.feeds is not None:
                state.feed_health = worker.feeds.health_snapshot()
                state.live_feeds_enabled = worker.feeds.enabled
            worker._sync_agent_state_view()
        live_flags = dict(state.venue_live_flags)
        known = ("kalshi", "okx_us", "polymarket_us", "public", "paper")
        venue_status = {
            name: {
                "wired": name in venues,
                "allow_live": bool(live_flags.get(name, False)),
            }
            for name in known
        }
        dd_limit = "15"
        if worker is not None:
            dd_limit = str(worker.risk.config.max_drawdown_pct)
        runtime_src = getattr(state, "runtime_state_source", "defaults")
        # Ledger hydration from Neon worker_state is current; agent-state "stale"
        # only refers to the optional external holdings bundle, not the equity tile.
        ledger_fresh = runtime_src in (
            "worker_state",
            "equity_snapshot",
            "positions",
            "seed",
        )
        source_label = {
            "worker_state": "ledger (Neon worker_state)",
            "equity_snapshot": "ledger (equity snapshot)",
            "positions": "ledger (positions)",
            "seed": "ledger (seeded)",
            "defaults": "defaults",
        }.get(runtime_src, f"ledger ({runtime_src})")
        return {
            "mode": state.mode.value,
            "platform_mode": getattr(state, "platform_mode", "dual"),
            "paused_strategies": list(getattr(state, "paused_strategies", [])),
            "active_strategies": state.active_strategies,
            "active_venues": venues,
            "venues": venue_status,
            "venue_live_flags": live_flags,
            "kill_switch": {
                "active": state.kill_switch_active,
                "reason": state.kill_switch_reason,
            },
            "equity_usd": str(state.equity_usd),
            "cash_usd": str(state.cash_usd),
            "daily_pnl_usd": str(state.daily_pnl_usd),
            "realized_pnl_usd": str(getattr(state, "realized_pnl_usd", Decimal(0))),
            "unrealized_pnl_usd": str(getattr(state, "unrealized_pnl_usd", Decimal(0))),
            "peak_equity_usd": str(getattr(state, "peak_equity_usd", state.equity_usd)),
            "drawdown_pct": str(state.drawdown_pct),
            "drawdown_limit_pct": dd_limit,
            "loops_completed": state.loops_completed,
            "last_error": state.last_error,
            "strategy_errors": dict(state.strategy_errors),
            "running": state.running,
            "live_feeds_enabled": state.live_feeds_enabled,
            "feed_health": dict(state.feed_health),
            "agent_state_loaded_from": state.agent_state_loaded_from,
            "agent_state_stale": state.agent_state_stale,
            "runtime_state_source": runtime_src,
            "ledger_source_label": source_label,
            "ledger_fresh": ledger_fresh,
            "overlap_exposure": dict(state.overlap_exposure),
            "disclaimer": "PAPER MODE / analysis only, not financial advice.",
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
                    "rationale": r.rationale,
                    "outcome": r.outcome.value if r.outcome else None,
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

        # Attach venue context to graduation rows for the dashboard.
        strategy_venue = {
            "stage0_kalshi": "kalshi",
            "stage0_okx_crypto": "okx_us",
            "stage0_polymarket_us": "polymarket_us",
            "stage0_public_rebalance": "public",
            "stage0_demo": "paper",
        }
        for row in graduation:
            sid = str(row.get("strategy_id") or "")
            row["venue"] = strategy_venue.get(sid, "unknown")

        return {
            "kill_switch": {
                "active": state.kill_switch_active,
                "reason": state.kill_switch_reason,
            },
            "daily_pnl_usd": str(portfolio_daily),
            "drawdown_pct": str(drawdown),
            "equity_usd": str(state.equity_usd),
            "graduation": graduation,
            "venues": list(state.active_venues),
            "venue_live_flags": dict(state.venue_live_flags),
        }

    @app.get("/portfolio")
    async def portfolio() -> dict[str, Any]:
        """Loaded agent-state holdings/watchlist, as_of staleness, overlap exposure."""
        if worker is None:
            return {
                "watchlist": [],
                "positions": [],
                "cash": [],
                "as_of": None,
                "stale": True,
                "warnings": ["worker not attached"],
                "overlap": dict(state.overlap_exposure),
                "live_feeds": {
                    "enabled": state.live_feeds_enabled,
                    "health": dict(state.feed_health),
                },
            }
        snap = worker.agent_state
        portfolio_view = await worker._portfolio_view()
        overlap = worker.risk.overlap_summary(portfolio_view)
        state.overlap_exposure = {
            k: (str(v) if isinstance(v, Decimal) else v) for k, v in overlap.items()
        }
        if worker.feeds is not None:
            state.feed_health = worker.feeds.health_snapshot()
            state.live_feeds_enabled = worker.feeds.enabled
        return {
            "loaded_from": snap.loaded_from,
            "as_of": snap.as_of.isoformat() if snap.as_of else snap.as_of_raw,
            "as_of_raw": snap.as_of_raw,
            "holdings_source": snap.holdings_source,
            "stale": snap.stale,
            "staleness_days": snap.staleness_days,
            "warnings": list(snap.warnings),
            "watchlist": [w.model_dump(mode="json") for w in snap.watchlist],
            "positions": [p.model_dump(mode="json") for p in snap.positions],
            "cash": [c.model_dump(mode="json") for c in snap.cash],
            "policy": snap.policy.model_dump(mode="json"),
            "overlap": {
                k: (str(v) if isinstance(v, Decimal) else v) for k, v in overlap.items()
            },
            "live_feeds": {
                "enabled": state.live_feeds_enabled,
                "health": dict(state.feed_health),
            },
        }

    @app.get("/journal")
    async def journal(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
        """Recent agent-state-compatible ``trd-*`` journal records."""
        if worker is None:
            return {"records": [], "path": None, "enabled": False}
        records = worker.journal.recent_dicts(limit)
        return {
            "records": records,
            "path": str(worker.journal.path) if worker.journal.path else None,
            "enabled": worker.journal.enabled,
            "count": len(records),
        }

    @app.get("/trade-helper")
    async def trade_helper(
        refresh: bool = Query(False),
        limit: int = Query(20, ge=1, le=50),
    ) -> dict[str, Any]:
        """Latest Trade Helper setups (decision-support only; never places orders).

        ``?refresh=true`` generates fresh setups on demand (cooldown-guarded).
        """
        empty: dict[str, Any] = {
            "enabled": False,
            "setups": [],
            "batch_id": None,
            "refreshed": False,
            "cooldown_remaining_seconds": 0,
            "errors": [],
        }
        if worker is None:
            return {**empty, "errors": ["worker not attached"]}

        live_on = bool(
            worker.feeds.enabled
            if worker.feeds is not None
            else worker.settings.live_feeds_enabled
        )
        errors: list[str] = []
        refreshed = False
        setups: list[dict[str, Any]] = []

        if refresh:
            try:
                remaining = worker.trade_helper.cooldown_remaining()
                force = remaining <= 0 or not worker.trade_helper.last_setups
                generated = await worker.refresh_trade_helper(force=force or remaining <= 0)
                refreshed = True
                setups = [s.to_dict() if hasattr(s, "to_dict") else s for s in generated]
                errors.extend(worker.trade_helper.last_errors)
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))

        if not setups:
            setups = await worker.ledger.list_latest_trade_setups(limit=limit)
            if not setups and worker.trade_helper.last_setups:
                setups = [s.to_dict() for s in worker.trade_helper.last_setups[:limit]]

        return {
            "enabled": live_on,
            "setups": setups[:limit],
            "batch_id": worker.trade_helper.last_batch_id
            or (setups[0].get("batch_id") if setups else None),
            "refreshed": refreshed,
            "cooldown_remaining_seconds": round(
                worker.trade_helper.cooldown_remaining(), 1
            ),
            "errors": errors or list(worker.trade_helper.last_errors),
            "note": "Decision-support only. Never places orders. Leverage off.",
        }

    @app.get("/readiness")
    async def readiness() -> dict[str, Any]:
        """Stage 0 paper graduation readiness from Neon/SQLite ledger facts."""
        if worker is None:
            return {
                "platform_ready": False,
                "mode": state.mode.value,
                "kill_switch_active": state.kill_switch_active,
                "loops_completed": state.loops_completed,
                "strategies": [],
                "blockers": ["worker not attached"],
            }
        rows = await worker.ledger.strategy_readiness(
            list(state.active_strategies) or [s.id for s in worker.strategies],
            mode=worker.settings.execution_mode,
            loops_completed=state.loops_completed,
            kill_switch_active=state.kill_switch_active,
            min_ticks=50,
            min_fills=10,
            max_drawdown_pct=Decimal("5"),
            min_expectancy_usd=Decimal("0"),
        )
        platform_blockers: list[str] = []
        if state.kill_switch_active:
            platform_blockers.append("kill switch active")
        if state.loops_completed < 50:
            platform_blockers.append(
                f"platform ticks {state.loops_completed} < 50"
            )
        any_ready = any(r.get("ready_for_live") for r in rows)
        return {
            "platform_ready": bool(any_ready) and not platform_blockers,
            "mode": worker.settings.execution_mode.value,
            "platform_mode": getattr(state, "platform_mode", "dual"),
            "kill_switch_active": state.kill_switch_active,
            "loops_completed": state.loops_completed,
            "equity_usd": str(state.equity_usd),
            "drawdown_pct": str(state.drawdown_pct),
            "strategies": rows,
            "blockers": platform_blockers,
            "gates": {
                "min_ticks": 50,
                "min_fills": 10,
                "max_drawdown_pct": "5",
                "min_expectancy_usd": "0",
                "kill_switch_clear": True,
            },
        }

    @app.get("/intel")
    async def intel(
        limit: int = Query(50, ge=1, le=100),
        movers: int = Query(10, ge=1, le=50),
    ) -> dict[str, Any]:
        """Latest Polymarket + Kalshi snapshots, probability movers, Trade Helpers."""
        empty = {
            "enabled": False,
            "snapshots": [],
            "polymarket": [],
            "kalshi": [],
            "movers": [],
            "signals": [],
            "errors": [],
            "batch_id": None,
            "captured_at": None,
        }
        if worker is None:
            return {**empty, "errors": ["worker not attached"]}

        live_on = bool(
            worker.feeds.enabled
            if worker.feeds is not None
            else worker.settings.live_feeds_enabled
        )
        snapshots = await worker.ledger.list_latest_intel_snapshots(limit=limit)
        mover_rows = await worker.ledger.list_intel_movers(limit=movers)
        signals: list[dict[str, Any]] = []
        errors = list(state.intel_errors)
        if worker.intel is not None and worker.intel.last_result is not None:
            signals = [s.to_dict() for s in worker.intel.last_result.signals]
            errors = list(worker.intel.last_result.errors) or errors
        elif snapshots:
            # Reconstruct helpers from stored snapshots when in-memory result is cold.
            from trading_worker.intel import (
                MarketIntelRecord,
                generate_trade_helpers,
            )

            records: list[MarketIntelRecord] = []
            for row in snapshots:
                try:
                    records.append(
                        MarketIntelRecord(
                            venue=str(row["venue"]),
                            market_id=str(row["market_id"]),
                            slug=row.get("slug"),
                            ticker=row.get("ticker"),
                            question=str(row.get("question") or ""),
                            category=str(row.get("category") or "other"),
                            yes_price=Decimal(str(row["yes_price"])),
                            no_price=Decimal(str(row["no_price"])),
                            spread=Decimal(str(row.get("spread") or 0)),
                            volume_24h=(
                                Decimal(str(row["volume_24h"]))
                                if row.get("volume_24h") is not None
                                else None
                            ),
                            liquidity=(
                                Decimal(str(row["liquidity"]))
                                if row.get("liquidity") is not None
                                else None
                            ),
                            captured_at=datetime.fromisoformat(
                                str(row["captured_at"]).replace("Z", "+00:00")
                            )
                            if row.get("captured_at")
                            else datetime.now(UTC),
                            delta_prob=(
                                Decimal(str(row["delta_prob"]))
                                if row.get("delta_prob") is not None
                                else None
                            ),
                        )
                    )
                except Exception:
                    continue
            signals = [s.to_dict() for s in generate_trade_helpers(records)]

        return {
            "enabled": live_on,
            "batch_id": state.intel_last_batch_id
            or (snapshots[0].get("batch_id") if snapshots else None),
            "captured_at": state.intel_captured_at
            or (snapshots[0].get("captured_at") if snapshots else None),
            "snapshot_count": state.intel_snapshot_count or len(snapshots),
            "signal_count": state.intel_signal_count or len(signals),
            "snapshots": snapshots,
            "polymarket": [s for s in snapshots if s.get("venue") == "polymarket"],
            "kalshi": [s for s in snapshots if s.get("venue") == "kalshi"],
            "movers": mover_rows,
            "signals": signals,
            "errors": errors,
        }

    def _refuse_live_or_limit_raise(body: dict[str, Any] | None) -> None:
        """Hard refuse any payload that would enable live trading or raise limits."""
        if not body:
            return
        forbidden_true = (
            "live_enabled",
            "allow_live",
            "kalshi_allow_production",
            "okx_allow_live",
            "polymarket_us_allow_live",
            "public_allow_live",
            "add_funds",
            "deposit",
        )
        for key in forbidden_true:
            val = body.get(key)
            if val is True or str(val).lower() in ("1", "true", "yes", "on"):
                raise HTTPException(
                    status_code=403,
                    detail=f"refused: enabling {key} is out of scope for commander API",
                )
        for key in (
            "max_position_pct_equity",
            "stage1_max_order_usd",
            "daily_loss_limit_usd",
            "max_drawdown_pct",
            "starting_paper_equity_usd",
        ):
            if key in body:
                raise HTTPException(
                    status_code=403,
                    detail=f"refused: raising/changing {key} requires a separate process",
                )
        if str(body.get("execution_mode") or "").lower() == "live":
            raise HTTPException(
                status_code=403,
                detail="refused: live execution mode is out of scope",
            )

    async def _read_json(request: Request) -> dict[str, Any]:
        with suppress(Exception):
            body = await request.json()
            if isinstance(body, dict):
                return body
        return {}

    @app.get("/equity")
    async def equity_curve(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
        """Equity snapshot history for the dashboard curve (real ledger data only)."""
        if worker is None:
            return {"points": [], "count": 0}
        points = await worker.ledger.list_equity_snapshots(
            worker.settings.execution_mode,
            limit=limit,
        )
        return {"points": points, "count": len(points), "mode": worker.settings.execution_mode.value}

    @app.get("/admin/commander")
    async def commander_snapshot(
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        """Single consolidated read for the trading bot / dashboard commander."""
        if worker is None:
            raise HTTPException(status_code=503, detail="worker not attached")
        status_body = await status()
        positions_body = await positions()
        intents_body = await intents(limit=20)
        intel_body = await intel(limit=30, movers=10)
        helper_body = await trade_helper(refresh=False, limit=20)
        ready_body = await readiness()
        equity_body = await equity_curve(limit=100)
        audit = await worker.ledger.list_admin_audit(limit=20)
        return {
            "ok": True,
            "status": status_body,
            "positions": positions_body,
            "orders": intents_body,
            "intel": intel_body,
            "trade_helper": helper_body,
            "readiness": ready_body,
            "equity": equity_body,
            "feed_health": status_body.get("feed_health") or {},
            "audit": audit,
            "disclaimer": "PAPER MODE / analysis only, not financial advice.",
        }

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        """Tiny SVG mark so browsers stop 404-ing /favicon.ico."""
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            '<rect width="32" height="32" rx="8" fill="#0a0b0d"/>'
            '<text x="16" y="22" text-anchor="middle" font-size="16" '
            'font-family="system-ui,sans-serif" font-weight="700" fill="#7aa2ff">P</text>'
            "</svg>"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/admin/audit")
    async def admin_audit(
        limit: int = Query(50, ge=1, le=200),
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        if worker is None:
            return {"records": []}
        return {"records": await worker.ledger.list_admin_audit(limit=limit)}

    @app.post("/admin/tick")
    async def admin_tick(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        """Run one paper tick now. Refuses live execution."""
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        if worker is None:
            raise HTTPException(status_code=503, detail="worker not attached")
        if worker.settings.execution_mode.value == "live":
            raise HTTPException(status_code=403, detail="refused: live ticks disabled")
        reason = str(body.get("reason") or "commander_tick")
        summary = await worker.run_once()
        worker.state.loops_completed += 1
        await worker._persist_worker_state()
        await worker.ledger.record_admin_audit(
            action="tick",
            reason=reason,
            detail={
                "proposed": summary.get("proposed"),
                "fills": summary.get("fills"),
                "loops_completed": worker.state.loops_completed,
            },
        )
        return {
            "ok": True,
            "mode": worker.settings.execution_mode.value,
            "loops_completed": worker.state.loops_completed,
            "summary": summary,
        }

    @app.post("/admin/platform-mode")
    async def admin_platform_mode(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        if worker is None:
            raise HTTPException(status_code=503, detail="worker not attached")
        mode = str(body.get("mode") or body.get("platform_mode") or "").strip()
        reason = str(body.get("reason") or f"set platform_mode={mode}")
        try:
            ctrl = await worker.set_platform_mode(mode, reason=reason)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, **ctrl}

    @app.post("/admin/strategies/pause")
    async def admin_pause_strategy(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        if worker is None:
            raise HTTPException(status_code=503, detail="worker not attached")
        sid = str(body.get("strategy_id") or "").strip()
        reason = str(body.get("reason") or f"pause {sid}")
        try:
            ctrl = await worker.pause_strategy(sid, reason=reason)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, **ctrl}

    @app.post("/admin/strategies/resume")
    async def admin_resume_strategy(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        if worker is None:
            raise HTTPException(status_code=503, detail="worker not attached")
        sid = str(body.get("strategy_id") or "").strip()
        reason = str(body.get("reason") or f"resume {sid}")
        try:
            ctrl = await worker.resume_strategy(sid, reason=reason)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, **ctrl}

    @app.post("/admin/retire-demo-positions")
    async def admin_retire_demo(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        if worker is None:
            raise HTTPException(status_code=503, detail="worker not attached")
        reason = str(body.get("reason") or "retire leftover demo positions")
        try:
            result = await worker.retire_demo_positions(reason=reason)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"ok": True, **result}

    @app.post("/admin/reset-kill-switch")
    async def reset_kill_switch(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        """Explicit operator reset of the persisted kill switch."""
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        reason = str(body.get("reason") or "operator_reset")
        if worker is None:
            return {"ok": False, "error": "worker not attached"}
        worker.risk.reset_kill_switch()
        await worker.ledger.set_kill_switch(False, reason=reason)
        state.kill_switch_active = False
        state.kill_switch_reason = None
        await worker.ledger.record_risk_event(
            "kill_switch_reset",
            f"operator reset via /admin/reset-kill-switch: {reason}",
            kill_switch=False,
        )
        await worker.ledger.record_admin_audit(
            action="kill_switch_release",
            reason=reason,
            detail={"kill_switch_active": False},
        )
        await worker._persist_worker_state()
        return {"ok": True, "kill_switch_active": False}

    @app.post("/admin/kill-switch")
    async def trip_kill_switch(
        request: Request,
        _: None = Depends(require_admin),
    ) -> dict[str, Any]:
        """Trip the kill switch (cloud requires ``ADMIN_API_TOKEN``)."""
        body = await _read_json(request)
        _refuse_live_or_limit_raise(body)
        reason = str(body.get("reason") or "operator_trip")
        if worker is None:
            return {"ok": False, "error": "worker not attached"}
        worker.risk.trip_kill_switch()
        await worker.ledger.set_kill_switch(True, reason=reason)
        state.kill_switch_active = True
        state.kill_switch_reason = reason
        await worker.ledger.record_risk_event(
            "kill_switch",
            f"operator trip via /admin/kill-switch: {reason}",
            kill_switch=True,
        )
        await worker.ledger.record_admin_audit(
            action="kill_switch_engage",
            reason=reason,
            detail={"kill_switch_active": True},
        )
        await worker.alerts.circuit_breaker(reason)
        await worker._persist_worker_state()
        return {"ok": True, "kill_switch_active": True, "reason": reason}

    return app
