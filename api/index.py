"""Vercel Python serverless entrypoint for Stage 0 autonomous trading.

Exports a FastAPI ``app`` that reuses the worker dashboard / read APIs and adds
authenticated ``GET|POST /api/cron/tick`` for Hobby cron + GitHub Actions.

PyPI deps come from root ``requirements.txt``. Local packages are imported via
``sys.path`` (no local-path packaging in the Vercel lockfile).
"""

from __future__ import annotations

import os
import secrets
import sys
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Make trading_core / trading_adapters / trading_worker importable without
# installing local path projects (Vercel `uv lock` only resolves PyPI deps).
_REPO_ROOT = Path(__file__).resolve().parent.parent
for _rel in ("trading/core", "trading/adapters", "trading/worker"):
    _pkg_root = _REPO_ROOT / _rel
    _pkg_root_str = str(_pkg_root)
    if _pkg_root.is_dir() and _pkg_root_str not in sys.path:
        sys.path.insert(0, _pkg_root_str)

# Vercel read-only FS: default journal to /tmp before settings/journal resolve.
if os.getenv("VERCEL") in ("1", "true", "TRUE", "yes", "YES"):
    if not (os.getenv("TRADING_JOURNAL_PATH") or "").strip():
        os.environ["TRADING_JOURNAL_PATH"] = "/tmp/trading-journal.jsonl"
    os.environ.setdefault("SQLALCHEMY_NULL_POOL", "1")
    os.environ.setdefault("EXECUTION_MODE", "paper")
    os.environ.setdefault("CLOUD_MODE", "true")

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from trading_core.config import PlatformSettings
from trading_core.models import ExecutionMode
from trading_worker.api import create_app
from trading_worker.runner import AutonomousWorker, WorkerState

_state = WorkerState()
_worker: AutonomousWorker | None = None


def _build_worker() -> AutonomousWorker:
    """Construct a worker honoring ENABLED_STRATEGIES + LIVE_FEEDS_ENABLED."""
    settings = PlatformSettings()
    # Hard-guard: Vercel path stays on paper even if env was mis-set to live.
    if settings.execution_mode == ExecutionMode.LIVE and os.getenv("VERCEL"):
        settings = settings.model_copy(update={"execution_mode": ExecutionMode.PAPER})
    return AutonomousWorker(settings=settings, state=_state)


def _is_production_cloud() -> bool:
    return bool(
        os.getenv("VERCEL")
        or os.getenv("RAILWAY_ENVIRONMENT")
        or os.getenv("RENDER")
        or os.getenv("CLOUD_MODE", "").lower() in ("1", "true", "yes")
    )


def _authorize_cron(request: Request) -> JSONResponse | None:
    """Return an error response if unauthorized; otherwise ``None``."""
    cron_secret = (os.getenv("CRON_SECRET") or "").strip()
    admin_token = (os.getenv("ADMIN_API_TOKEN") or "").strip()
    if not cron_secret and not admin_token:
        if _is_production_cloud():
            return JSONResponse(
                {"ok": False, "error": "CRON_SECRET or ADMIN_API_TOKEN required"},
                status_code=503,
            )
        return None

    auth = request.headers.get("Authorization") or ""
    provided = ""
    if auth.lower().startswith("bearer "):
        provided = auth[7:].strip()

    matched = False
    if cron_secret and provided and secrets.compare_digest(provided, cron_secret):
        matched = True
    if admin_token and provided and secrets.compare_digest(provided, admin_token):
        matched = True
    if not matched:
        return JSONResponse(
            {"ok": False, "error": "invalid or missing bearer token"},
            status_code=401,
        )
    return None


async def _ensure_worker() -> AutonomousWorker:
    global _worker
    if _worker is not None:
        return _worker
    worker = _build_worker()
    await worker.setup()
    _worker = worker
    return worker


async def run_cron_tick() -> dict[str, Any]:
    """Execute one complete Stage 0 tick; return a JSON-serializable summary."""
    started = time.perf_counter()
    worker = await _ensure_worker()
    errors: list[str] = []
    summary: dict[str, Any] = {}
    try:
        summary = await worker.run_once()
        worker.state.loops_completed += 1
        worker.state.last_error = None
        await worker._persist_worker_state()
    except Exception as exc:  # noqa: BLE001 — surface any strategy/infra failure in JSON
        errors.append(str(exc))
        worker.state.last_error = str(exc)

    strategy_errors = summary.get("strategy_errors") or {}
    if isinstance(strategy_errors, dict):
        errors.extend(f"{sid}: {msg}" for sid, msg in strategy_errors.items())

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    live_feeds = bool(
        worker.feeds.enabled
        if worker.feeds is not None
        else worker.settings.live_feeds_enabled
    )
    return {
        "ok": len(errors) == 0,
        "timestamp": datetime.now(UTC).isoformat(),
        "mode": worker.settings.execution_mode.value,
        "live_feeds_enabled": live_feeds,
        "strategies_run": list(worker.state.active_strategies),
        "intents_created": int(summary.get("proposed") or 0),
        "fills_recorded": int(summary.get("fills") or 0),
        "errors": errors,
        "elapsed_ms": elapsed_ms,
        "approved": int(summary.get("approved") or 0),
        "rejected": int(summary.get("rejected") or 0),
        "intel": summary.get("intel"),
    }


def _mount_worker_routes(application: FastAPI, worker: AutonomousWorker) -> None:
    """Replace provisional routes with ones closed over the live worker."""
    fresh = create_app(_state, worker)
    application.router.routes.clear()
    for route in fresh.router.routes:
        application.router.routes.append(route)


def _register_cron_routes(application: FastAPI) -> None:
    @application.api_route("/api/cron/tick", methods=["GET", "POST"])
    async def cron_tick(request: Request) -> Any:
        denied = _authorize_cron(request)
        if denied is not None:
            return denied
        body = await run_cron_tick()
        return JSONResponse(body, status_code=200)


def build_app() -> FastAPI:
    """Create the ASGI app (Vercel entry + tests)."""

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        worker = await _ensure_worker()
        _mount_worker_routes(application, worker)
        _register_cron_routes(application)
        application.state.worker = worker
        try:
            yield
        finally:
            global _worker
            if worker.feeds is not None:
                with suppress(Exception):
                    await worker.feeds.aclose()
            if worker.intel is not None:
                with suppress(Exception):
                    await worker.intel.aclose()
            with suppress(Exception):
                await worker.alerts.aclose()
            with suppress(Exception):
                await worker.ledger.dispose()
            _worker = None

    application = FastAPI(
        title="Autonomous Trading Worker (Vercel)",
        version="0.5.0",
        lifespan=lifespan,
    )
    # Provisional routes so OpenAPI / cold starts list handlers before lifespan.
    provisional = create_app(_state, worker=None)
    for route in provisional.router.routes:
        application.router.routes.append(route)
    _register_cron_routes(application)
    return application


app = build_app()


def reset_worker_singleton() -> None:
    """Clear cached worker between tests."""
    global _worker
    _worker = None
