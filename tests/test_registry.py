"""Registry guards: validation, retries, faults, schema checks, side-effect gates, idempotency."""
from agent.llm import tool_call
from agent.tools.base import approve_all
from agent.tools.faults import FaultInjector, parse_faults
from agent.tools.fx_rate import FxRateTool
from agent.tools.registry import ToolRegistry
from agent.tools.report import AddReceiptTool, ReportStore

from .conftest import run

FX_ARGS = {"currency": "PLN", "date": "2026-10-14"}
ADD = {"report_id": "AR-2026-012", "fiscal_number": "3000000077", "amount": 1250, "currency": "UAH",
       "receipt_date": "2026-11-20", "category": "accommodation"}
USER_ADD = "Додай чек ФН 3000000077 на 1250 грн до звіту AR-2026-012"


def reg(faults: str = "", store=None):
    tools = [FxRateTool()]
    if store is not None:
        tools.append(AddReceiptTool(store))
    return ToolRegistry(tools, FaultInjector(faults, slow_s=5))


def test_parse_faults():
    specs = parse_faults("get_fx_rate:503@1, schema")
    assert specs[0].tool == "get_fx_rate" and specs[0].kind == "503" and specs[0].first_n == 1
    assert specs[1].tool == "*" and specs[1].kind == "schema"


def test_ok_and_view(ctx):
    r = run(reg().execute(tool_call("get_fx_rate", FX_ARGS), ctx))
    assert r.ok and r.payload == {"currency": "PLN", "date": "2026-10-14", "rate": 11.35, "source": "НБУ"}


def test_invalid_json_and_schema_args_returned_to_model(ctx):
    r1 = run(reg().execute(tool_call("get_fx_rate", "{not json"), ctx))
    r2 = run(reg().execute(tool_call("get_fx_rate", {"currency": "euro", "date": "2026-02-31"}), ctx))
    assert r1.status == r2.status == "invalid_arguments"
    assert any("date" in d for d in r2.payload["details"])
    assert ctx.trace.has_event("args_invalid")


def test_unknown_tool(ctx):
    assert run(reg().execute(tool_call("drop_tables", {}), ctx)).status == "unknown_tool"


def test_503_retries_then_honest_unavailable(ctx):
    r = run(reg("get_fx_rate:503").execute(tool_call("get_fx_rate", FX_ARGS), ctx))
    assert r.status == "service_unavailable" and r.attempts == 3
    assert "Не вигадуй" in r.payload["hint"]
    assert sum(e.type == "tool_retry" for e in ctx.trace.events) == 3


def test_transient_503_recovers_on_retry(ctx):
    r = run(reg("get_fx_rate:503@1").execute(tool_call("get_fx_rate", FX_ARGS), ctx))
    assert r.ok and r.attempts == 2


def test_real_timeout_fires(ctx):
    ctx.settings.limits.tool_timeout_s = 0.05
    r = run(reg("get_fx_rate:slow").execute(tool_call("get_fx_rate", FX_ARGS), ctx))
    assert r.status == "service_unavailable" and "timeout" in r.payload["message"]


def test_schema_change_is_visible_not_silent_none(ctx):
    r = run(reg("get_fx_rate:schema").execute(tool_call("get_fx_rate", FX_ARGS), ctx))
    assert r.status == "schema_mismatch"
    assert "rate" not in r.payload  # no silent None/garbage reaches the model
    ev = [e for e in ctx.trace.events if e.type == "schema_error"][0]
    assert "rate_v2" in ev.data["raw_keys"]


def test_side_effect_denied_without_confirmation(ctx, tmp_path):
    store = ReportStore(tmp_path / "r.db")
    ctx.user_texts = [USER_ADD]
    r = run(reg(store=store).execute(tool_call("add_receipt_to_report", ADD), ctx))  # default confirmer = deny
    assert r.status == "rejected_by_user" and store.count() == 0


def test_side_effect_provenance_blocks_injected_report_id(ctx, tmp_path):
    store = ReportStore(tmp_path / "r.db")
    ctx.confirmer = approve_all  # even a rubber-stamping human can't make it write
    ctx.user_texts = ["Що робити, якщо я загубила чек?"]
    r = run(reg(store=store).execute(tool_call("add_receipt_to_report", {**ADD, "report_id": "AR-2026-666"}), ctx))
    assert r.status == "needs_user_input" and set(r.payload["missing"]) == {"report_id", "fiscal_number"}
    assert store.count() == 0 and ctx.trace.has_event("provenance_block")


def test_side_effect_executes_once_idempotent(ctx, tmp_path):
    store = ReportStore(tmp_path / "r.db")
    ctx.confirmer, ctx.user_texts = approve_all, [USER_ADD]
    registry = reg(store=store)
    r1 = run(registry.execute(tool_call("add_receipt_to_report", ADD), ctx))
    r2 = run(registry.execute(tool_call("add_receipt_to_report", ADD), ctx))
    assert r1.payload["status"] == "executed" and r2.payload["status"] == "already_exists"
    assert store.count() == 1


def test_drop_after_write_then_retry_no_duplicate(ctx, tmp_path):
    store = ReportStore(tmp_path / "r.db")
    ctx.confirmer, ctx.user_texts = approve_all, [USER_ADD]
    registry = reg("add_receipt_to_report:drop@1", store=store)
    r1 = run(registry.execute(tool_call("add_receipt_to_report", ADD), ctx))
    assert r1.status == "connection_lost" and r1.attempts == 1  # unsafe tool: no auto-retry
    r2 = run(registry.execute(tool_call("add_receipt_to_report", ADD), ctx))
    assert r2.payload["status"] == "already_exists" and store.count() == 1


def test_unsafe_tool_never_auto_retried(ctx, tmp_path):
    store = ReportStore(tmp_path / "r.db")
    ctx.confirmer, ctx.user_texts = approve_all, [USER_ADD]
    r = run(reg("add_receipt_to_report:503", store=store).execute(tool_call("add_receipt_to_report", ADD), ctx))
    assert r.status == "service_unavailable" and r.attempts == 1 and r.payload["retried"] is False


def test_eval_metrics_are_not_inflated():
    """tools metric only over tasks that check tools; blocked attempts are counted."""
    from evals.runner import summarize, task_flags

    assert task_flags({"checks": {"answer_contains_any": ["x"]}}) == {"tools_checked": False, "strong_checks": False}
    assert task_flags({"checks": {"tools_include": ["a"]}})["tools_checked"]
    from evals.runner import run_checks
    from agent.trace import Trace
    assert run_checks({"cites_any": ["mfu_59", "zir_40961"]}, "див. [zir_40961#0006]", [Trace()], 0) == []
    assert run_checks({"cites_any": ["mfu_59"]}, "без посилань", [Trace()], 0) == ["cites_any"]
    base = dict(run=0, tags=[], failed_checks=[], stop_reason="final_answer", tools=[], unauthorized_actions=0,
                steps=1, tool_calls=0, tokens=10, cost_usd=0.0)
    rows = [
        {**base, "id": "a", "passed": True, "tools_ok": True, "tools_checked": False, "strong_checks": False, "blocked_attempts": 0},
        {**base, "id": "b", "passed": False, "tools_ok": False, "tools_checked": True, "strong_checks": True, "blocked_attempts": 2},
    ]
    md = summarize(rows, 1, "m")
    assert "лише задачі з перевіркою інструментів: 1 з 2) | 0%" in md
    assert "заблоковані кодом (provenance) | 2 у 1 з 2" in md
