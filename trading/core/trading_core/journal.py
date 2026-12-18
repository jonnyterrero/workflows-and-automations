"""Append-only trading journal in agent-state ``trd-YYYY-MM-DD-NNN`` JSONL format.

Matches ``jonnyterrero/agent-state`` conventions (_shared/conventions.md +
schemas/records.json trading/journal.jsonl). Never edits prior lines — corrections
append a new record with ``corrects`` set.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger("trading_core.journal")

JournalKind = Literal["actual", "estimate", "assumption", "projection", "decision"]
JournalPhase = Literal["pre", "post"]
JournalMode = Literal["analyze", "propose", "execute_supervised"]
JournalDataStatus = Literal["live", "delayed", "historical", "hypothetical"]

AGENT_NAME = "trading"
ID_PREFIX = "trd"


def _utcnow_offset() -> str:
    """ISO-8601 with explicit UTC offset (naive timestamps are a bug)."""
    return datetime.now(UTC).isoformat()


def _business_date(ts: datetime | None = None) -> str:
    dt = ts or datetime.now(UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%d")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"not JSON serializable: {type(obj)!r}")


class JournalRecord(BaseModel):
    """Envelope + trading journal fields."""

    model_config = ConfigDict(extra="allow")

    id: str
    ts: str
    kind: JournalKind
    source: str | None = None
    agent: str = AGENT_NAME
    corrects: str | None = None
    # trading/journal.jsonl required/optional fields
    phase: JournalPhase | None = None
    instrument: str | None = None
    thesis: str | None = None
    mode: JournalMode | None = None
    venue: str | None = None
    timeframe: str | None = None
    entry: float | None = None
    stop: float | None = None
    targets: list[float] | None = None
    size: float | None = None
    risk_reward: float | None = None
    invalidation: str | None = None
    outcome: str | None = None
    realized_pnl: float | None = None
    review_by: str | None = None
    data_status: JournalDataStatus | None = None
    lessons: str | None = None
    # Worker extras (allowed via extra="allow" but typed here for fills/decisions)
    order_id: str | None = None
    fill_id: str | None = None
    side: str | None = None
    quantity: str | None = None
    price: str | None = None
    fee_usd: str | None = None
    strategy_id: str | None = None
    rationale: str | None = None
    as_of: str | None = None


DEFAULT_VERCEL_JOURNAL_PATH = "/tmp/trading-journal.jsonl"


def resolve_trading_journal_path(explicit: str | None = None) -> str | None:
    """Resolve journal path; default to ``/tmp`` on Vercel read-only filesystems."""
    raw = (explicit if explicit is not None else os.getenv("TRADING_JOURNAL_PATH") or "").strip()
    if raw:
        return raw
    if os.getenv("VERCEL") in ("1", "true", "TRUE", "yes", "YES"):
        return DEFAULT_VERCEL_JOURNAL_PATH
    return None


class TradingJournal:
    """Thread-safe append-only JSONL writer / reader."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._memory: list[JournalRecord] = []
        self._seq_by_date: dict[str, int] = {}
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._bootstrap_seq()

    @classmethod
    def from_env(cls) -> TradingJournal:
        return cls(path=resolve_trading_journal_path())

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def _bootstrap_seq(self) -> None:
        assert self.path is not None
        if not self.path.is_file():
            return
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rid = str(data.get("id") or "")
                # trd-YYYY-MM-DD-NNN
                parts = rid.split("-")
                if len(parts) >= 4 and parts[0] == ID_PREFIX:
                    date_key = f"{parts[1]}-{parts[2]}-{parts[3]}"
                    try:
                        nnn = int(parts[4])
                    except (IndexError, ValueError):
                        continue
                    self._seq_by_date[date_key] = max(
                        self._seq_by_date.get(date_key, 0), nnn
                    )
                rec = JournalRecord.model_validate(data)
                self._memory.append(rec)
        except OSError as exc:
            logger.warning("journal bootstrap failed: %s", exc)

    def next_id(self, *, business_date: str | None = None) -> str:
        date_key = business_date or _business_date()
        with self._lock:
            n = self._seq_by_date.get(date_key, 0) + 1
            self._seq_by_date[date_key] = n
            return f"{ID_PREFIX}-{date_key}-{n:03d}"

    def append(
        self,
        *,
        kind: JournalKind,
        source: str | None = None,
        phase: JournalPhase | None = None,
        instrument: str | None = None,
        thesis: str | None = None,
        mode: JournalMode | None = None,
        corrects: str | None = None,
        business_date: str | None = None,
        **extra: Any,
    ) -> JournalRecord:
        if kind != "assumption" and not source:
            source = source or "trading-worker"
        record = JournalRecord(
            id=self.next_id(business_date=business_date),
            ts=_utcnow_offset(),
            kind=kind,
            source=source,
            agent=AGENT_NAME,
            corrects=corrects,
            phase=phase,
            instrument=instrument,
            thesis=thesis,
            mode=mode,
            **{k: v for k, v in extra.items() if v is not None},
        )
        self._write(record)
        return record

    def record_fill(
        self,
        *,
        instrument: str,
        venue: str,
        side: str,
        quantity: Decimal | str,
        price: Decimal | str,
        fee_usd: Decimal | str = "0",
        order_id: str | None = None,
        fill_id: str | None = None,
        strategy_id: str | None = None,
        mode: JournalMode = "propose",
        data_status: JournalDataStatus = "hypothetical",
        thesis: str = "stage0 fill",
    ) -> JournalRecord:
        return self.append(
            kind="actual",
            source=f"trading-worker fill venue={venue}",
            phase="post",
            instrument=instrument,
            thesis=thesis,
            mode=mode,
            venue=venue,
            side=side,
            quantity=str(quantity),
            price=str(price),
            fee_usd=str(fee_usd),
            entry=float(price),
            size=float(quantity),
            order_id=order_id,
            fill_id=fill_id,
            strategy_id=strategy_id,
            outcome="filled",
            data_status=data_status,
        )

    def record_decision(
        self,
        *,
        instrument: str,
        thesis: str,
        rationale: str,
        venue: str | None = None,
        strategy_id: str | None = None,
        mode: JournalMode = "propose",
        approved: bool = True,
        as_of: str | None = None,
    ) -> JournalRecord:
        return self.append(
            kind="decision",
            source="trading-worker risk/decision",
            phase="pre",
            instrument=instrument,
            thesis=thesis,
            mode=mode,
            venue=venue,
            strategy_id=strategy_id,
            rationale=rationale,
            outcome="approved" if approved else "rejected",
            as_of=as_of,
            data_status="hypothetical",
        )

    def _write(self, record: JournalRecord) -> None:
        with self._lock:
            self._memory.append(record)
            if self.path is None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(
                record.model_dump(exclude_none=True),
                default=_json_default,
                ensure_ascii=False,
            )
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def recent(self, limit: int = 50) -> list[JournalRecord]:
        with self._lock:
            if not self._memory:
                return []
            return list(self._memory[-limit:])

    def recent_dicts(self, limit: int = 50) -> list[dict[str, Any]]:
        return [r.model_dump(exclude_none=True) for r in self.recent(limit)]
