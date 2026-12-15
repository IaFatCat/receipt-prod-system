"""receipt-registry MCP server (stdio).

Exposes two read-only tools over the company registry:
  get_advance_report — an advance report: trip dates, destination, advance, status, totals
  find_receipts      — already registered receipts (duplicates, period lists)

Security model (enforced HERE, not in the agent):
  * caller identity comes from the process env RECEIPT_MCP_CALLER, set by the host runtime —
    the LLM cannot pass or change it (it is not a tool argument);
  * role-based scope: employee → own reports/receipts; manager → own department;
    accountant → everything; unknown caller → everything denied;
  * SQLite opened read-only (mode=ro + PRAGMA query_only); only fixed parameterised queries,
    whitelisted tables, no free SQL / shell / file access;
  * strict input validation (Pydantic types, patterns, ranges; period ≤ 366 days; page size 10);
  * audit line per call to data/mcp_audit.log (stdout is the MCP channel).

Run:  python -m mcp_server.server     (the agent spawns it automatically)
"""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import date
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .db import connect_ro, seed
from .models import AdvanceReport, Receipt, ReceiptsPage

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("MCP_DB_PATH", ROOT / "data" / "registry.db"))
PAGE_SIZE = 10
LOG_PATH = Path(os.environ.get("MCP_LOG_PATH", DB_PATH.parent / "mcp_audit.log"))
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
# stdout is the MCP channel; keep stderr quiet too — audit + SDK logs go to a file
logging.basicConfig(filename=LOG_PATH, level=logging.INFO, encoding="utf-8",
                    format="%(asctime)s %(name)s %(levelname)s %(message)s", force=True)
_log = logging.getLogger("receipt-registry.audit")


def _desc(name: str) -> str:
    d = yaml.safe_load((ROOT / "prompts" / "tools" / f"{name}.yaml").read_text(encoding="utf-8"))
    return d["description"].strip()


def _audit(tool: str, caller: str, decision: str, **args) -> None:
    _log.info(json.dumps({"tool": tool, "caller": caller, "decision": decision, "args": args},
                         ensure_ascii=False, default=str))


seed(DB_PATH)  # no-op if exists
_con = connect_ro(DB_PATH)
server = MCPServer("receipt-registry", version="1.0.0",
                   instructions="Read-only registry of advance reports and registered receipts.")


def _caller() -> dict:
    cid = os.environ.get("RECEIPT_MCP_CALLER", "")
    row = _con.execute("SELECT id, department, role FROM employees WHERE id = ?", (cid,)).fetchone()
    if row is None:
        _audit("*", cid, "deny_unknown_caller")
        raise ToolError(f"ACCESS_DENIED: невідомий користувач {cid!r}")
    return dict(row)


def _can_see(me: dict, employee_id: str) -> bool:
    if employee_id == me["id"] or me["role"] == "accountant":
        return True
    if me["role"] == "manager":
        row = _con.execute("SELECT department FROM employees WHERE id = ?", (employee_id,)).fetchone()
        return row is not None and row["department"] == me["department"]
    return False


@server.tool(name="get_advance_report", description=_desc("get_advance_report"))
def get_advance_report(report_id: Annotated[str, Field(pattern=r"^AR-\d{4}-\d{3}$")]) -> AdvanceReport:
    me = _caller()
    row = _con.execute(
        "SELECT r.*, COUNT(c.fiscal_number) AS receipts_count, COALESCE(SUM(c.amount), 0) AS receipts_total_uah "
        "FROM advance_reports r LEFT JOIN receipts c ON c.report_id = r.report_id "
        "WHERE r.report_id = ? GROUP BY r.report_id", (report_id,)).fetchone()
    if row is None:
        _audit("get_advance_report", me["id"], "not_found", report_id=report_id)
        raise ToolError(f"NOT_FOUND: авансового звіту {report_id} немає в реєстрі")
    if not _can_see(me, row["employee_id"]):
        _audit("get_advance_report", me["id"], "deny_scope", report_id=report_id)
        raise ToolError(f"ACCESS_DENIED: звіт {report_id} належить іншому співробітнику; "
                        "переглядати його можуть лише власник, його керівник або бухгалтерія.")
    _audit("get_advance_report", me["id"], "allow", report_id=report_id)
    d = dict(row)
    d["receipts_total_uah"] = round(d["receipts_total_uah"], 2)
    return AdvanceReport(**d)


@server.tool(name="find_receipts", description=_desc("find_receipts"))
def find_receipts(
    fiscal_number: Annotated[str | None, Field(pattern=r"^\d{10,20}$")] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    employee_id: Annotated[str | None, Field(pattern=r"^emp-\d{3}$")] = None,
    page: Annotated[int, Field(ge=1, le=100)] = 1,
) -> ReceiptsPage:
    me = _caller()
    target = employee_id or me["id"]
    if not _can_see(me, target):
        _audit("find_receipts", me["id"], "deny_scope", employee_id=target)
        raise ToolError(f"ACCESS_DENIED: немає прав переглядати чеки співробітника {target}.")
    if date_from and date_to:
        if date_from > date_to:
            raise ToolError("INVALID: date_from пізніше за date_to")
        if (date_to - date_from).days > 366:
            raise ToolError("INVALID: період не може перевищувати 366 днів")

    where, params = ["employee_id = ?"], [target]
    if fiscal_number:
        where.append("fiscal_number = ?")
        params.append(fiscal_number)
    if date_from:
        where.append("receipt_date >= ?")
        params.append(date_from.isoformat())
    if date_to:
        where.append("receipt_date <= ?")
        params.append(date_to.isoformat())
    cond = " AND ".join(where)
    total = _con.execute(f"SELECT COUNT(*) FROM receipts WHERE {cond}", params).fetchone()[0]
    rows = _con.execute(
        f"SELECT * FROM receipts WHERE {cond} ORDER BY receipt_date LIMIT ? OFFSET ?",
        [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE],
    ).fetchall()
    _audit("find_receipts", me["id"], "allow", employee_id=target, fiscal_number=fiscal_number, page=page, total=total)
    return ReceiptsPage(items=[Receipt(**dict(r)) for r in rows], page=page,
                        total_pages=max(1, math.ceil(total / PAGE_SIZE)), total=total)


if __name__ == "__main__":
    server.run()  # stdio
