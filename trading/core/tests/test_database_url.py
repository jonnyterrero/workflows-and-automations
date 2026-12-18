"""Postgres / Neon URL normalization."""

from __future__ import annotations

from sqlalchemy.engine import make_url

from trading_core.ledger import _prepare_asyncpg_connect, normalize_database_url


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


def test_neon_pooled_url_strips_channel_binding_enables_ssl() -> None:
    """Neon pooler URLs must not pass channel_binding into asyncpg.connect()."""
    raw = (
        "postgresql://user:pass@ep-foo-pooler.us-east-1.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require"
    )
    normalized = normalize_database_url(raw)
    clean, connect_args = _prepare_asyncpg_connect(make_url(normalized))
    assert "channel_binding" not in clean.query
    assert "sslmode" not in clean.query
    assert "gssencmode" not in clean.query
    assert connect_args.get("ssl") is True
    rendered = clean.render_as_string(hide_password=False)
    assert "channel_binding" not in rendered
    assert "sslmode" not in rendered


def test_asyncpg_strips_gssencmode() -> None:
    raw = (
        "postgresql+asyncpg://user:pass@host:5432/trading"
        "?sslmode=require&gssencmode=disable&channel_binding=require"
    )
    clean, connect_args = _prepare_asyncpg_connect(make_url(raw))
    assert "gssencmode" not in clean.query
    assert "channel_binding" not in clean.query
    assert "sslmode" not in clean.query
    assert connect_args.get("ssl") is True


def test_psycopg2_to_asyncpg() -> None:
    raw = "postgresql+psycopg2://user:pass@host:5432/trading"
    assert (
        normalize_database_url(raw)
        == "postgresql+asyncpg://user:pass@host:5432/trading?sslmode=require"
    )


def test_sqlite_unchanged() -> None:
    raw = "sqlite+aiosqlite:///./data/trading_core.db"
    assert normalize_database_url(raw) == raw
