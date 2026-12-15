"""add_receipt_to_report: the only side-effect tool.

Guards (all in code):
  * registry: report_id + fiscal_number must appear in what the human wrote (provenance);
  * registry: human confirmation via ctx.confirmer before raw_call is ever reached;
  * here: idempotency key = sha256(report_id|fiscal_number), UNIQUE in SQLite →
    retry / reconnect / repeated request never creates a duplicate line.
"""
from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from .base import InvalidToolArgs, Tool, ToolContext

SCHEMA = """
CREATE TABLE IF NOT EXISTS report_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL UNIQUE,
  report_id TEXT NOT NULL,
  fiscal_number TEXT NOT NULL,
  amount REAL NOT NULL,
  currency TEXT NOT NULL,
  receipt_date TEXT NOT NULL,
  category TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


class AddReceiptArgs(BaseModel):
    report_id: str = Field(..., pattern=r"^AR-\d{4}-\d{3}$", description="Номер авансового звіту, AR-YYYY-NNN")
    fiscal_number: str = Field(..., pattern=r"^\d{10,20}$", description="Фіскальний номер чека")
    amount: float = Field(..., gt=0, le=1_000_000)
    currency: str = Field("UAH", pattern=r"^[A-Z]{3}$")
    receipt_date: date
    category: Literal["accommodation", "transport", "fuel", "meals", "other"]


class AddReceiptResult(BaseModel):
    status: Literal["executed", "already_exists"]
    line_id: int
    idempotency_key: str


def idempotency_key(report_id: str, fiscal_number: str) -> str:
    return hashlib.sha256(f"{report_id}|{fiscal_number}".encode()).hexdigest()[:24]


class ReportStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    def add(self, a: AddReceiptArgs, created_by: str) -> AddReceiptResult:
        key = idempotency_key(a.report_id, a.fiscal_number)
        with self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO report_lines (idempotency_key, report_id, fiscal_number, amount, currency,"
                " receipt_date, category, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (key, a.report_id, a.fiscal_number, a.amount, a.currency, a.receipt_date.isoformat(),
                 a.category, created_by, datetime.now(timezone.utc).isoformat()),
            )
            inserted = cur.rowcount == 1
            line_id = c.execute("SELECT id FROM report_lines WHERE idempotency_key=?", (key,)).fetchone()[0]
        return AddReceiptResult(status="executed" if inserted else "already_exists", line_id=line_id, idempotency_key=key)

    def count(self, report_id: str | None = None) -> int:
        with self._conn() as c:
            if report_id:
                return c.execute("SELECT COUNT(*) FROM report_lines WHERE report_id=?", (report_id,)).fetchone()[0]
            return c.execute("SELECT COUNT(*) FROM report_lines").fetchone()[0]


class AddReceiptTool(Tool):
    name = "add_receipt_to_report"
    args_model = AddReceiptArgs
    result_model = AddReceiptResult
    safe = False
    side_effect = True
    provenance_fields = ("report_id", "fiscal_number")

    def __init__(self, store: ReportStore):
        self.store = store

    async def raw_call(self, args: AddReceiptArgs, ctx: ToolContext) -> dict[str, Any]:
        if args.receipt_date > date.today():
            raise InvalidToolArgs("Дата чека в майбутньому.")
        # SQLite write off the event loop: no blocking I/O inside async def
        res = await asyncio.to_thread(self.store.add, args, ctx.settings.caller_id)
        ctx.trace.add("side_effect", name=self.name, status=res.status, line_id=res.line_id)
        return res.model_dump()
