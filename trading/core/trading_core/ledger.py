"""Canonical SQLAlchemy ledger — SQLite locally, Postgres in the cloud."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    select,
    text,
    update,
)
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import NullPool

from trading_core.models import (
    AssetClass,
    ExecutionMode,
    Fill,
    OrderIntent,
    OrderSide,
    OrderState,
    Position,
    Venue,
)
from trading_core.risk import SimplePortfolio, StrategyStats

DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///./data/trading_core.db"
SUPPORTED_POSTGRES_ASYNC_DRIVERS = {"postgresql+asyncpg", "postgresql+psycopg"}


def normalize_database_url(raw: str) -> str:
    """Normalize provider URLs (Neon / Railway / Render) to async SQLAlchemy drivers.

    - ``postgres://`` → ``postgresql://``
    - sync Postgres → ``postgresql+asyncpg://``
    - ensure ``sslmode=require`` for remote Postgres (Neon serverless TLS)
    """
    if raw.startswith("postgres://"):
        raw = raw.replace("postgres://", "postgresql://", 1)
    if raw.startswith("postgresql://") and "+asyncpg" not in raw and "+psycopg" not in raw:
        raw = raw.replace("postgresql://", "postgresql+asyncpg://", 1)
    if raw.startswith("postgresql+psycopg2://"):
        raw = raw.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
    if raw.startswith("postgresql+") or raw.startswith("postgresql://"):
        # Neon and most cloud Postgres require TLS; keep an explicit sslmode.
        if "sslmode=" not in raw and "ssl=" not in raw:
            sep = "&" if "?" in raw else "?"
            raw = f"{raw}{sep}sslmode=require"
    return raw


def _use_null_pool() -> bool:
    """Prefer NullPool on Vercel / explicit serverless to avoid leaked connections."""
    flag = (os.getenv("SQLALCHEMY_NULL_POOL") or "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    if flag in ("0", "false", "no"):
        return False
    return bool(os.getenv("VERCEL"))


def _prepare_asyncpg_connect(nurl: URL) -> tuple[URL, dict[str, object]]:
    """Strip libpq-only query params; return cleaned URL and asyncpg connect_args.

    ``asyncpg.connect()`` rejects ``sslmode``, ``ssl``, ``channel_binding``, and
    ``gssencmode`` as keyword arguments. Preserve TLS via ``connect_args["ssl"]``.
    """
    query = dict(nurl.query)
    wants_ssl = False
    for key in ("sslmode", "ssl"):
        if key in query:
            val = str(query.pop(key)).lower()
            wants_ssl = wants_ssl or val not in ("disable", "false", "0", "prefer")
    # Neon pooled URLs append these; asyncpg does not accept them.
    query.pop("channel_binding", None)
    query.pop("gssencmode", None)
    if "neon.tech" in (nurl.host or "") or os.getenv("VERCEL"):
        wants_ssl = True
    clean = nurl.set(query=query)
    connect_args: dict[str, object] = {}
    if wants_ssl:
        connect_args["ssl"] = True
    return clean, connect_args


class Base(DeclarativeBase):
    pass


class OrderIntentRow(Base):
    __tablename__ = "order_intents"
    __table_args__ = (Index("ix_order_intents_strategy_state", "strategy_id", "state"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(String(128), nullable=False)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(256), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    expected_edge_pct: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str | None] = mapped_column(String(8), nullable=True)
    expiry: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notional_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    equity_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False, default="")
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    venue_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class FillRow(Base):
    __tablename__ = "fills"
    __table_args__ = (Index("ix_fills_order_id", "order_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(36), nullable=False)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(256), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    fee_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False, default=0)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    venue_fill_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class PositionRow(Base):
    __tablename__ = "positions"
    __table_args__ = (
        UniqueConstraint("venue", "symbol", "mode", "outcome", name="uq_positions_venue_symbol"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(256), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    avg_cost: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    market_value: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    unrealized_pnl: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(8), nullable=True)
    expiry: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class EquitySnapshotRow(Base):
    __tablename__ = "equity_snapshots"
    __table_args__ = (Index("ix_equity_snapshots_ts", "captured_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    equity_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    peak_equity_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    cash_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False, default=0)
    daily_pnl_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False, default=0)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RiskEventRow(Base):
    __tablename__ = "risk_events"
    __table_args__ = (Index("ix_risk_events_ts", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    kill_switch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class StrategyRunRow(Base):
    __tablename__ = "strategy_runs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    intents_proposed: Mapped[int] = mapped_column(nullable=False, default=0)
    intents_approved: Mapped[int] = mapped_column(nullable=False, default=0)
    intents_rejected: Mapped[int] = mapped_column(nullable=False, default=0)
    fills_count: Mapped[int] = mapped_column(nullable=False, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class KillSwitchStateRow(Base):
    """Singleton row persisting kill-switch across restarts."""

    __tablename__ = "kill_switch_state"

    id: Mapped[int] = mapped_column(primary_key=True)  # always 1
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    tripped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkerStateRow(Base):
    """Singleton runtime/account state hydrated across cold serverless boots."""

    __tablename__ = "worker_state"

    id: Mapped[int] = mapped_column(primary_key=True)  # always 1
    cash_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False, default=0)
    equity_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False, default=0)
    realized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric(24, 10), nullable=False, default=0
    )
    unrealized_pnl_usd: Mapped[Decimal] = mapped_column(
        Numeric(24, 10), nullable=False, default=0
    )
    peak_equity_usd: Mapped[Decimal] = mapped_column(
        Numeric(24, 10), nullable=False, default=0
    )
    drawdown_pct: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, default=0)
    loops_completed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    kill_switch_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="paper")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ControlStateRow(Base):
    """Singleton platform control: mode + paused strategies (survives cold boots)."""

    __tablename__ = "control_state"

    id: Mapped[int] = mapped_column(primary_key=True)  # always 1
    platform_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="dual")
    paused_strategies_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AdminAuditRow(Base):
    """Immutable audit trail for authenticated commander / admin actions."""

    __tablename__ = "admin_audit_log"
    __table_args__ = (Index("ix_admin_audit_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False, default="admin")
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TradeSetupRow(Base):
    """Persisted Trade Helper setups (decision-support only — never auto-executed)."""

    __tablename__ = "trade_setups"
    __table_args__ = (
        Index("ix_trade_setups_created_at", "created_at"),
        Index("ix_trade_setups_batch", "batch_id"),
    )

    setup_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(256), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    thesis: Mapped[str] = mapped_column(Text, nullable=False, default="")
    entry: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    target_exit: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    stop_loss: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    position_size_usd: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    risk_reward_ratio: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    confidence: Mapped[Decimal] = mapped_column(Numeric(8, 6), nullable=False)
    catalysts_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    risk_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IntelSnapshotRow(Base):
    """Polymarket / Kalshi intel snapshots (SQLite + Neon Postgres compatible)."""

    __tablename__ = "intel_snapshots"
    __table_args__ = (
        Index("ix_intel_snapshots_captured_at", "captured_at"),
        Index("ix_intel_snapshots_venue_market", "venue", "market_id"),
        Index("ix_intel_snapshots_batch", "batch_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(String(36), nullable=False)
    venue: Mapped[str] = mapped_column(String(32), nullable=False)
    market_id: Mapped[str] = mapped_column(String(256), nullable=False)
    slug: Mapped[str | None] = mapped_column(String(256), nullable=True)
    ticker: Mapped[str | None] = mapped_column(String(128), nullable=True)
    question: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    yes_price: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    no_price: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    spread: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False, default=0)
    volume_24h: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    liquidity: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    delta_prob: Mapped[Decimal | None] = mapped_column(Numeric(24, 10), nullable=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# Columns that must accept Polymarket/Kalshi market identifiers (65–150+ chars).
_SYMBOL_WIDEN_TARGETS: tuple[tuple[str, str], ...] = (
    ("trade_setups", "symbol"),
    ("order_intents", "symbol"),
    ("fills", "symbol"),
    ("positions", "symbol"),
    ("intel_snapshots", "market_id"),
)


async def _widen_symbol_columns_postgres(conn: Any) -> None:
    """Idempotent VARCHAR(256) widen for existing Neon/Postgres deployments."""
    for table, column in _SYMBOL_WIDEN_TARGETS:
        # Identifiers come from the hardcoded allow-list above — not user input.
        await conn.execute(
            text(
                f"""
                DO $$
                BEGIN
                  IF EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = '{table}'
                      AND column_name = '{column}'
                      AND data_type IN ('character varying', 'varchar')
                      AND character_maximum_length IS NOT NULL
                      AND character_maximum_length < 256
                  ) THEN
                    ALTER TABLE {table} ALTER COLUMN {column} TYPE VARCHAR(256);
                  END IF;
                EXCEPTION
                  WHEN undefined_table THEN NULL;
                  WHEN undefined_column THEN NULL;
                  WHEN others THEN NULL;
                END $$;
                """
            )
        )


def _json_dumps(data: dict[str, Any] | None) -> str | None:
    if not data:
        return None
    import json

    return json.dumps(data, default=str)


def _json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    import json

    return json.loads(raw)


class Ledger:
    """Async persistence for orders, fills, positions, equity, and risk events."""

    def __init__(self, database_url: str | None = None) -> None:
        raw = normalize_database_url(database_url or os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL))
        self.database_url = raw
        self._engine = self._build_engine(raw)
        self._session_factory = async_sessionmaker(
            self._engine, expire_on_commit=False, class_=AsyncSession
        )

    @staticmethod
    def _build_engine(raw: str) -> AsyncEngine:
        url = make_url(raw)
        engine_kwargs: dict[str, object] = {
            "future": True,
            "echo": os.getenv("SQL_ECHO", "false").lower() == "true",
        }
        if url.drivername.startswith("sqlite"):
            if url.database and url.database not in (":memory:", ""):
                Path(url.database).parent.mkdir(parents=True, exist_ok=True)
            engine_kwargs["connect_args"] = {"check_same_thread": False}
            engine = create_async_engine(raw, **engine_kwargs)

            @event.listens_for(engine.sync_engine, "connect")
            def _enable_sqlite_fk(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            return engine

        if url.drivername.startswith("postgresql"):
            normalized = normalize_database_url(raw)
            nurl = make_url(normalized)
            if nurl.drivername not in SUPPORTED_POSTGRES_ASYNC_DRIVERS:
                raise ValueError(
                    f"PostgreSQL DATABASE_URL must use an async driver; got {nurl.drivername}"
                )
            # Drop libpq-only query params for asyncpg (it wants connect_args["ssl"]).
            # Neon pooler URLs include channel_binding=require, which asyncpg.connect rejects.
            clean, connect_args = _prepare_asyncpg_connect(nurl)
            if connect_args:
                engine_kwargs["connect_args"] = connect_args
            if _use_null_pool():
                engine_kwargs["poolclass"] = NullPool
            else:
                engine_kwargs["pool_pre_ping"] = True
            return create_async_engine(clean, **engine_kwargs)

        raise ValueError(f"Unsupported database URL driver: {url.drivername}")

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    def session(self) -> AsyncSession:
        return self._session_factory()

    async def create_tables(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # Existing Neon DBs may still have VARCHAR(64) from earlier deploys;
            # widen idempotently so Polymarket slugs (65–150+ chars) persist.
            if conn.dialect.name == "postgresql":
                await _widen_symbol_columns_postgres(conn)
        async with self._session_factory() as session:
            existing = await session.get(KillSwitchStateRow, 1)
            if existing is None:
                session.add(KillSwitchStateRow(id=1, active=False))
            control = await session.get(ControlStateRow, 1)
            if control is None:
                session.add(
                    ControlStateRow(
                        id=1,
                        platform_mode="dual",
                        paused_strategies_json="[]",
                        updated_at=datetime.now(UTC),
                    )
                )
            await session.commit()

    async def dispose(self) -> None:
        await self._engine.dispose()

    async def save_order_intent(self, intent: OrderIntent) -> None:
        async with self._session_factory() as session:
            row = OrderIntentRow(
                id=intent.id,
                strategy_id=intent.strategy_id,
                venue=intent.venue.value,
                symbol=intent.symbol,
                asset_class=intent.asset_class.value,
                side=intent.side.value,
                quantity=intent.quantity,
                limit_price=intent.limit_price,
                expected_edge_pct=intent.expected_edge_pct,
                mode=intent.mode.value,
                state=intent.state.value,
                outcome=intent.outcome.value if intent.outcome else None,
                expiry=intent.expiry,
                notional_usd=intent.notional_usd,
                equity_usd=intent.equity_usd,
                rationale=intent.rationale,
                metadata_json=_json_dumps(intent.metadata),
                venue_order_id=intent.venue_order_id,
                reject_reason=intent.reject_reason,
                created_at=intent.created_at,
                updated_at=intent.updated_at,
            )
            await session.merge(row)
            await session.commit()

    async def update_order_state(
        self,
        order_id: str,
        state: OrderState,
        *,
        venue_order_id: str | None = None,
        reject_reason: str | None = None,
        quantity: Decimal | None = None,
        notional_usd: Decimal | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "state": state.value,
            "updated_at": datetime.now(UTC),
        }
        if venue_order_id is not None:
            values["venue_order_id"] = venue_order_id
        if reject_reason is not None:
            values["reject_reason"] = reject_reason
        if quantity is not None:
            values["quantity"] = quantity
        if notional_usd is not None:
            values["notional_usd"] = notional_usd
        async with self._session_factory() as session:
            await session.execute(
                update(OrderIntentRow).where(OrderIntentRow.id == order_id).values(**values)
            )
            await session.commit()

    async def save_fill(self, fill: Fill) -> None:
        async with self._session_factory() as session:
            session.add(
                FillRow(
                    id=fill.id,
                    order_id=fill.order_id,
                    venue=fill.venue.value,
                    symbol=fill.symbol,
                    side=fill.side.value,
                    quantity=fill.quantity,
                    price=fill.price,
                    fee_usd=fill.fee_usd,
                    mode=fill.mode.value,
                    filled_at=fill.filled_at,
                    venue_fill_id=fill.venue_fill_id,
                    metadata_json=_json_dumps(fill.metadata),
                )
            )
            await session.commit()

    async def upsert_position(self, position: Position) -> None:
        async with self._session_factory() as session:
            outcome = position.outcome.value if position.outcome else None
            stmt = select(PositionRow).where(
                PositionRow.venue == position.venue.value,
                PositionRow.symbol == position.symbol,
                PositionRow.mode == position.mode.value,
            )
            if outcome is None:
                stmt = stmt.where(PositionRow.outcome.is_(None))
            else:
                stmt = stmt.where(PositionRow.outcome == outcome)
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing is None:
                session.add(
                    PositionRow(
                        venue=position.venue.value,
                        symbol=position.symbol,
                        asset_class=position.asset_class.value,
                        quantity=position.quantity,
                        avg_cost=position.avg_cost,
                        market_value=position.market_value,
                        unrealized_pnl=position.unrealized_pnl,
                        outcome=outcome,
                        expiry=position.expiry,
                        mode=position.mode.value,
                        updated_at=position.updated_at,
                        metadata_json=_json_dumps(position.metadata),
                    )
                )
            else:
                existing.quantity = position.quantity
                existing.avg_cost = position.avg_cost
                existing.market_value = position.market_value
                existing.unrealized_pnl = position.unrealized_pnl
                existing.updated_at = position.updated_at
                existing.metadata_json = _json_dumps(position.metadata)
            try:
                await session.commit()
            except Exception:
                # Concurrent insert race: reload and update.
                await session.rollback()
                existing = (await session.execute(stmt)).scalar_one_or_none()
                if existing is None:
                    raise
                existing.quantity = position.quantity
                existing.avg_cost = position.avg_cost
                existing.market_value = position.market_value
                existing.unrealized_pnl = position.unrealized_pnl
                existing.updated_at = position.updated_at
                existing.metadata_json = _json_dumps(position.metadata)
                await session.commit()

    async def record_equity_snapshot(
        self,
        *,
        equity_usd: Decimal,
        peak_equity_usd: Decimal,
        cash_usd: Decimal,
        daily_pnl_usd: Decimal,
        mode: ExecutionMode,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                EquitySnapshotRow(
                    equity_usd=equity_usd,
                    peak_equity_usd=peak_equity_usd,
                    cash_usd=cash_usd,
                    daily_pnl_usd=daily_pnl_usd,
                    mode=mode.value,
                    captured_at=datetime.now(UTC),
                )
            )
            await session.commit()

    async def record_risk_event(
        self,
        event_type: str,
        message: str,
        *,
        order_id: str | None = None,
        kill_switch: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                RiskEventRow(
                    event_type=event_type,
                    order_id=order_id,
                    message=message,
                    kill_switch=kill_switch,
                    metadata_json=_json_dumps(metadata),
                )
            )
            if kill_switch:
                ks = await session.get(KillSwitchStateRow, 1)
                if ks is None:
                    session.add(
                        KillSwitchStateRow(
                            id=1,
                            active=True,
                            reason=message,
                            tripped_at=datetime.now(UTC),
                        )
                    )
                else:
                    ks.active = True
                    ks.reason = message
                    ks.tripped_at = datetime.now(UTC)
            await session.commit()

    async def get_kill_switch(self) -> tuple[bool, str | None]:
        async with self._session_factory() as session:
            ks = await session.get(KillSwitchStateRow, 1)
            if ks is None:
                return False, None
            return ks.active, ks.reason

    async def set_kill_switch(self, active: bool, reason: str | None = None) -> None:
        async with self._session_factory() as session:
            ks = await session.get(KillSwitchStateRow, 1)
            now = datetime.now(UTC)
            if ks is None:
                session.add(
                    KillSwitchStateRow(
                        id=1,
                        active=active,
                        reason=reason,
                        tripped_at=now if active else None,
                        reset_at=None if active else now,
                    )
                )
            else:
                ks.active = active
                ks.reason = reason
                if active:
                    ks.tripped_at = now
                else:
                    ks.reset_at = now
            await session.commit()

    async def start_strategy_run(self, strategy_id: str, mode: ExecutionMode) -> int:
        async with self._session_factory() as session:
            row = StrategyRunRow(
                strategy_id=strategy_id,
                mode=mode.value,
                status="running",
                started_at=datetime.now(UTC),
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    async def finish_strategy_run(
        self,
        run_id: int,
        *,
        status: str = "completed",
        intents_proposed: int = 0,
        intents_approved: int = 0,
        intents_rejected: int = 0,
        fills_count: int = 0,
        notes: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(StrategyRunRow)
                .where(StrategyRunRow.id == run_id)
                .values(
                    status=status,
                    intents_proposed=intents_proposed,
                    intents_approved=intents_approved,
                    intents_rejected=intents_rejected,
                    fills_count=fills_count,
                    finished_at=datetime.now(UTC),
                    notes=notes,
                )
            )
            await session.commit()

    async def get_portfolio(
        self,
        mode: ExecutionMode,
        *,
        fallback_equity: Decimal = Decimal("0"),
    ) -> SimplePortfolio:
        async with self._session_factory() as session:
            snap_stmt = (
                select(EquitySnapshotRow)
                .where(EquitySnapshotRow.mode == mode.value)
                .order_by(EquitySnapshotRow.captured_at.desc())
                .limit(1)
            )
            snap = (await session.execute(snap_stmt)).scalar_one_or_none()
            pos_stmt = select(PositionRow).where(
                PositionRow.mode == mode.value,
                PositionRow.quantity != 0,
            )
            positions = (await session.execute(pos_stmt)).scalars().all()
            open_symbols = {p.symbol.upper() for p in positions}

            if snap is not None:
                return SimplePortfolio(
                    equity_usd=Decimal(snap.equity_usd),
                    peak_equity_usd=Decimal(snap.peak_equity_usd),
                    daily_pnl_usd=Decimal(snap.daily_pnl_usd),
                    open_symbols=open_symbols,
                )

            return SimplePortfolio(
                equity_usd=fallback_equity,
                peak_equity_usd=fallback_equity,
                daily_pnl_usd=Decimal("0"),
                open_symbols=open_symbols,
            )

    async def get_strategy_stats(self, strategy_id: str) -> StrategyStats:
        async with self._session_factory() as session:
            fill_stmt = (
                select(FillRow, OrderIntentRow)
                .join(OrderIntentRow, FillRow.order_id == OrderIntentRow.id)
                .where(OrderIntentRow.strategy_id == strategy_id)
                .order_by(FillRow.filled_at.asc())
            )
            rows = (await session.execute(fill_stmt)).all()
            if not rows:
                return StrategyStats()

            # Realized P&L only from closed/matched sells (FIFO). Open buys alone
            # must not look like negative expectancy (cash outlay ≠ realized loss).
            # Lot key includes outcome so YES/NO inventories never cross-match.
            lots: dict[str, list[list[Decimal]]] = {}
            closed_pnls: list[Decimal] = []
            for fill, intent in rows:
                outcome = (intent.outcome or "").strip().lower()
                key = f"{fill.venue}:{fill.symbol}:{outcome}"
                qty = Decimal(fill.quantity)
                price = Decimal(fill.price)
                fee = Decimal(fill.fee_usd or 0)
                if fill.side == OrderSide.BUY.value:
                    lots.setdefault(key, []).append([qty, price, fee])
                    continue
                # SELL: match against open buy lots
                remaining = qty
                while remaining > 0 and lots.get(key):
                    lot_qty, lot_price, lot_fee = lots[key][0]
                    matched = min(remaining, lot_qty)
                    # Allocate sell fee against the *original* sell fee total so
                    # multi-lot matches do not undercount (frac * shrinking remainder).
                    frac = matched / qty if qty else Decimal("0")
                    lot_frac = matched / lot_qty if lot_qty else Decimal("0")
                    matched_sell_fee = fee * frac if qty else Decimal("0")
                    matched_buy_fee = lot_fee * lot_frac
                    closed_pnls.append(
                        matched * (price - lot_price) - matched_sell_fee - matched_buy_fee
                    )
                    remaining -= matched
                    lot_qty -= matched
                    if lot_qty <= 0:
                        lots[key].pop(0)
                    else:
                        lots[key][0][0] = lot_qty
                        lots[key][0][2] = lot_fee - matched_buy_fee

            trade_count = len(closed_pnls)
            net = sum(closed_pnls, Decimal("0"))
            expectancy = net / trade_count if trade_count else Decimal("0")
            return StrategyStats(
                trade_count=trade_count,
                net_expectancy_usd=expectancy,
                max_drawdown_pct=Decimal("0"),
            )

    async def realized_pnl_by_strategy(
        self,
        mode: ExecutionMode | None = None,
    ) -> dict[str, Decimal]:
        """FIFO closed PnL minus remaining open-lot buy fees, keyed by strategy_id.

        Open buy fees are a realized cash drag (cash falls by price+fee while cost
        basis only rises by price). Including them makes the sum of strategy buckets
        match the worker global residual ``equity - unrealized - starting``
        (= ``cash + open_cost_basis - starting``) when equity = cash + mark.
        Strategies with no fills are omitted (not zero-filled).
        """
        by_strategy: dict[str, Decimal] = {}
        async with self._session_factory() as session:
            fill_stmt = (
                select(FillRow, OrderIntentRow)
                .join(OrderIntentRow, FillRow.order_id == OrderIntentRow.id)
                .order_by(FillRow.filled_at.asc())
            )
            if mode is not None:
                fill_stmt = fill_stmt.where(FillRow.mode == mode.value)
            rows = (await session.execute(fill_stmt)).all()

        # Lots: [qty, price, remaining_buy_fee, strategy_id]
        lots: dict[str, list[list[Any]]] = {}
        for fill, intent in rows:
            sid = str(intent.strategy_id or "") or "unattributed"
            outcome = (intent.outcome or "").strip().lower()
            key = f"{fill.venue}:{fill.symbol}:{outcome}"
            qty = Decimal(fill.quantity)
            price = Decimal(fill.price)
            fee = Decimal(fill.fee_usd or 0)
            if fill.side == OrderSide.BUY.value:
                lots.setdefault(key, []).append([qty, price, fee, sid])
                continue
            remaining = qty
            while remaining > 0 and lots.get(key):
                lot_qty, lot_price, lot_fee, lot_sid = lots[key][0]
                matched = min(remaining, lot_qty)
                frac = matched / qty if qty else Decimal("0")
                lot_frac = matched / lot_qty if lot_qty else Decimal("0")
                matched_sell_fee = fee * frac if qty else Decimal("0")
                matched_buy_fee = lot_fee * lot_frac
                pnl = matched * (price - lot_price) - matched_sell_fee - matched_buy_fee
                by_strategy[lot_sid] = by_strategy.get(lot_sid, Decimal("0")) + pnl
                remaining -= matched
                lot_qty -= matched
                if lot_qty <= 0:
                    lots[key].pop(0)
                else:
                    lots[key][0][0] = lot_qty
                    lots[key][0][2] = lot_fee - matched_buy_fee

        for lot_list in lots.values():
            for _qty, _price, lot_fee, lot_sid in lot_list:
                if lot_fee:
                    by_strategy[lot_sid] = by_strategy.get(lot_sid, Decimal("0")) - Decimal(
                        lot_fee
                    )
        return by_strategy

    async def list_recent_orders(self, limit: int = 20) -> list[OrderIntent]:
        async with self._session_factory() as session:
            stmt = select(OrderIntentRow).order_by(OrderIntentRow.created_at.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [_row_to_intent(r) for r in rows]

    async def list_positions(self, mode: ExecutionMode | None = None) -> list[Position]:
        async with self._session_factory() as session:
            stmt = select(PositionRow).where(PositionRow.quantity != 0)
            if mode is not None:
                stmt = stmt.where(PositionRow.mode == mode.value)
            rows = (await session.execute(stmt)).scalars().all()
            return [_row_to_position(r) for r in rows]

    async def latest_strategy_by_symbol(
        self,
        mode: ExecutionMode | None = None,
    ) -> dict[str, str]:
        """Map SYMBOL → newest order-intent strategy_id (via fills, else intents).

        Used to attribute paper positions (venue=paper) back to a Stage 0 strategy /
        platform. Keys are uppercased symbols.
        """
        out: dict[str, str] = {}
        async with self._session_factory() as session:
            fill_stmt = (
                select(FillRow.symbol, OrderIntentRow.strategy_id, FillRow.filled_at)
                .join(OrderIntentRow, FillRow.order_id == OrderIntentRow.id)
                .order_by(FillRow.filled_at.desc())
            )
            if mode is not None:
                fill_stmt = fill_stmt.where(FillRow.mode == mode.value)
            for symbol, strategy_id, _ts in (await session.execute(fill_stmt)).all():
                key = str(symbol or "").upper()
                if key and key not in out and strategy_id:
                    out[key] = str(strategy_id)

            intent_stmt = (
                select(OrderIntentRow.symbol, OrderIntentRow.strategy_id, OrderIntentRow.created_at)
                .order_by(OrderIntentRow.created_at.desc())
            )
            if mode is not None:
                intent_stmt = intent_stmt.where(OrderIntentRow.mode == mode.value)
            for symbol, strategy_id, _ts in (await session.execute(intent_stmt)).all():
                key = str(symbol or "").upper()
                if key and key not in out and strategy_id:
                    out[key] = str(strategy_id)
        return out

    async def save_intel_snapshots(
        self,
        batch_id: str,
        records: list[Any],
    ) -> int:
        """Persist a batch of intel market records. Returns rows inserted."""
        if not records:
            return 0
        async with self._session_factory() as session:
            for rec in records:
                if isinstance(rec, dict):
                    venue = str(rec.get("venue") or "")
                    market_id = str(rec.get("market_id") or "")
                    slug = rec.get("slug")
                    ticker = rec.get("ticker")
                    question = str(rec.get("question") or "")
                    category = str(rec.get("category") or "other")
                    yes_price = Decimal(str(rec["yes_price"]))
                    no_price = Decimal(str(rec["no_price"]))
                    spread = Decimal(str(rec.get("spread") or 0))
                    volume_24h = (
                        Decimal(str(rec["volume_24h"]))
                        if rec.get("volume_24h") is not None
                        else None
                    )
                    liquidity = (
                        Decimal(str(rec["liquidity"]))
                        if rec.get("liquidity") is not None
                        else None
                    )
                    delta_prob = (
                        Decimal(str(rec["delta_prob"]))
                        if rec.get("delta_prob") is not None
                        else None
                    )
                    captured_at = rec.get("captured_at") or datetime.now(UTC)
                    if isinstance(captured_at, str):
                        captured_at = datetime.fromisoformat(
                            captured_at.replace("Z", "+00:00")
                        )
                else:
                    venue = str(rec.venue)
                    market_id = str(rec.market_id)
                    slug = getattr(rec, "slug", None)
                    ticker = getattr(rec, "ticker", None)
                    question = str(getattr(rec, "question", "") or "")
                    category = str(getattr(rec, "category", "other") or "other")
                    yes_price = Decimal(str(rec.yes_price))
                    no_price = Decimal(str(rec.no_price))
                    spread = Decimal(str(getattr(rec, "spread", 0) or 0))
                    volume_24h = (
                        Decimal(str(rec.volume_24h))
                        if getattr(rec, "volume_24h", None) is not None
                        else None
                    )
                    liquidity = (
                        Decimal(str(rec.liquidity))
                        if getattr(rec, "liquidity", None) is not None
                        else None
                    )
                    delta_prob = (
                        Decimal(str(rec.delta_prob))
                        if getattr(rec, "delta_prob", None) is not None
                        else None
                    )
                    captured_at = getattr(rec, "captured_at", None) or datetime.now(UTC)

                session.add(
                    IntelSnapshotRow(
                        batch_id=batch_id,
                        venue=venue,
                        market_id=market_id,
                        slug=str(slug) if slug else None,
                        ticker=str(ticker).upper() if ticker else None,
                        question=question,
                        category=category,
                        yes_price=yes_price,
                        no_price=no_price,
                        spread=spread,
                        volume_24h=volume_24h,
                        liquidity=liquidity,
                        delta_prob=delta_prob,
                        captured_at=captured_at,
                    )
                )
            await session.commit()
        return len(records)

    async def get_latest_intel_yes_prices(self) -> dict[tuple[str, str], Decimal]:
        """Map (venue, market_id|slug|ticker) → yes_price from the newest batch."""
        async with self._session_factory() as session:
            latest_batch = (
                await session.execute(
                    select(IntelSnapshotRow.batch_id)
                    .order_by(IntelSnapshotRow.captured_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if latest_batch is None:
                return {}
            rows = (
                await session.execute(
                    select(IntelSnapshotRow).where(
                        IntelSnapshotRow.batch_id == latest_batch
                    )
                )
            ).scalars().all()
            out: dict[tuple[str, str], Decimal] = {}
            for row in rows:
                price = Decimal(row.yes_price)
                out[(row.venue, row.market_id)] = price
                if row.slug:
                    out[(row.venue, row.slug)] = price
                if row.ticker:
                    out[(row.venue, row.ticker.upper())] = price
            return out

    async def list_latest_intel_snapshots(
        self,
        *,
        venue: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return the newest batch of intel snapshots (optionally venue-filtered)."""
        async with self._session_factory() as session:
            latest_batch = (
                await session.execute(
                    select(IntelSnapshotRow.batch_id)
                    .order_by(IntelSnapshotRow.captured_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if latest_batch is None:
                return []
            stmt = select(IntelSnapshotRow).where(
                IntelSnapshotRow.batch_id == latest_batch
            )
            if venue:
                stmt = stmt.where(IntelSnapshotRow.venue == venue)
            stmt = stmt.order_by(
                IntelSnapshotRow.liquidity.desc().nullslast(),
                IntelSnapshotRow.volume_24h.desc().nullslast(),
            ).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [_intel_row_to_dict(r) for r in rows]

    async def list_intel_movers(self, *, limit: int = 10) -> list[dict[str, Any]]:
        """Top absolute probability movers from the latest batch."""
        rows = await self.list_latest_intel_snapshots(limit=200)
        movers = [r for r in rows if r.get("delta_prob") is not None]
        movers.sort(key=lambda r: abs(Decimal(str(r["delta_prob"]))), reverse=True)
        return movers[:limit]

    async def upsert_worker_state(
        self,
        *,
        cash_usd: Decimal,
        equity_usd: Decimal,
        realized_pnl_usd: Decimal,
        unrealized_pnl_usd: Decimal,
        peak_equity_usd: Decimal,
        drawdown_pct: Decimal,
        loops_completed: int,
        kill_switch_active: bool,
        kill_switch_reason: str | None,
        mode: ExecutionMode | str,
    ) -> None:
        """Persist singleton runtime state for cold-start hydration."""
        mode_value = mode.value if isinstance(mode, ExecutionMode) else str(mode)
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            row = await session.get(WorkerStateRow, 1)
            if row is None:
                session.add(
                    WorkerStateRow(
                        id=1,
                        cash_usd=cash_usd,
                        equity_usd=equity_usd,
                        realized_pnl_usd=realized_pnl_usd,
                        unrealized_pnl_usd=unrealized_pnl_usd,
                        peak_equity_usd=peak_equity_usd,
                        drawdown_pct=drawdown_pct,
                        loops_completed=int(loops_completed),
                        kill_switch_active=bool(kill_switch_active),
                        kill_switch_reason=kill_switch_reason,
                        mode=mode_value,
                        updated_at=now,
                    )
                )
            else:
                row.cash_usd = cash_usd
                row.equity_usd = equity_usd
                row.realized_pnl_usd = realized_pnl_usd
                row.unrealized_pnl_usd = unrealized_pnl_usd
                row.peak_equity_usd = peak_equity_usd
                row.drawdown_pct = drawdown_pct
                row.loops_completed = int(loops_completed)
                row.kill_switch_active = bool(kill_switch_active)
                row.kill_switch_reason = kill_switch_reason
                row.mode = mode_value
                row.updated_at = now
            await session.commit()

    async def get_worker_state(self) -> dict[str, Any] | None:
        """Return persisted worker_state singleton, or ``None`` if empty."""
        async with self._session_factory() as session:
            row = await session.get(WorkerStateRow, 1)
            if row is None:
                return None
            return {
                "cash_usd": Decimal(row.cash_usd),
                "equity_usd": Decimal(row.equity_usd),
                "realized_pnl_usd": Decimal(row.realized_pnl_usd),
                "unrealized_pnl_usd": Decimal(row.unrealized_pnl_usd),
                "peak_equity_usd": Decimal(row.peak_equity_usd),
                "drawdown_pct": Decimal(row.drawdown_pct),
                "loops_completed": int(row.loops_completed),
                "kill_switch_active": bool(row.kill_switch_active),
                "kill_switch_reason": row.kill_switch_reason,
                "mode": row.mode,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }

    async def get_latest_equity_snapshot(
        self,
        mode: ExecutionMode,
    ) -> dict[str, Any] | None:
        """Latest equity_snapshots row for a mode (backward-compat hydration)."""
        async with self._session_factory() as session:
            snap = (
                await session.execute(
                    select(EquitySnapshotRow)
                    .where(EquitySnapshotRow.mode == mode.value)
                    .order_by(EquitySnapshotRow.captured_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if snap is None:
                return None
            return {
                "equity_usd": Decimal(snap.equity_usd),
                "peak_equity_usd": Decimal(snap.peak_equity_usd),
                "cash_usd": Decimal(snap.cash_usd),
                "daily_pnl_usd": Decimal(snap.daily_pnl_usd),
                "mode": snap.mode,
                "captured_at": snap.captured_at.isoformat() if snap.captured_at else None,
            }

    async def list_equity_snapshots(
        self,
        mode: ExecutionMode,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Chronological equity curve points (oldest → newest) for dashboard charts."""
        limit = max(1, min(int(limit), 500))
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(EquitySnapshotRow)
                    .where(EquitySnapshotRow.mode == mode.value)
                    .order_by(EquitySnapshotRow.captured_at.desc())
                    .limit(limit)
                )
            ).scalars().all()
        out = [
            {
                "equity_usd": str(Decimal(r.equity_usd)),
                "peak_equity_usd": str(Decimal(r.peak_equity_usd)),
                "cash_usd": str(Decimal(r.cash_usd)),
                "daily_pnl_usd": str(Decimal(r.daily_pnl_usd)),
                "mode": r.mode,
                "captured_at": r.captured_at.isoformat() if r.captured_at else None,
            }
            for r in reversed(rows)
        ]
        return out

    async def get_control_state(self) -> dict[str, Any]:
        """Platform mode + paused strategies singleton."""
        import json

        async with self._session_factory() as session:
            row = await session.get(ControlStateRow, 1)
            if row is None:
                return {"platform_mode": "dual", "paused_strategies": []}
            try:
                paused = json.loads(row.paused_strategies_json or "[]")
            except Exception:
                paused = []
            if not isinstance(paused, list):
                paused = []
            return {
                "platform_mode": row.platform_mode or "dual",
                "paused_strategies": [str(s) for s in paused],
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }

    async def upsert_control_state(
        self,
        *,
        platform_mode: str | None = None,
        paused_strategies: list[str] | None = None,
    ) -> dict[str, Any]:
        """Update control_state fields that are provided; return the new snapshot."""
        import json

        now = datetime.now(UTC)
        async with self._session_factory() as session:
            row = await session.get(ControlStateRow, 1)
            if row is None:
                row = ControlStateRow(
                    id=1,
                    platform_mode="dual",
                    paused_strategies_json="[]",
                    updated_at=now,
                )
                session.add(row)
            if platform_mode is not None:
                row.platform_mode = platform_mode
            if paused_strategies is not None:
                row.paused_strategies_json = json.dumps(
                    sorted({str(s).strip() for s in paused_strategies if str(s).strip()})
                )
            row.updated_at = now
            await session.commit()
            try:
                paused = json.loads(row.paused_strategies_json or "[]")
            except Exception:
                paused = []
            return {
                "platform_mode": row.platform_mode,
                "paused_strategies": list(paused),
                "updated_at": row.updated_at.isoformat(),
            }

    async def record_admin_audit(
        self,
        *,
        action: str,
        reason: str = "",
        actor: str = "admin",
        detail: dict[str, Any] | None = None,
        ok: bool = True,
    ) -> dict[str, Any]:
        """Append an admin audit row; never deletes history."""
        async with self._session_factory() as session:
            row = AdminAuditRow(
                actor=actor[:64],
                action=action[:64],
                reason=(reason or "")[:2000],
                detail_json=_json_dumps(detail),
                ok=bool(ok),
                created_at=datetime.now(UTC),
            )
            session.add(row)
            await session.commit()
            return {
                "id": row.id,
                "actor": row.actor,
                "action": row.action,
                "reason": row.reason,
                "detail": detail or {},
                "ok": row.ok,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }

    async def list_admin_audit(self, *, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(AdminAuditRow)
                    .order_by(AdminAuditRow.created_at.desc())
                    .limit(limit)
                )
            ).scalars().all()
        return [
            {
                "id": r.id,
                "actor": r.actor,
                "action": r.action,
                "reason": r.reason,
                "detail": _json_loads(r.detail_json),
                "ok": r.ok,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]

    async def retire_demo_positions(
        self,
        mode: ExecutionMode,
        *,
        reason: str = "retire_demo",
        symbols: list[str] | None = None,
    ) -> dict[str, Any]:
        """Zero open ``*-DEMO`` paper positions idempotently; keep fill history.

        Does not delete ledger rows or fills — sets quantity to 0 so they fall
        out of ``list_positions`` (open filter) while history remains.
        """
        demo_defaults = {"KXETHD-DEMO", "PMUS-DEMO"}
        wanted = {s.strip().upper() for s in (symbols or []) if s and s.strip()}
        retired: list[dict[str, Any]] = []
        async with self._session_factory() as session:
            stmt = select(PositionRow).where(
                PositionRow.mode == mode.value,
                PositionRow.quantity != 0,
            )
            rows = (await session.execute(stmt)).scalars().all()
            now = datetime.now(UTC)
            for row in rows:
                sym = (row.symbol or "").upper()
                is_demo = sym.endswith("-DEMO") or sym in demo_defaults
                if wanted and sym not in wanted:
                    continue
                if not is_demo:
                    continue
                retired.append(
                    {
                        "venue": row.venue,
                        "symbol": row.symbol,
                        "outcome": row.outcome,
                        "quantity_before": str(Decimal(row.quantity)),
                        "avg_cost": str(Decimal(row.avg_cost)),
                    }
                )
                meta = _json_loads(row.metadata_json)
                meta["retired"] = True
                meta["retire_reason"] = reason
                meta["retired_at"] = now.isoformat()
                row.quantity = Decimal("0")
                row.market_value = Decimal("0")
                row.unrealized_pnl = Decimal("0")
                row.updated_at = now
                row.metadata_json = _json_dumps(meta)
            await session.commit()
        return {
            "retired_count": len(retired),
            "positions": retired,
            "reason": reason,
            "idempotent": len(retired) == 0,
        }

    async def derive_paper_cash_from_positions(
        self,
        mode: ExecutionMode,
        *,
        starting_cash_usd: Decimal,
    ) -> Decimal:
        """Estimate cash when worker_state/snapshots are missing but positions exist."""
        positions = await self.list_positions(mode)
        if not positions:
            return starting_cash_usd
        cost_basis = sum(
            (p.quantity * p.avg_cost for p in positions),
            Decimal("0"),
        )
        cash = starting_cash_usd - cost_basis
        return cash if cash >= 0 else Decimal("0")

    async def save_trade_setups(
        self,
        setups: list[dict[str, Any] | Any],
        *,
        batch_id: str | None = None,
    ) -> int:
        """Persist a batch of Trade Helper setups. Returns rows inserted."""
        if not setups:
            return 0
        async with self._session_factory() as session:
            for raw in setups:
                if isinstance(raw, dict):
                    data = raw
                else:
                    data = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw.__dict__)
                catalysts = data.get("catalysts") or []
                import json

                if isinstance(catalysts, str):
                    catalysts_json = catalysts
                else:
                    catalysts_json = json.dumps(list(catalysts), default=str)
                created_at = data.get("created_at") or datetime.now(UTC)
                if isinstance(created_at, str):
                    created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                session.add(
                    TradeSetupRow(
                        setup_id=str(data["setup_id"]),
                        venue=str(data["venue"]),
                        symbol=str(data["symbol"]),
                        direction=str(data["direction"]),
                        thesis=str(data.get("thesis") or ""),
                        entry=Decimal(str(data["entry"])),
                        target_exit=Decimal(str(data["target_exit"])),
                        stop_loss=Decimal(str(data["stop_loss"])),
                        position_size_usd=Decimal(str(data["position_size_usd"])),
                        risk_reward_ratio=Decimal(str(data["risk_reward_ratio"])),
                        confidence=Decimal(str(data["confidence"])),
                        catalysts_json=catalysts_json,
                        risk_note=str(data.get("risk_note") or ""),
                        batch_id=str(data.get("batch_id") or batch_id or "") or None,
                        created_at=created_at,
                    )
                )
            await session.commit()
        return len(setups)

    async def list_latest_trade_setups(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return the newest Trade Helper setups (latest batch when batch_id set)."""
        async with self._session_factory() as session:
            latest_batch = (
                await session.execute(
                    select(TradeSetupRow.batch_id)
                    .where(TradeSetupRow.batch_id.is_not(None))
                    .order_by(TradeSetupRow.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if latest_batch:
                stmt = (
                    select(TradeSetupRow)
                    .where(TradeSetupRow.batch_id == latest_batch)
                    .order_by(TradeSetupRow.confidence.desc())
                    .limit(limit)
                )
            else:
                stmt = (
                    select(TradeSetupRow)
                    .order_by(TradeSetupRow.created_at.desc())
                    .limit(limit)
                )
            rows = (await session.execute(stmt)).scalars().all()
            return [_trade_setup_row_to_dict(r) for r in rows]

    async def strategy_readiness(
        self,
        strategy_ids: list[str],
        *,
        mode: ExecutionMode,
        loops_completed: int,
        kill_switch_active: bool,
        min_ticks: int = 50,
        min_fills: int = 10,
        max_drawdown_pct: Decimal = Decimal("5"),
        min_expectancy_usd: Decimal = Decimal("0"),
    ) -> list[dict[str, Any]]:
        """Stage 0 paper graduation readiness per strategy from ledger facts."""
        ws = await self.get_worker_state()
        platform_drawdown = (
            Decimal(ws["drawdown_pct"]) if ws is not None else Decimal("0")
        )
        if ws is None:
            snap = await self.get_latest_equity_snapshot(mode)
            if snap is not None:
                peak = snap["peak_equity_usd"] or snap["equity_usd"]
                if peak > 0:
                    platform_drawdown = max(
                        Decimal("0"),
                        (peak - snap["equity_usd"]) / peak * Decimal("100"),
                    )

        results: list[dict[str, Any]] = []
        for strategy_id in strategy_ids:
            async with self._session_factory() as session:
                intent_count = (
                    await session.execute(
                        select(func.count())
                        .select_from(OrderIntentRow)
                        .where(OrderIntentRow.strategy_id == strategy_id)
                    )
                ).scalar_one()
                fill_count = (
                    await session.execute(
                        select(func.count())
                        .select_from(FillRow)
                        .join(OrderIntentRow, FillRow.order_id == OrderIntentRow.id)
                        .where(OrderIntentRow.strategy_id == strategy_id)
                    )
                ).scalar_one()
                ticks = (
                    await session.execute(
                        select(func.count())
                        .select_from(StrategyRunRow)
                        .where(StrategyRunRow.strategy_id == strategy_id)
                    )
                ).scalar_one()

            stats = await self.get_strategy_stats(strategy_id)
            # Prefer platform drawdown when strategy-level DD is unset.
            dd = stats.max_drawdown_pct or platform_drawdown
            ticks_done = max(int(ticks), int(loops_completed))
            blockers: list[str] = []
            if ticks_done < min_ticks:
                blockers.append(f"need {min_ticks} ticks (have {ticks_done})")
            if int(fill_count) < min_fills:
                blockers.append(f"need {min_fills} fills (have {int(fill_count)})")
            if dd >= max_drawdown_pct:
                blockers.append(
                    f"max drawdown {dd}% >= {max_drawdown_pct}% gate"
                )
            if stats.net_expectancy_usd < min_expectancy_usd:
                blockers.append(
                    f"expectancy {stats.net_expectancy_usd} < {min_expectancy_usd}"
                )
            if kill_switch_active:
                blockers.append("kill switch active")

            # Closed-trade realized only (open buy notionals are unrealized cash).
            realized = (
                stats.net_expectancy_usd * Decimal(stats.trade_count)
                if stats.trade_count
                else Decimal("0")
            )
            results.append(
                {
                    "strategy": strategy_id,
                    "mode": mode.value,
                    "ticks_completed": ticks_done,
                    "intents_total": int(intent_count),
                    "fills_total": int(fill_count),
                    "realized_pnl": str(realized),
                    "closed_trades": int(stats.trade_count),
                    "expectancy_usd": str(stats.net_expectancy_usd),
                    "max_drawdown_pct": str(dd),
                    "ready_for_live": len(blockers) == 0,
                    "blockers": blockers,
                    "gates": {
                        "min_ticks": min_ticks,
                        "min_fills": min_fills,
                        "max_drawdown_pct": str(max_drawdown_pct),
                        "min_expectancy_usd": str(min_expectancy_usd),
                    },
                }
            )
        return results

    async def graduation_progress(
        self,
        strategy_ids: list[str],
        *,
        min_trades: int,
        min_expectancy_usd: Decimal,
        max_drawdown_pct: Decimal,
    ) -> list[dict[str, Any]]:
        progress: list[dict[str, Any]] = []
        for strategy_id in strategy_ids:
            stats = await self.get_strategy_stats(strategy_id)
            ready = (
                stats.trade_count >= min_trades
                and stats.net_expectancy_usd >= min_expectancy_usd
                and stats.max_drawdown_pct <= max_drawdown_pct
            )
            progress.append(
                {
                    "strategy_id": strategy_id,
                    "trade_count": stats.trade_count,
                    "min_trades": min_trades,
                    "net_expectancy_usd": str(stats.net_expectancy_usd),
                    "min_expectancy_usd": str(min_expectancy_usd),
                    "max_drawdown_pct": str(stats.max_drawdown_pct),
                    "max_drawdown_limit_pct": str(max_drawdown_pct),
                    "ready": ready,
                }
            )
        return progress


def _row_to_position(row: PositionRow) -> Position:
    from trading_core.models import BinaryOutcome

    return Position(
        venue=Venue(row.venue),
        symbol=row.symbol,
        asset_class=AssetClass(row.asset_class),
        quantity=Decimal(row.quantity),
        avg_cost=Decimal(row.avg_cost),
        market_value=Decimal(row.market_value) if row.market_value is not None else None,
        unrealized_pnl=Decimal(row.unrealized_pnl) if row.unrealized_pnl is not None else None,
        outcome=BinaryOutcome(row.outcome) if row.outcome else None,
        expiry=row.expiry,
        mode=ExecutionMode(row.mode),
        updated_at=row.updated_at,
        metadata=_json_loads(row.metadata_json),
    )


def _intel_row_to_dict(row: IntelSnapshotRow) -> dict[str, Any]:
    symbol = row.ticker or row.slug or row.market_id
    return {
        "id": row.id,
        "batch_id": row.batch_id,
        "venue": row.venue,
        "market_id": row.market_id,
        "slug": row.slug,
        "ticker": row.ticker,
        "symbol_or_slug": symbol,
        "question": row.question,
        "category": row.category,
        "yes_price": str(row.yes_price),
        "no_price": str(row.no_price),
        "spread": str(row.spread),
        "volume_24h": str(row.volume_24h) if row.volume_24h is not None else None,
        "liquidity": str(row.liquidity) if row.liquidity is not None else None,
        "delta_prob": str(row.delta_prob) if row.delta_prob is not None else None,
        "captured_at": row.captured_at.isoformat() if row.captured_at else None,
    }


def _trade_setup_row_to_dict(row: TradeSetupRow) -> dict[str, Any]:
    import json

    catalysts: list[Any] = []
    if row.catalysts_json:
        try:
            parsed = json.loads(row.catalysts_json)
            if isinstance(parsed, list):
                catalysts = parsed
            elif isinstance(parsed, dict) and "items" in parsed:
                catalysts = list(parsed["items"])
        except json.JSONDecodeError:
            catalysts = []
    return {
        "setup_id": row.setup_id,
        "venue": row.venue,
        "symbol": row.symbol,
        "direction": row.direction,
        "thesis": row.thesis,
        "entry": str(row.entry),
        "target_exit": str(row.target_exit),
        "stop_loss": str(row.stop_loss),
        "position_size_usd": str(row.position_size_usd),
        "risk_reward_ratio": str(row.risk_reward_ratio),
        "confidence": float(row.confidence),
        "catalysts": catalysts,
        "risk_note": row.risk_note,
        "batch_id": row.batch_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _row_to_intent(row: OrderIntentRow) -> OrderIntent:
    from trading_core.models import BinaryOutcome

    return OrderIntent(
        id=row.id,
        strategy_id=row.strategy_id,
        venue=Venue(row.venue),
        symbol=row.symbol,
        asset_class=AssetClass(row.asset_class),
        side=OrderSide(row.side),
        quantity=Decimal(row.quantity),
        limit_price=Decimal(row.limit_price) if row.limit_price is not None else None,
        expected_edge_pct=Decimal(row.expected_edge_pct),
        mode=ExecutionMode(row.mode),
        state=OrderState(row.state),
        outcome=BinaryOutcome(row.outcome) if row.outcome else None,
        expiry=row.expiry,
        notional_usd=Decimal(row.notional_usd) if row.notional_usd is not None else None,
        equity_usd=Decimal(row.equity_usd) if row.equity_usd is not None else None,
        rationale=row.rationale,
        metadata=_json_loads(row.metadata_json),
        created_at=row.created_at,
        updated_at=row.updated_at,
        venue_order_id=row.venue_order_id,
        reject_reason=row.reject_reason,
    )


async def iter_sessions(ledger: Ledger) -> AsyncIterator[AsyncSession]:
    async with ledger.session() as session:
        yield session
