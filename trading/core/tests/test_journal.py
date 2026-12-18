"""Append-only trd-* journal formatting."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from trading_core.journal import TradingJournal


def test_trd_id_format_and_append(tmp_path: Path) -> None:
    path = tmp_path / "journal.jsonl"
    journal = TradingJournal(path=path)
    r1 = journal.record_decision(
        instrument="BTC-USD",
        thesis="stage0 probe",
        rationale="edge clear",
        venue="paper",
        strategy_id="stage0_okx_crypto",
        approved=True,
    )
    r2 = journal.record_fill(
        instrument="BTC-USD",
        venue="paper",
        side="buy",
        quantity=Decimal("0.001"),
        price=Decimal("95000"),
        fee_usd=Decimal("0.5"),
        order_id="ord-1",
        fill_id="fill-1",
        strategy_id="stage0_okx_crypto",
    )
    assert r1.id.startswith("trd-")
    assert r2.id.startswith("trd-")
    # trd-YYYY-MM-DD-NNN
    parts = r1.id.split("-")
    assert len(parts) == 5
    assert parts[0] == "trd"
    assert len(parts[1]) == 4 and len(parts[2]) == 2 and len(parts[3]) == 2
    assert parts[4].isdigit() and len(parts[4]) == 3
    assert r1.ts.endswith("+00:00") or r1.ts.endswith("Z") or "+" in r1.ts[10:]
    assert r1.kind == "decision"
    assert r2.kind == "actual"
    assert r1.agent == "trading"
    assert r2.agent == "trading"

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    parsed = [json.loads(line) for line in lines]
    assert parsed[0]["id"] == r1.id
    assert parsed[1]["instrument"] == "BTC-USD"

    recent = journal.recent_dicts(10)
    assert len(recent) == 2
    assert recent[-1]["id"] == r2.id


def test_seq_increments_same_day(tmp_path: Path) -> None:
    journal = TradingJournal(path=tmp_path / "j.jsonl")
    a = journal.append(
        kind="assumption",
        thesis="t",
        instrument="VOO",
        mode="analyze",
        phase="pre",
    )
    b = journal.append(
        kind="assumption",
        thesis="t2",
        instrument="QQQM",
        mode="analyze",
        phase="pre",
    )
    assert a.id[:-3] == b.id[:-3]
    assert int(b.id[-3:]) == int(a.id[-3:]) + 1


def test_memory_only_when_path_unset() -> None:
    journal = TradingJournal(path=None)
    assert journal.enabled is False
    rec = journal.record_decision(
        instrument="IBIT",
        thesis="overlap check",
        rationale="within cap",
        approved=True,
    )
    assert rec.id.startswith("trd-")
    assert len(journal.recent(5)) == 1


def test_vercel_journal_defaults_to_tmp(monkeypatch, tmp_path: Path) -> None:
    from trading_core.journal import (
        DEFAULT_VERCEL_JOURNAL_PATH,
        resolve_trading_journal_path,
    )

    monkeypatch.delenv("TRADING_JOURNAL_PATH", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    assert resolve_trading_journal_path() == DEFAULT_VERCEL_JOURNAL_PATH

    # Explicit path still wins on Vercel.
    custom = str(tmp_path / "custom-journal.jsonl")
    monkeypatch.setenv("TRADING_JOURNAL_PATH", custom)
    assert resolve_trading_journal_path() == custom
