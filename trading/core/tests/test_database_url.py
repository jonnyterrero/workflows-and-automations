"""Postgres / Neon URL normalization."""

from __future__ import annotations

from trading_core.ledger import normalize_database_url


def test_postgres_scheme_to_asyncpg() -> None:
    raw = "postgres://user:pass@host:5432/trading"
    assert (
        normalize_database_url(raw)
        == "postgresql+asyncpg://user:pass@host:5432/trading?sslmode=require"
    )


def test_postgresql_scheme_to_asyncpg() -> None:
    raw = "postgresql://user:pass@host:5432/trading"
    assert (
        normalize_database_url(raw)
        == "postgresql+asyncpg://user:pass@host:5432/trading?sslmode=require"
    )


def test_asyncpg_adds_sslmode_when_missing() -> None:
    raw = "postgresql+asyncpg://user:pass@host:5432/trading"
    assert (
        normalize_database_url(raw)
        == "postgresql+asyncpg://user:pass@host:5432/trading?sslmode=require"
    )


def test_sslmode_not_duplicated() -> None:
    raw = "postgresql+asyncpg://user:pass@host:5432/trading?sslmode=require"
    assert normalize_database_url(raw) == raw


def test_existing_query_appends_sslmode() -> None:
    raw = "postgresql://user:pass@ep-x.neon.tech/neondb?channel_binding=require"
    out = normalize_database_url(raw)
    assert out.startswith("postgresql+asyncpg://")
    assert "sslmode=require" in out
    assert "channel_binding=require" in out


def test_psycopg2_to_asyncpg() -> None:
    raw = "postgresql+psycopg2://user:pass@host:5432/trading"
    assert (
        normalize_database_url(raw)
        == "postgresql+asyncpg://user:pass@host:5432/trading?sslmode=require"
    )


def test_sqlite_unchanged() -> None:
    raw = "sqlite+aiosqlite:///./data/trading_core.db"
    assert normalize_database_url(raw) == raw
