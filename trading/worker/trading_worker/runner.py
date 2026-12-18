"""24/7 async worker: Strategy -> RiskEngine -> Ledger -> Adapter."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress
from decimal import Decimal
from typing import Any

from trading_adapters.base import AdapterError, VenueAdapter
from trading_adapters.kalshi import KalshiAdapter
from trading_adapters.paper import PaperAdapter
from trading_core.config import PlatformSettings, RiskConfig, load_protected_symbols_from_policy
from trading_core.ledger import Ledger
from trading_core.models import ExecutionMode, Fill, OrderIntent, OrderState
from trading_core.risk import RiskEngine, SimplePortfolio, StrategyStats

from trading_worker.strategies.stage0_demo import Stage0DemoStrategy
from trading_worker.strategy import Strategy

logger = logging.getLogger("trading_worker")


class WorkerState:
    """Shared observability state for /health and /status."""

    def __init__(self) -> None:
        self.mode: ExecutionMode = ExecutionMode.PAPER
        self.active_strategies: list[str] = []
        self.kill_switch_active: bool = False
        self.kill_switch_reason: str | None = None
        self.equity_usd: Decimal = Decimal(0)
        self.cash_usd: Decimal = Decimal(0)
        self.loops_completed: int = 0
        self.last_error: str | None = None
        self.running: bool = False


class AutonomousWorker:
    def __init__(
        self,
        *,
        settings: PlatformSettings | None = None,
        ledger: Ledger | None = None,
        risk_engine: RiskEngine | None = None,
        adapter: VenueAdapter | None = None,
        strategies: list[Strategy] | None = None,
        state: WorkerState | None = None,
    ) -> None:
        self.settings = settings or PlatformSettings()
        self.ledger = ledger or Ledger(self.settings.database_url)
        protected = load_protected_symbols_from_policy(self.settings.policy_path)
        risk_cfg = RiskConfig(
            live_enabled=self.settings.live_enabled,
            protected_symbols=protected,
        )
        self.risk = risk_engine or RiskEngine(risk_cfg)
        self.adapter = adapter
        self.strategies = strategies or []
        self.state = state or WorkerState()
        self._stop = asyncio.Event()
        self.state.mode = self.settings.execution_mode
        self.state.active_strategies = [s.id for s in self.strategies]

    async def setup(self) -> None:
        await self.ledger.create_tables()
        active, reason = await self.ledger.get_kill_switch()
        self.risk._kill_switch_active = active
        self.state.kill_switch_active = active
        self.state.kill_switch_reason = reason

        if self.adapter is None:
            self.adapter = self._build_adapter()

        if not self.strategies:
            self.strategies = [
                Stage0DemoStrategy(
                    mode=self.settings.execution_mode,
                    symbol=os.getenv("STAGE0_SYMBOL"),
                )
            ]
            self.state.active_strategies = [s.id for s in self.strategies]

        # Seed paper equity snapshot if empty
        portfolio = await self.ledger.get_portfolio(
            self.settings.execution_mode,
            fallback_equity=Decimal(0),
        )
        if portfolio.equity_usd <= 0 and self.settings.execution_mode == ExecutionMode.PAPER:
            starting = self.settings.starting_paper_equity_usd
            await self.ledger.record_equity_snapshot(
                equity_usd=starting,
                peak_equity_usd=starting,
                cash_usd=starting,
                daily_pnl_usd=Decimal(0),
                mode=ExecutionMode.PAPER,
            )
            self.state.equity_usd = starting
            self.state.cash_usd = starting
        else:
            self.state.equity_usd = portfolio.equity_usd
            if isinstance(self.adapter, PaperAdapter):
                self.state.cash_usd = self.adapter.cash

    def _build_adapter(self) -> VenueAdapter:
        mode = self.settings.execution_mode
        if mode == ExecutionMode.PAPER:
            return PaperAdapter(starting_cash_usd=self.settings.starting_paper_equity_usd)
        if mode == ExecutionMode.DEMO:
            # Prefer Kalshi demo when credentials exist; otherwise paper
            if os.getenv("KALSHI_API_KEY_ID") and (
                os.getenv("KALSHI_PRIVATE_KEY_PEM") or os.getenv("KALSHI_PRIVATE_KEY_PATH")
            ):
                return KalshiAdapter(
                    allow_production=self.settings.kalshi_allow_production,
                    mode=ExecutionMode.DEMO,
                )
            logger.warning("DEMO mode without Kalshi credentials; falling back to PaperAdapter")
            return PaperAdapter(starting_cash_usd=self.settings.starting_paper_equity_usd)
        # LIVE refused unless explicitly enabled — still construct paper as fail-safe
        if not self.settings.live_enabled:
            logger.error("LIVE mode requested but live_enabled=false; using PaperAdapter")
            return PaperAdapter(starting_cash_usd=self.settings.starting_paper_equity_usd)
        raise AdapterError("LIVE venue selection not implemented in Phase 1; use PAPER or DEMO")

    def request_stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        await self.setup()
        self.state.running = True
        logger.info(
            "worker started mode=%s strategies=%s interval=%ss",
            self.settings.execution_mode.value,
            self.state.active_strategies,
            self.settings.loop_interval_seconds,
        )
        try:
            while not self._stop.is_set():
                try:
                    await self.run_once()
                    self.state.loops_completed += 1
                    self.state.last_error = None
                except Exception as exc:
                    self.state.last_error = str(exc)
                    logger.exception("worker loop error")
                try:
                    await asyncio.wait_for(
                        self._stop.wait(),
                        timeout=self.settings.loop_interval_seconds,
                    )
                except TimeoutError:
                    continue
        finally:
            self.state.running = False
            if self.adapter is not None:
                await self.adapter.aclose()
            await self.ledger.dispose()
            logger.info("worker stopped after %s loops", self.state.loops_completed)

    async def run_once(self) -> dict[str, Any]:
        assert self.adapter is not None
        mode = self.settings.execution_mode
        portfolio = await self._portfolio_view()
        self.state.equity_usd = portfolio.equity_usd
        self.state.kill_switch_active = self.risk.kill_switch_active

        summary: dict[str, Any] = {
            "proposed": 0,
            "approved": 0,
            "rejected": 0,
            "fills": 0,
        }

        for strategy in self.strategies:
            run_id = await self.ledger.start_strategy_run(strategy.id, mode)
            stats = await self.ledger.get_strategy_stats(strategy.id)
            intents = await strategy.on_tick(adapter=self.adapter, portfolio=portfolio)
            summary["proposed"] += len(intents)

            approved = rejected = fills = 0
            for intent in intents:
                result = await self._process_intent(intent, portfolio, stats)
                if result == "approved":
                    approved += 1
                elif result == "fill":
                    approved += 1
                    fills += 1
                else:
                    rejected += 1

            await self.ledger.finish_strategy_run(
                run_id,
                intents_proposed=len(intents),
                intents_approved=approved,
                intents_rejected=rejected,
                fills_count=fills,
            )
            summary["approved"] += approved
            summary["rejected"] += rejected
            summary["fills"] += fills

        # Refresh equity snapshot
        await self._snapshot_equity()
        return summary

    async def _process_intent(
        self,
        intent: OrderIntent,
        portfolio: SimplePortfolio,
        stats: StrategyStats,
    ) -> str:
        assert self.adapter is not None
        await self.ledger.save_order_intent(intent)

        quote_fee = None
        with suppress(Exception):
            q = await self.adapter.get_quote(intent.symbol)
            quote_fee = q.fee_bps

        verdict = self.risk.evaluate(
            intent,
            portfolio,
            strategy_stats=stats,
            quote_fee_bps=quote_fee,
        )

        if verdict.kill_switch_active:
            await self.ledger.set_kill_switch(True, "; ".join(verdict.reasons))
            await self.ledger.record_risk_event(
                "kill_switch",
                "; ".join(verdict.reasons),
                order_id=intent.id,
                kill_switch=True,
            )
            self.state.kill_switch_active = True
            self.state.kill_switch_reason = "; ".join(verdict.reasons)

        if not verdict.approved:
            rejected = intent.transition(
                OrderState.REJECTED,
                reason="; ".join(verdict.reasons),
            )
            await self.ledger.save_order_intent(rejected)
            await self.ledger.record_risk_event(
                "reject",
                "; ".join(verdict.reasons),
                order_id=intent.id,
                kill_switch=verdict.kill_switch_active,
            )
            return "rejected"

        sized = intent.model_copy(
            update={
                "quantity": verdict.sized_quantity or intent.quantity,
                "notional_usd": verdict.sized_notional_usd,
                "state": OrderState.RISK_CHECKED,
            }
        )
        await self.ledger.save_order_intent(sized)

        pre = await self.adapter.preflight_order(sized)
        if not pre.ok:
            rejected = sized.transition(
                OrderState.REJECTED,
                reason="; ".join(pre.messages),
            )
            await self.ledger.save_order_intent(rejected)
            return "rejected"

        preflighted = sized.transition(OrderState.PREFLIGHTED)
        await self.ledger.save_order_intent(preflighted)

        try:
            result = await self.adapter.place_order(preflighted)
        except AdapterError as exc:
            rejected = preflighted.transition(OrderState.REJECTED, reason=str(exc))
            await self.ledger.save_order_intent(rejected)
            return "rejected"

        if isinstance(result, Fill):
            submitted = preflighted.model_copy(
                update={
                    "state": OrderState.FILLED,
                    "venue_order_id": (result.metadata or {}).get("venue_order_id"),
                }
            )
            await self.ledger.save_order_intent(submitted)
            await self.ledger.save_fill(result)
            if isinstance(self.adapter, PaperAdapter):
                for pos in await self.adapter.get_positions():
                    await self.ledger.upsert_position(pos)
            return "fill"

        # Resting order
        submitted = result if result.state == OrderState.SUBMITTED else result.transition(
            OrderState.SUBMITTED
        )
        await self.ledger.save_order_intent(submitted)
        return "approved"

    async def _portfolio_view(self) -> SimplePortfolio:
        fallback = self.settings.starting_paper_equity_usd
        portfolio = await self.ledger.get_portfolio(
            self.settings.execution_mode,
            fallback_equity=fallback,
        )
        if isinstance(self.adapter, PaperAdapter):
            equity = self.adapter.equity()
            peak = max(portfolio.peak_equity_usd, equity)
            return SimplePortfolio(
                equity_usd=equity,
                peak_equity_usd=peak,
                daily_pnl_usd=portfolio.daily_pnl_usd,
                open_symbols=portfolio.open_symbols,
                closed_trade_count=portfolio.closed_trade_count,
                net_expectancy_usd=portfolio.net_expectancy_usd,
                realized_max_drawdown_pct=portfolio.realized_max_drawdown_pct,
            )
        return portfolio

    async def _snapshot_equity(self) -> None:
        portfolio = await self._portfolio_view()
        cash = (
            self.adapter.cash
            if isinstance(self.adapter, PaperAdapter)
            else portfolio.equity_usd
        )
        await self.ledger.record_equity_snapshot(
            equity_usd=portfolio.equity_usd,
            peak_equity_usd=portfolio.peak_equity_usd,
            cash_usd=cash,
            daily_pnl_usd=portfolio.daily_pnl_usd,
            mode=self.settings.execution_mode,
        )
        self.state.equity_usd = portfolio.equity_usd
        self.state.cash_usd = cash


async def _serve_api(worker: AutonomousWorker) -> None:
    import uvicorn

    from trading_worker.api import create_app

    app = create_app(worker.state, worker)
    config = uvicorn.Config(
        app,
        host=worker.settings.health_host,
        port=int(os.getenv("PORT", worker.settings.health_port)),
        log_level="info",
    )
    server = uvicorn.Server(config)
    await server.serve()


async def async_main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = PlatformSettings()
    state = WorkerState()
    worker = AutonomousWorker(settings=settings, state=state)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, worker.request_stop)

    api_task = asyncio.create_task(_serve_api(worker), name="health-api")
    worker_task = asyncio.create_task(worker.run_forever(), name="trading-loop")

    done, pending = await asyncio.wait(
        {api_task, worker_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    worker.request_stop()
    for task in pending:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    for task in done:
        with suppress(Exception):
            await task


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
