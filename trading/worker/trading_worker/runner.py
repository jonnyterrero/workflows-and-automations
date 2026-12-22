"""24/7 async worker: multi-strategy Strategy -> RiskEngine -> Ledger -> Adapter."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import suppress
from decimal import Decimal
from typing import Any

from trading_adapters.base import AdapterError, VenueAdapter
from trading_adapters.feeds import LiveMarketFeeds
from trading_adapters.kalshi import KalshiAdapter
from trading_adapters.okx_us import OKXUSAdapter
from trading_adapters.paper import PaperAdapter
from trading_adapters.polymarket_us import PolymarketUSAdapter
from trading_adapters.public import PublicAdapter
from trading_core.agent_state import AgentStateLoader, AgentStateSnapshot
from trading_core.config import PlatformSettings, RiskConfig, load_protected_symbols_from_policy
from trading_core.journal import TradingJournal
from trading_core.ledger import Ledger
from trading_core.models import ExecutionMode, Fill, OrderIntent, OrderState, Venue
from trading_core.risk import RiskEngine, SimplePortfolio, StrategyStats, SymbolExposure

from trading_worker.alerts import AlertNotifier
from trading_worker.intel import IntelEngine, IntelRefreshResult
from trading_worker.strategies.stage0_demo import Stage0DemoStrategy
from trading_worker.strategies.stage0_kalshi import Stage0KalshiStrategy
from trading_worker.strategies.stage0_okx_crypto import Stage0OkxCryptoStrategy
from trading_worker.strategies.stage0_polymarket_us import Stage0PolymarketUSStrategy
from trading_worker.strategies.stage0_public_rebalance import Stage0PublicRebalanceStrategy
from trading_worker.strategy import Strategy
from trading_worker.trade_helper import TradeHelperEngine

logger = logging.getLogger("trading_worker")


class WorkerState:
    """Shared observability state for /health, /status, /risk, and dashboard."""

    def __init__(self) -> None:
        self.mode: ExecutionMode = ExecutionMode.PAPER
        self.active_strategies: list[str] = []
        self.active_venues: list[str] = []
        self.kill_switch_active: bool = False
        self.kill_switch_reason: str | None = None
        self.equity_usd: Decimal = Decimal(0)
        self.cash_usd: Decimal = Decimal(0)
        self.daily_pnl_usd: Decimal = Decimal(0)
        self.realized_pnl_usd: Decimal = Decimal(0)
        self.unrealized_pnl_usd: Decimal = Decimal(0)
        self.peak_equity_usd: Decimal = Decimal(0)
        self.drawdown_pct: Decimal = Decimal(0)
        self.loops_completed: int = 0
        self.last_error: str | None = None
        self.strategy_errors: dict[str, str] = {}
        self.running: bool = False
        self.graduation_alerted: set[str] = set()
        # Per-venue live opt-in flags surfaced on /status and /risk
        self.venue_live_flags: dict[str, bool] = {
            Venue.KALSHI.value: False,
            Venue.OKX_US.value: False,
            Venue.POLYMARKET_US.value: False,
            Venue.PUBLIC.value: False,
        }
        # Phase 4 observability
        self.live_feeds_enabled: bool = False
        self.feed_health: dict[str, Any] = {}
        self.agent_state_loaded_from: str = "defaults"
        self.agent_state_stale: bool = False
        self.agent_state_warnings: list[str] = []
        self.overlap_exposure: dict[str, Any] = {}
        # Prediction-market intel (Polymarket Gamma + Kalshi public)
        self.intel_last_batch_id: str | None = None
        self.intel_errors: list[str] = []
        self.intel_signal_count: int = 0
        self.intel_snapshot_count: int = 0
        self.intel_captured_at: str | None = None
        self.platform_mode: str = "autonomous"  # autonomous | trade_helper | dual
        self.paused_strategies: list[str] = []
        # Where cash/equity/loops were restored from on this boot
        self.runtime_state_source: str = "defaults"


class AutonomousWorker:
    def __init__(
        self,
        *,
        settings: PlatformSettings | None = None,
        ledger: Ledger | None = None,
        risk_engine: RiskEngine | None = None,
        adapter: VenueAdapter | None = None,
        adapters: dict[Venue, VenueAdapter] | None = None,
        strategies: list[Strategy] | None = None,
        state: WorkerState | None = None,
        alerts: AlertNotifier | None = None,
        agent_state_loader: AgentStateLoader | None = None,
        journal: TradingJournal | None = None,
        feeds: LiveMarketFeeds | None = None,
        intel: IntelEngine | None = None,
        trade_helper: TradeHelperEngine | None = None,
    ) -> None:
        self.settings = settings or PlatformSettings()
        self.ledger = ledger or Ledger(self.settings.database_url)
        self.agent_state_loader = agent_state_loader or self._build_agent_state_loader()
        self.agent_state: AgentStateSnapshot = self.agent_state_loader.load()
        self.journal = journal or self._build_journal()
        self.feeds = feeds if feeds is not None else self._build_feeds()
        self.intel = intel if intel is not None else self._build_intel()
        protected = load_protected_symbols_from_policy(self.settings.policy_path)
        risk_cfg = RiskConfig(
            live_enabled=self.settings.live_enabled,
            protected_symbols=protected,
        )
        policy = self.agent_state.policy
        self.risk = risk_engine or RiskEngine(
            risk_cfg,
            max_crypto_combined_pct=policy.max_crypto_combined_pct,
            max_tech_semi_overlap_pct=policy.max_tech_semi_overlap_pct,
        )
        self.adapters_by_venue: dict[Venue, VenueAdapter] = dict(adapters or {})
        self.adapter = adapter  # primary / default adapter (Phase 1 compat)
        self.strategies = strategies or []
        self.state = state or WorkerState()
        self.alerts = alerts or AlertNotifier(
            self.settings.alert_webhook_url or None,
        )
        self.trade_helper = trade_helper or TradeHelperEngine(
            risk=self.risk,
            feeds=self.feeds,
            intel=self.intel,
        )
        self._stop = asyncio.Event()
        # Serialize Risk → Ledger → Adapter so concurrent strategies cannot race
        # shared paper cash / SQLite unique keys.
        self._intent_lock = asyncio.Lock()
        self.state.mode = self.settings.execution_mode
        self.state.active_strategies = [s.id for s in self.strategies]
        self.state.platform_mode = "dual"
        self._sync_venue_state()
        self._sync_agent_state_view()

    def _build_agent_state_loader(self) -> AgentStateLoader:
        from pathlib import Path

        root = self.settings.agent_state_dir.strip()
        return AgentStateLoader(
            root=Path(root) if root else None,
            repo=self.settings.agent_state_repo.strip() or None,
            github_token=self.settings.github_token.strip() or None,
        )

    def _build_journal(self) -> TradingJournal:
        from trading_core.journal import resolve_trading_journal_path

        path = resolve_trading_journal_path(self.settings.trading_journal_path.strip() or None)
        return TradingJournal(path=path)

    def _build_feeds(self) -> LiveMarketFeeds:
        return LiveMarketFeeds(
            enabled=bool(self.settings.live_feeds_enabled),
            polygon_api_key=self.settings.polygon_api_key.strip() or None,
        )

    def _build_intel(self) -> IntelEngine:
        return IntelEngine(enabled=bool(self.settings.live_feeds_enabled))

    def _sync_venue_state(self) -> None:
        self.state.active_venues = [v.value for v in self.adapters_by_venue]
        self.state.venue_live_flags = {
            Venue.KALSHI.value: bool(self.settings.kalshi_allow_production),
            Venue.OKX_US.value: bool(
                self.settings.okx_allow_live or self.settings.live_enabled
            ),
            Venue.POLYMARKET_US.value: bool(self.settings.polymarket_us_allow_live),
            Venue.PUBLIC.value: bool(self.settings.public_allow_live),
        }
        self.state.live_feeds_enabled = bool(
            self.feeds.enabled if self.feeds is not None else False
        )

    def _sync_agent_state_view(self) -> None:
        snap = self.agent_state
        self.state.agent_state_loaded_from = snap.loaded_from
        self.state.agent_state_stale = snap.stale
        self.state.agent_state_warnings = list(snap.warnings)

    async def setup(self) -> None:
        await self.ledger.create_tables()
        active, reason = await self.ledger.get_kill_switch()
        self.risk._kill_switch_active = active
        self.state.kill_switch_active = active
        self.state.kill_switch_reason = reason

        # Refresh agent-state (local dir / GitHub / defaults)
        self.agent_state = self.agent_state_loader.load(force=True)
        self.risk.max_crypto_combined_pct = self.agent_state.policy.max_crypto_combined_pct
        self.risk.max_tech_semi_overlap_pct = (
            self.agent_state.policy.max_tech_semi_overlap_pct
        )
        self._sync_agent_state_view()
        for warning in self.agent_state.warnings:
            logger.info("agent-state: %s", warning)

        if not self.adapters_by_venue:
            self.adapters_by_venue = self._build_adapters()
        if self.adapter is None:
            self.adapter = (
                self.adapters_by_venue.get(Venue.PAPER)
                or next(iter(self.adapters_by_venue.values()), None)
            )

        if not self.strategies:
            self.strategies = self._build_strategies()
            self.state.active_strategies = [s.id for s in self.strategies]
        self._sync_venue_state()

        # Keep Trade Helper wired to the same risk/feeds/intel instances.
        self.trade_helper.risk = self.risk
        self.trade_helper.feeds = self.feeds
        self.trade_helper.intel = self.intel

        # Feed health must be non-empty on cold start (not_queried until first tick).
        if self.feeds is not None:
            self.state.feed_health = self.feeds.health_snapshot()
            self.state.live_feeds_enabled = self.feeds.enabled

        await self._hydrate_runtime_state()
        await self._hydrate_control_state()

    async def _hydrate_control_state(self) -> None:
        """Reload platform_mode, paused strategies, and kill switch from the ledger.

        Must run on every tick / status read so warm serverless instances pick up
        commander changes written by another instance.
        """
        ctrl = await self.ledger.get_control_state()
        mode = str(ctrl.get("platform_mode") or "dual").strip().lower()
        if mode not in ("autonomous", "trade_helper", "dual"):
            mode = "dual"
        self.state.platform_mode = mode
        self.state.paused_strategies = list(ctrl.get("paused_strategies") or [])

        # kill_switch_state is authoritative. Do not override from worker_state:
        # admin trips write the kill table first, then await audit/alerts before
        # mirroring into worker_state; a concurrent /status hydrate must not
        # clobber a fresh trip with a stale worker_state=False snapshot.
        active, reason = await self.ledger.get_kill_switch()
        self.risk._kill_switch_active = bool(active)
        self.state.kill_switch_active = bool(active)
        self.state.kill_switch_reason = reason if active else None

    async def _hydrate_runtime_state(self) -> None:
        """Restore cash/equity/loops/positions from ledger on cold serverless boot.

        Prefer ``worker_state`` singleton; fall back to ``equity_snapshots`` then
        derived cash from persisted positions; finally paper starting cash.
        """
        mode = self.settings.execution_mode
        starting = self.settings.starting_paper_equity_usd
        positions = await self.ledger.list_positions(mode)
        ws = await self.ledger.get_worker_state()
        snap = await self.ledger.get_latest_equity_snapshot(mode)

        cash = starting
        equity = starting
        peak = starting
        daily_pnl = Decimal(0)
        realized = Decimal(0)
        unrealized = Decimal(0)
        drawdown = Decimal(0)
        loops = 0
        source = "seed"

        if ws is not None:
            source = "worker_state"
            cash = Decimal(ws["cash_usd"])
            equity = Decimal(ws["equity_usd"])
            peak = Decimal(ws["peak_equity_usd"]) or equity
            realized = Decimal(ws["realized_pnl_usd"])
            unrealized = Decimal(ws["unrealized_pnl_usd"])
            drawdown = Decimal(ws["drawdown_pct"])
            loops = int(ws["loops_completed"])
            # Prefer worker_state kill-switch when present (also on kill_switch_state).
            self.state.kill_switch_active = bool(ws["kill_switch_active"])
            self.state.kill_switch_reason = ws.get("kill_switch_reason")
            self.risk._kill_switch_active = self.state.kill_switch_active
        elif snap is not None:
            source = "equity_snapshot"
            cash = Decimal(snap["cash_usd"])
            equity = Decimal(snap["equity_usd"])
            peak = Decimal(snap["peak_equity_usd"]) or equity
            daily_pnl = Decimal(snap["daily_pnl_usd"])
            if peak > 0:
                drawdown = max(
                    Decimal(0),
                    (peak - equity) / peak * Decimal(100),
                )
        elif positions:
            source = "positions"
            cash = await self.ledger.derive_paper_cash_from_positions(
                mode,
                starting_cash_usd=starting,
            )
            mv = sum(
                (
                    (p.market_value if p.market_value is not None else p.quantity * p.avg_cost)
                    for p in positions
                ),
                Decimal(0),
            )
            equity = cash + mv
            peak = max(equity, starting)
            unrealized = sum(
                (p.unrealized_pnl or Decimal(0) for p in positions),
                Decimal(0),
            )
        else:
            source = "seed"
            # Truly empty ledger: seed first equity snapshot for paper mode.
            if mode == ExecutionMode.PAPER:
                await self.ledger.record_equity_snapshot(
                    equity_usd=starting,
                    peak_equity_usd=starting,
                    cash_usd=starting,
                    daily_pnl_usd=Decimal(0),
                    mode=ExecutionMode.PAPER,
                )

        paper = self.adapters_by_venue.get(Venue.PAPER)
        if isinstance(paper, PaperAdapter):
            paper.hydrate(cash_usd=cash, positions=positions)
            equity = paper.equity()
            peak = max(peak, equity)

        self.state.cash_usd = cash
        self.state.equity_usd = equity
        self.state.peak_equity_usd = peak
        self.state.daily_pnl_usd = daily_pnl
        self.state.realized_pnl_usd = realized
        self.state.unrealized_pnl_usd = unrealized
        self.state.drawdown_pct = drawdown
        self.state.loops_completed = loops
        self.state.runtime_state_source = source

        # Ensure worker_state exists after hydration so subsequent cold boots work.
        await self._persist_worker_state()

    async def _persist_worker_state(self) -> None:
        """Write singleton worker_state for cold-start hydration."""
        await self.ledger.upsert_worker_state(
            cash_usd=self.state.cash_usd,
            equity_usd=self.state.equity_usd,
            realized_pnl_usd=self.state.realized_pnl_usd,
            unrealized_pnl_usd=self.state.unrealized_pnl_usd,
            peak_equity_usd=self.state.peak_equity_usd or self.state.equity_usd,
            drawdown_pct=self.state.drawdown_pct,
            loops_completed=self.state.loops_completed,
            kill_switch_active=self.state.kill_switch_active,
            kill_switch_reason=self.state.kill_switch_reason,
            mode=self.settings.execution_mode,
        )

    async def set_platform_mode(self, mode: str, *, reason: str = "") -> dict[str, Any]:
        """Switch autonomous / trade_helper / dual. Never enables live trading."""
        normalized = (mode or "").strip().lower()
        if normalized not in ("autonomous", "trade_helper", "dual"):
            raise ValueError("platform_mode must be autonomous|trade_helper|dual")
        ctrl = await self.ledger.upsert_control_state(platform_mode=normalized)
        self.state.platform_mode = normalized
        await self.ledger.record_admin_audit(
            action="platform_mode",
            reason=reason or f"set to {normalized}",
            detail={"platform_mode": normalized},
        )
        return ctrl

    async def pause_strategy(self, strategy_id: str, *, reason: str = "") -> dict[str, Any]:
        sid = (strategy_id or "").strip()
        if not sid:
            raise ValueError("strategy_id required")
        paused = set(self.state.paused_strategies)
        paused.add(sid)
        ctrl = await self.ledger.upsert_control_state(paused_strategies=sorted(paused))
        self.state.paused_strategies = list(ctrl["paused_strategies"])
        await self.ledger.record_admin_audit(
            action="strategy_pause",
            reason=reason or f"pause {sid}",
            detail={"strategy_id": sid},
        )
        return ctrl

    async def resume_strategy(self, strategy_id: str, *, reason: str = "") -> dict[str, Any]:
        sid = (strategy_id or "").strip()
        if not sid:
            raise ValueError("strategy_id required")
        paused = {s for s in self.state.paused_strategies if s != sid}
        ctrl = await self.ledger.upsert_control_state(paused_strategies=sorted(paused))
        self.state.paused_strategies = list(ctrl["paused_strategies"])
        await self.ledger.record_admin_audit(
            action="strategy_resume",
            reason=reason or f"resume {sid}",
            detail={"strategy_id": sid},
        )
        return ctrl

    async def retire_demo_positions(self, *, reason: str = "retire_demo") -> dict[str, Any]:
        """Zero leftover paper ``*-DEMO`` positions; keep fills/history."""
        if self.settings.execution_mode != ExecutionMode.PAPER:
            raise PermissionError("demo retirement only allowed in paper mode")
        result = await self.ledger.retire_demo_positions(
            self.settings.execution_mode,
            reason=reason,
        )
        # Re-hydrate paper adapter so in-memory inventory matches ledger.
        positions = await self.ledger.list_positions(self.settings.execution_mode)
        paper = self.adapters_by_venue.get(Venue.PAPER)
        if isinstance(paper, PaperAdapter):
            paper.hydrate(cash_usd=self.state.cash_usd, positions=positions)
            self.state.equity_usd = paper.equity()
            self.state.cash_usd = paper.cash
        await self.ledger.record_risk_event(
            "demo_positions_retired",
            f"{reason}: retired {result['retired_count']} demo position(s)",
            kill_switch=self.state.kill_switch_active,
        )
        await self.ledger.record_admin_audit(
            action="retire_demo_positions",
            reason=reason,
            detail=result,
        )
        await self._persist_worker_state()
        return result

    async def refresh_trade_helper(self, *, force: bool = False) -> list[Any]:
        """Generate Trade Helper setups; persist when live feeds are on."""
        setups = await self.trade_helper.generate(
            equity_usd=self.state.equity_usd or self.settings.starting_paper_equity_usd,
            force=force,
        )
        live_on = bool(
            self.feeds.enabled if self.feeds is not None else self.settings.live_feeds_enabled
        )
        if live_on and setups:
            await self.ledger.save_trade_setups(
                setups,
                batch_id=self.trade_helper.last_batch_id,
            )
        return setups

    def _build_adapters(self) -> dict[Venue, VenueAdapter]:
        mode = self.settings.execution_mode
        adapters: dict[Venue, VenueAdapter] = {}

        # Always keep a paper adapter for strategies that prefer it / fallbacks.
        # When LIVE_FEEDS_ENABLED, paper fills price off real public quotes.
        paper = PaperAdapter(
            starting_cash_usd=self.settings.starting_paper_equity_usd,
            feeds=self.feeds if self.feeds.enabled else None,
        )
        adapters[Venue.PAPER] = paper

        if mode == ExecutionMode.PAPER:
            return adapters

        if mode in (ExecutionMode.DEMO, ExecutionMode.LIVE):
            if os.getenv("KALSHI_API_KEY_ID") and (
                os.getenv("KALSHI_PRIVATE_KEY_PEM") or os.getenv("KALSHI_PRIVATE_KEY_PATH")
            ):
                try:
                    adapters[Venue.KALSHI] = KalshiAdapter(
                        allow_production=self.settings.kalshi_allow_production,
                        mode=ExecutionMode.DEMO
                        if mode == ExecutionMode.DEMO
                        else ExecutionMode.LIVE,
                    )
                except AdapterError as exc:
                    logger.warning("Kalshi adapter unavailable: %s", exc)

            if os.getenv("OKX_API_KEY") or os.getenv("OKX_US_API_KEY"):
                try:
                    adapters[Venue.OKX_US] = OKXUSAdapter(
                        allow_live=self.settings.okx_allow_live or self.settings.live_enabled,
                        simulated=(mode != ExecutionMode.LIVE),
                        mode=mode,
                    )
                except AdapterError as exc:
                    logger.warning("OKX adapter unavailable: %s", exc)

            if os.getenv("POLYMARKET_US_KEY_ID") or os.getenv("POLYMARKET_US_API_KEY"):
                try:
                    adapters[Venue.POLYMARKET_US] = PolymarketUSAdapter(
                        allow_live=self.settings.polymarket_us_allow_live,
                        mode=mode,
                        dry_run=(mode != ExecutionMode.LIVE or not self.settings.polymarket_us_allow_live),
                    )
                except AdapterError as exc:
                    logger.warning("Polymarket US adapter unavailable: %s", exc)

            if os.getenv("PUBLIC_API_TOKEN") or os.getenv("PUBLIC_API_SECRET_KEY"):
                try:
                    adapters[Venue.PUBLIC] = PublicAdapter(
                        allow_live=self.settings.public_allow_live or self.settings.live_enabled,
                        mode=mode,
                        policy_path=self.settings.policy_path,
                    )
                except AdapterError as exc:
                    logger.warning("Public.com adapter unavailable: %s", exc)

        if mode == ExecutionMode.LIVE and not self.settings.live_enabled:
            logger.error("LIVE mode requested but live_enabled=false; paper-only adapters")
            return {Venue.PAPER: paper}

        if len(adapters) == 1:
            logger.warning(
                "%s mode without venue credentials; using PaperAdapter only",
                mode.value,
            )
        return adapters

    def _build_strategies(self) -> list[Strategy]:
        mode = self.settings.execution_mode
        ids = self.settings.resolved_strategy_ids()
        built: list[Strategy] = []
        for sid in ids:
            key = sid.strip().lower()
            if key in ("stage0_demo", "demo"):
                built.append(
                    Stage0DemoStrategy(
                        mode=mode,
                        symbol=os.getenv("STAGE0_SYMBOL"),
                    )
                )
            elif key in ("stage0_kalshi", "kalshi"):
                built.append(Stage0KalshiStrategy(mode=mode))
            elif key in ("stage0_okx_crypto", "okx_crypto", "okx"):
                built.append(Stage0OkxCryptoStrategy(mode=mode))
            elif key in ("stage0_polymarket_us", "polymarket_us", "polymarket"):
                kalshi = self.adapters_by_venue.get(Venue.KALSHI)
                # In paper mode, reuse PaperAdapter as the optional cross-venue peer.
                if kalshi is None and mode == ExecutionMode.PAPER:
                    kalshi = self.adapters_by_venue.get(Venue.PAPER)
                built.append(
                    Stage0PolymarketUSStrategy(
                        mode=mode,
                        kalshi_adapter=kalshi,
                    )
                )
            elif key in ("stage0_public_rebalance", "public_rebalance", "public"):
                strategy = Stage0PublicRebalanceStrategy(
                    mode=mode,
                    protected_symbols=load_protected_symbols_from_policy(
                        self.settings.policy_path
                    ),
                )
                batch = self._load_json_path(self.settings.public_bridge_batch_path)
                if batch is not None:
                    strategy.set_bridge_batch(batch)
                signals = self._load_json_path(self.settings.public_intelligence_signals_path)
                if isinstance(signals, list):
                    strategy.set_intelligence_signals(signals)
                elif isinstance(signals, dict) and "signals" in signals:
                    strategy.set_intelligence_signals(list(signals.get("signals") or []))
                built.append(strategy)
            else:
                logger.warning("unknown strategy id %s — skipped", sid)
        return built or [Stage0DemoStrategy(mode=mode)]

    @staticmethod
    def _load_json_path(path: str) -> Any | None:
        if not path:
            return None
        import json
        from pathlib import Path

        p = Path(path)
        if not p.is_file():
            logger.warning("bridge input path not found: %s", path)
            return None
        try:
            return json.loads(p.read_text())
        except Exception as exc:
            logger.warning("failed to load bridge JSON %s: %s", path, exc)
            return None

    def _adapter_for(self, intent: OrderIntent) -> VenueAdapter:
        adapter = self.adapters_by_venue.get(intent.venue)
        if adapter is not None:
            return adapter
        # Paper strategies often target Venue.PAPER even in demo
        if Venue.PAPER in self.adapters_by_venue:
            return self.adapters_by_venue[Venue.PAPER]
        if self.adapter is not None:
            return self.adapter
        raise AdapterError(f"no adapter registered for venue {intent.venue}")

    def _quote_adapter_for(self, strategy: Strategy) -> VenueAdapter:
        """Pick the best venue adapter for a strategy's on_tick quotes."""
        sid = strategy.id.lower()
        if "kalshi" in sid and Venue.KALSHI in self.adapters_by_venue:
            return self.adapters_by_venue[Venue.KALSHI]
        if "okx" in sid and Venue.OKX_US in self.adapters_by_venue:
            return self.adapters_by_venue[Venue.OKX_US]
        if "polymarket" in sid and Venue.POLYMARKET_US in self.adapters_by_venue:
            return self.adapters_by_venue[Venue.POLYMARKET_US]
        if "public" in sid and Venue.PUBLIC in self.adapters_by_venue:
            return self.adapters_by_venue[Venue.PUBLIC]
        if self.adapter is not None:
            return self.adapter
        return next(iter(self.adapters_by_venue.values()))

    def request_stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        await self.setup()
        self.state.running = True
        logger.info(
            "worker started mode=%s strategies=%s venues=%s interval=%ss",
            self.settings.execution_mode.value,
            self.state.active_strategies,
            [v.value for v in self.adapters_by_venue],
            self.settings.loop_interval_seconds,
        )
        try:
            while not self._stop.is_set():
                try:
                    await self.run_once()
                    self.state.loops_completed += 1
                    self.state.last_error = None
                    await self._persist_worker_state()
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
            for adapter in self.adapters_by_venue.values():
                with suppress(Exception):
                    await adapter.aclose()
            with suppress(Exception):
                await self.alerts.aclose()
            if self.intel is not None:
                with suppress(Exception):
                    await self.intel.aclose()
            await self.ledger.dispose()
            logger.info("worker stopped after %s loops", self.state.loops_completed)

    async def refresh_intel(self) -> IntelRefreshResult | None:
        """Refresh Polymarket + Kalshi intel when live feeds are enabled."""
        if self.intel is None or not self.intel.enabled:
            return None
        previous = await self.ledger.get_latest_intel_yes_prices()

        async def _persist(batch_id: str, records: list[Any]) -> None:
            await self.ledger.save_intel_snapshots(batch_id, records)

        result = await self.intel.refresh(
            previous_yes_prices=previous,
            persist=_persist,
        )
        self._apply_intel_to_strategies(result)
        self.state.intel_last_batch_id = result.batch_id
        self.state.intel_errors = list(result.errors)
        self.state.intel_signal_count = len(result.signals)
        self.state.intel_snapshot_count = len(result.snapshots)
        self.state.intel_captured_at = result.captured_at.isoformat()
        return result

    def _apply_intel_to_strategies(self, result: IntelRefreshResult) -> None:
        pm_syms = result.liquid_symbols("polymarket", limit=5)
        kx_syms = result.liquid_symbols("kalshi", limit=5)
        for strategy in self.strategies:
            if isinstance(strategy, Stage0PolymarketUSStrategy):
                strategy.apply_live_intel(pm_syms)
            elif isinstance(strategy, Stage0KalshiStrategy):
                strategy.apply_live_intel(kx_syms)
        # Seed paper quotes so live slugs/tickers resolve without network on fill path.
        paper = self.adapters_by_venue.get(Venue.PAPER)
        if isinstance(paper, PaperAdapter):
            from trading_core.models import AssetClass, VenueQuote

            from trading_worker.intel import MAX_SYMBOL_LEN, is_tradable_binary_price

            for row in result.snapshots:
                sym = row.symbol_or_slug
                if not sym or len(sym) > MAX_SYMBOL_LEN:
                    continue
                yes = row.yes_price
                # Skip extreme tails — VenueQuote rejects prices outside [$0.01, $0.99].
                if not is_tradable_binary_price(yes):
                    continue
                half = min(row.spread / 2, Decimal("0.05"))
                yb = max(yes - half, Decimal("0.01"))
                ya = min(yes + half, Decimal("0.99"))
                # Keep last inside the tradable band for validation.
                last = min(max(yes, Decimal("0.01")), Decimal("0.99"))
                paper.set_quote(
                    VenueQuote(
                        venue=Venue.PAPER,
                        symbol=sym,
                        asset_class=AssetClass.BINARY_EVENT,
                        bid=yb,
                        ask=ya,
                        last=last,
                        yes_bid=yb,
                        yes_ask=ya,
                        no_bid=max(Decimal("1") - ya, Decimal("0.01")),
                        no_ask=min(Decimal("1") - yb, Decimal("0.99")),
                        fee_bps=Decimal("7") if row.venue == "kalshi" else Decimal("0"),
                        volume_24h=row.volume_24h,
                        settlement_source=f"intel_{row.venue}",
                        raw={"intel": True, "venue": row.venue, "market_id": row.market_id},
                    )
                )

    async def run_once(self) -> dict[str, Any]:
        # Cross-instance commander sync: always re-read Neon controls before dispatch.
        await self._hydrate_control_state()

        mode = self.settings.execution_mode
        portfolio = await self._portfolio_view()
        self.state.equity_usd = portfolio.equity_usd
        self.state.daily_pnl_usd = portfolio.daily_pnl_usd
        peak = portfolio.peak_equity_usd or portfolio.equity_usd
        if peak > 0:
            self.state.drawdown_pct = max(
                Decimal(0),
                (peak - portfolio.equity_usd) / peak * Decimal(100),
            )

        summary: dict[str, Any] = {
            "proposed": 0,
            "approved": 0,
            "rejected": 0,
            "fills": 0,
            "strategy_errors": {},
            "intel": None,
        }

        # Prediction-market intel refresh (never crashes the tick).
        if self.feeds is not None and self.feeds.enabled:
            try:
                intel_result = await self.refresh_intel()
                if intel_result is not None:
                    summary["intel"] = {
                        "batch_id": intel_result.batch_id,
                        "snapshots": len(intel_result.snapshots),
                        "signals": len(intel_result.signals),
                        "errors": list(intel_result.errors),
                    }
            except Exception as exc:  # noqa: BLE001 — isolate intel from strategies
                logger.warning("intel refresh failed: %s", exc)
                self.state.intel_errors = [str(exc)]
                summary["intel"] = {"errors": [str(exc)]}

            # Trade Helper setups (decision-support; never places orders).
            try:
                setups = await self.refresh_trade_helper(force=False)
                summary["trade_helper"] = {
                    "count": len(setups),
                    "batch_id": self.trade_helper.last_batch_id,
                    "errors": list(self.trade_helper.last_errors),
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("trade helper refresh failed: %s", exc)
                summary["trade_helper"] = {"errors": [str(exc)]}

        # Platform mode: autonomous runs strategies; trade_helper skips them;
        # dual runs both (helper already refreshed above when feeds on).
        paused = {s.strip() for s in self.state.paused_strategies if s and s.strip()}
        run_strategies = list(self.strategies)
        if self.state.platform_mode == "trade_helper":
            run_strategies = []
            summary["platform_mode_note"] = "trade_helper: autonomous strategies skipped"
        elif paused:
            run_strategies = [s for s in self.strategies if s.id not in paused]
            summary["paused_strategies"] = sorted(paused)

        # Run strategies concurrently; isolate failures per strategy.
        async def _run_strategy(strategy: Strategy) -> dict[str, Any]:
            run_id = await self.ledger.start_strategy_run(strategy.id, mode)
            stats = await self.ledger.get_strategy_stats(strategy.id)
            adapter = self._quote_adapter_for(strategy)
            try:
                intents = await strategy.on_tick(adapter=adapter, portfolio=portfolio)
            except Exception as exc:
                msg = str(exc)
                self.state.strategy_errors[strategy.id] = msg
                await self.ledger.finish_strategy_run(
                    run_id,
                    status="error",
                    notes=msg[:500],
                )
                logger.exception("strategy %s failed", strategy.id)
                return {
                    "strategy_id": strategy.id,
                    "error": msg,
                    "proposed": 0,
                    "approved": 0,
                    "rejected": 0,
                    "fills": 0,
                }

            self.state.strategy_errors.pop(strategy.id, None)
            approved = rejected = fills = 0
            for intent in intents:
                async with self._intent_lock:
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
            await self._maybe_alert_graduation(strategy.id, stats)
            return {
                "strategy_id": strategy.id,
                "proposed": len(intents),
                "approved": approved,
                "rejected": rejected,
                "fills": fills,
            }

        results = await asyncio.gather(
            *[_run_strategy(s) for s in run_strategies],
            return_exceptions=False,
        )
        for result in results:
            if result.get("error"):
                summary["strategy_errors"][result["strategy_id"]] = result["error"]
            summary["proposed"] += int(result.get("proposed") or 0)
            summary["approved"] += int(result.get("approved") or 0)
            summary["rejected"] += int(result.get("rejected") or 0)
            summary["fills"] += int(result.get("fills") or 0)

        await self._check_adapter_errors()
        await self._snapshot_equity()
        # Refresh Phase 4 dashboard fields
        if self.feeds is not None:
            self.state.feed_health = self.feeds.health_snapshot()
            self.state.live_feeds_enabled = self.feeds.enabled
        portfolio = await self._portfolio_view()
        self.state.overlap_exposure = {
            k: (str(v) if isinstance(v, Decimal) else v)
            for k, v in self.risk.overlap_summary(portfolio).items()
        }
        await self._persist_worker_state()
        return summary

    async def _maybe_alert_graduation(self, strategy_id: str, prior_stats: StrategyStats) -> None:
        cfg = self.risk.config
        stats = await self.ledger.get_strategy_stats(strategy_id)
        ready = (
            stats.trade_count >= cfg.graduation_min_trades
            and stats.net_expectancy_usd >= cfg.graduation_min_expectancy_usd
            and stats.max_drawdown_pct <= cfg.graduation_max_drawdown_pct
        )
        if ready and strategy_id not in self.state.graduation_alerted:
            self.state.graduation_alerted.add(strategy_id)
            await self.alerts.graduation(
                strategy_id,
                trade_count=stats.trade_count,
                net_expectancy_usd=str(stats.net_expectancy_usd),
            )
        _ = prior_stats

    async def _check_adapter_errors(self) -> None:
        threshold = self.settings.adapter_error_alert_threshold
        for venue, adapter in self.adapters_by_venue.items():
            streak = getattr(adapter, "error_streak", 0)
            if isinstance(streak, int) and streak >= threshold:
                await self.alerts.adapter_errors(venue.value, streak)

    async def _process_intent(
        self,
        intent: OrderIntent,
        portfolio: SimplePortfolio,
        stats: StrategyStats,
    ) -> str:
        await self.ledger.save_order_intent(intent)

        adapter = self._adapter_for(intent)
        quote_fee = None
        with suppress(Exception):
            q = await adapter.get_quote(intent.symbol)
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
            await self.alerts.circuit_breaker("; ".join(verdict.reasons))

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
            with suppress(Exception):
                self.journal.record_decision(
                    instrument=intent.symbol,
                    thesis=intent.rationale or intent.strategy_id,
                    rationale="; ".join(verdict.reasons),
                    venue=intent.venue.value,
                    strategy_id=intent.strategy_id,
                    approved=False,
                    as_of=self.agent_state.as_of_raw,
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
        with suppress(Exception):
            self.journal.record_decision(
                instrument=intent.symbol,
                thesis=intent.rationale or intent.strategy_id,
                rationale="; ".join(verdict.reasons) or "risk approved",
                venue=intent.venue.value,
                strategy_id=intent.strategy_id,
                approved=True,
                as_of=self.agent_state.as_of_raw,
            )

        pre = await adapter.preflight_order(sized)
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
            result = await adapter.place_order(preflighted)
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
            if isinstance(adapter, PaperAdapter):
                for pos in await adapter.get_positions():
                    await self.ledger.upsert_position(pos)
            with suppress(Exception):
                data_status = (
                    "live"
                    if self.feeds is not None and self.feeds.enabled
                    else "hypothetical"
                )
                self.journal.record_fill(
                    instrument=result.symbol,
                    venue=result.venue.value,
                    side=result.side.value,
                    quantity=result.quantity,
                    price=result.price,
                    fee_usd=result.fee_usd,
                    order_id=result.order_id,
                    fill_id=result.id,
                    strategy_id=intent.strategy_id,
                    data_status=data_status,  # type: ignore[arg-type]
                )
            return "fill"

        submitted = result if result.state == OrderState.SUBMITTED else result.transition(
            OrderState.SUBMITTED
        )
        await self.ledger.save_order_intent(submitted)
        return "approved"

    async def _collect_exposures(self) -> list[SymbolExposure]:
        """Cross-venue marked notionals for overlap guards + agent-state holdings."""
        exposures: list[SymbolExposure] = []
        for venue, adapter in self.adapters_by_venue.items():
            try:
                for pos in await adapter.get_positions():
                    mv = pos.market_value
                    if mv is None:
                        mv = pos.quantity * pos.avg_cost
                    exposures.append(
                        SymbolExposure(
                            symbol=pos.symbol,
                            notional_usd=abs(mv),
                            venue=venue.value,
                        )
                    )
            except Exception:
                continue
        for holding in self.agent_state.positions:
            mv = holding.market_value
            if mv is None:
                continue
            exposures.append(
                SymbolExposure(
                    symbol=holding.symbol,
                    notional_usd=abs(mv),
                    venue=holding.venue or holding.account or "agent-state",
                )
            )
        return exposures

    async def _portfolio_view(self) -> SimplePortfolio:
        fallback = self.settings.starting_paper_equity_usd
        portfolio = await self.ledger.get_portfolio(
            self.settings.execution_mode,
            fallback_equity=fallback,
        )
        exposures = await self._collect_exposures()
        paper = self.adapters_by_venue.get(Venue.PAPER)
        if isinstance(paper, PaperAdapter) and self.settings.execution_mode == ExecutionMode.PAPER:
            equity = paper.equity()
            peak = max(portfolio.peak_equity_usd, equity)
            return SimplePortfolio(
                equity_usd=equity,
                peak_equity_usd=peak,
                daily_pnl_usd=portfolio.daily_pnl_usd,
                open_symbols=portfolio.open_symbols,
                closed_trade_count=portfolio.closed_trade_count,
                net_expectancy_usd=portfolio.net_expectancy_usd,
                realized_max_drawdown_pct=portfolio.realized_max_drawdown_pct,
                exposures=exposures,
            )
        portfolio.exposures = exposures
        return portfolio

    async def _snapshot_equity(self) -> None:
        portfolio = await self._portfolio_view()
        paper = self.adapters_by_venue.get(Venue.PAPER)
        cash = (
            paper.cash
            if isinstance(paper, PaperAdapter)
            else portfolio.equity_usd
        )
        unrealized = Decimal(0)
        if isinstance(paper, PaperAdapter):
            for pos in await paper.get_positions():
                mv = pos.market_value
                if mv is None:
                    mv = pos.quantity * pos.avg_cost
                unrealized += mv - (pos.quantity * pos.avg_cost)
        peak = max(portfolio.peak_equity_usd, portfolio.equity_usd)
        starting = self.settings.starting_paper_equity_usd
        realized = portfolio.equity_usd - unrealized - starting
        drawdown = Decimal(0)
        if peak > 0:
            drawdown = max(
                Decimal(0),
                (peak - portfolio.equity_usd) / peak * Decimal(100),
            )
        await self.ledger.record_equity_snapshot(
            equity_usd=portfolio.equity_usd,
            peak_equity_usd=peak,
            cash_usd=cash,
            daily_pnl_usd=portfolio.daily_pnl_usd,
            mode=self.settings.execution_mode,
        )
        self.state.equity_usd = portfolio.equity_usd
        self.state.cash_usd = cash
        self.state.daily_pnl_usd = portfolio.daily_pnl_usd
        self.state.peak_equity_usd = peak
        self.state.unrealized_pnl_usd = unrealized
        self.state.realized_pnl_usd = realized
        self.state.drawdown_pct = drawdown
        self.state.kill_switch_active = self.risk.kill_switch_active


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
