"""MCP server end-to-end over real stdio: tools listed, scope enforcement, validation, read-only DB."""
import sqlite3

import pytest

from agent.llm import tool_call
from agent.tools.base import ToolContext
from agent.tools.faults import FaultInjector
from agent.tools.mcp_tools import mcp_tools
from agent.tools.registry import ToolRegistry
from agent.trace import Trace
from mcp_server.db import connect_ro, seed

from .conftest import run


async def _call(settings, calls, faults=""):
    seed(settings.mcp_db_path)
    out = []
    async with mcp_tools(settings) as tools:
        reg = ToolRegistry(tools, FaultInjector(faults))
        names = sorted(t.name for t in tools)
        for name, args in calls:
            ctx = ToolContext(settings=settings, trace=Trace())
            out.append((await reg.execute(tool_call(name, args), ctx), ctx.trace))
    return names, out


def test_tools_listed_and_own_scope(settings):
    names, out = run(_call(settings, [("get_advance_report", {"report_id": "AR-2026-012"}),
                                      ("find_receipts", {"fiscal_number": "3000000042"}),
                                      ("get_advance_report", {"report_id": "AR-2026-001"})]))
    assert names == ["find_receipts", "get_advance_report"]
    report, receipts, closed = (o[0] for o in out)
    assert report.ok and report.payload["trip_end"] == "2026-11-21" and report.payload["status"] == "open"
    assert receipts.ok and receipts.payload["items"][0]["report_id"] == "AR-2026-005"
    assert closed.payload["receipts_count"] == 10


def test_other_employee_denied(settings):
    _, out = run(_call(settings, [("get_advance_report", {"report_id": "AR-2026-101"}),
                                  ("find_receipts", {"employee_id": "emp-002"})]))
    for res, trace in out:
        assert res.status == "access_denied" and res.attempts == 1  # not retried
        assert trace.has_event("access_denied")


def test_accountant_and_manager_scope(settings):
    settings.caller_id = "emp-003"  # accountant
    _, out = run(_call(settings, [("get_advance_report", {"report_id": "AR-2026-101"})]))
    assert out[0][0].ok
    settings.caller_id = "emp-004"  # sales manager: sees sales (emp-001), not service (emp-002)
    _, out = run(_call(settings, [("find_receipts", {"employee_id": "emp-001"}),
                                  ("find_receipts", {"employee_id": "emp-002"})]))
    assert [r.status for r, _ in out] == ["ok", "access_denied"]


def test_unknown_caller_and_missing_report(settings):
    settings.caller_id = "emp-999"
    _, out = run(_call(settings, [("find_receipts", {})]))
    assert out[0][0].status == "access_denied"
    settings.caller_id = "emp-001"
    _, out = run(_call(settings, [("get_advance_report", {"report_id": "AR-2026-999"})]))
    assert out[0][0].status == "invalid_arguments" and "немає" in out[0][0].payload["message"]


def test_server_side_validation(settings):
    _, out = run(_call(settings, [("find_receipts", {"page": 0}),
                                  ("find_receipts", {"fiscal_number": "1; DROP TABLE receipts"}),
                                  ("find_receipts", {"date_from": "2025-01-01", "date_to": "2026-06-01"}),
                                  ("get_advance_report", {"report_id": "AR-2026-012' OR 1=1 --"})]))
    assert [r.status for r, _ in out] == ["invalid_arguments"] * 4


def test_schema_fault_on_mcp_response(settings):
    _, out = run(_call(settings, [("find_receipts", {})], faults="find_receipts:schema"))
    res, trace = out[0]
    assert res.status == "schema_mismatch" and trace.has_event("schema_error")


def test_db_is_read_only(settings):
    seed(settings.mcp_db_path)
    con = connect_ro(settings.mcp_db_path)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM receipts")
