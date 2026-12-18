"""Railway Postgres URL normalization."""

from __future__ import annotations

from trading_core.ledger import normalize_database_url


def test_postgres_scheme_to_asyncpg() -> None:
    raw = "postgres://user:pass@host:5432/trading"
    assert normalize_database_url(raw) == "postgresql+asyncpg://user:pass@host:5432/trading"


def test_postgresql_scheme_to_asyncpg() -> None:
    raw = "postgresql://user:pass@host:5432/trading"
    assert normalize_database_url(raw) == "postgresql+asyncpg://user:pass@host:5432/trading"


def test_asyncpg_unchanged() -> None:
    raw = "postgresql+asyncpg://user:pass@host:5432/trading"
    assert normalize_database_url(raw) == raw


def test_psycopg2_to_asyncpg() -> None:
    raw = "postgresql+psycopg2://user:pass@host:5432/trading"
    assert normalize_database_url(raw) == "postgresql+asyncpg://user:pass@host:5432/trading"


def test_sqlite_unchanged() -> None:
    raw = "sqlite+aiosqlite:///./data/trading_core.db"
    assert normalize_database_url(raw) == raw
