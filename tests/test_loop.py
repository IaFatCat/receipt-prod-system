"""Agent loop: stop reasons, partial results, loop guard, error feedback to the model."""
import json

from agent.llm import LLMResponse, ScriptedLLM, Usage, tool_call
from agent.loop import Agent
from agent.tools.faults import FaultInjector
from agent.tools.fx_rate import FxRateTool
from agent.tools.registry import ToolRegistry

from .conftest import TODAY, run, search_tool


def make_agent(settings, script, faults=""):
    tools = [search_tool(settings), FxRateTool()]
    return Agent(settings, ScriptedLLM(script), ToolRegistry(tools, FaultInjector(faults)), today=TODAY)


def test_final_answer_no_tools(settings):
    a = make_agent(settings, [LLMResponse(content="Привіт!")])
    r = run(a.run("Привіт"))
    assert r.stop_reason == "final_answer" and r.trace.tool_calls == 0


def test_max_steps_stops_and_returns_partial(settings):
    settings.limits.max_steps = 3

    def script(messages, tools):
        if tools and any(m.get("role") == "system" and "зупинено" in (m.get("content") or "") for m in messages):
            return LLMResponse(content="Частковий результат: перевірено 2 з 60 чеків.")
        n = sum(1 for m in messages if m.get("role") == "tool")
        return LLMResponse(tool_calls=[tool_call("search_policy", {"query": f"чек номер {n}"}, f"c{n}")])

    r = run(make_agent(settings, script).run("Перевір усі чеки"))
    assert r.stop_reason == "max_steps"
    assert "Частковий" in r.answer
    assert r.trace.has_event("stop")
    llm = r.trace.events  # finalize call happened with tool_choice none
    assert any(e.type == "llm_call" and e.data["phase"] == "finalize" for e in llm)


def test_token_budget(settings):
    settings.limits.max_tokens = 5_000
    settings.limits.final_reserve_tokens = 1_000
    big = Usage(input_tokens=2_500, output_tokens=100)

    def script(messages, tools):
        if any("зупинено" in (m.get("content") or "") for m in messages if m.get("role") == "system"):
            return LLMResponse(content="partial", usage=Usage(input_tokens=10, output_tokens=10))
        return LLMResponse(tool_calls=[tool_call("search_policy", {"query": "добові"}, f"t{len(messages)}")], usage=big)

    r = run(make_agent(settings, script).run("q"))
    assert r.stop_reason == "token_budget" and r.answer == "partial"


def test_identical_calls_loop_guard(settings):
    def script(messages, tools):
        if any("зупинено" in (m.get("content") or "") for m in messages if m.get("role") == "system"):
            return LLMResponse(content="stop")
        return LLMResponse(tool_calls=[tool_call("search_policy", {"query": "добові на Марсі"}, f"x{len(messages)}")])

    r = run(make_agent(settings, script).run("Добові на Марсі?"))
    assert r.stop_reason == "loop_detected"
    assert r.trace.tool_calls == 2  # 3rd/4th identical calls never executed
    assert r.trace.has_event("loop_guard")


def test_invalid_args_go_back_to_model_and_it_recovers(settings):
    script = [
        LLMResponse(tool_calls=[tool_call("get_fx_rate", {"currency": "PLN", "date": "14.10.2026"}, "a")]),
        LLMResponse(tool_calls=[tool_call("get_fx_rate", {"currency": "PLN", "date": "2026-10-14"}, "b")]),
        LLMResponse(content="250 PLN = 2837.50 грн"),
    ]
    agent = make_agent(settings, script)
    r = run(agent.run("250 PLN 14.10.2026 у гривнях?"))
    assert r.stop_reason == "final_answer"
    tool_msgs = [m for m in agent.llm.calls[1]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_msgs[0]["content"])["untrusted_data"]["error"] == "invalid_arguments"


def test_request_timeout(settings):
    import asyncio

    settings.limits.request_timeout_s = 0.2

    class Slow(ScriptedLLM):
        async def chat(self, messages, tools, tool_choice=None):
            await asyncio.sleep(1)
            return LLMResponse(content="late")

    agent = Agent(settings, Slow([]), ToolRegistry([]), today=TODAY)
    r = run(agent.run("q"))
    assert r.stop_reason == "request_timeout" and "неповний" in r.answer


def test_citations_parsed(settings):
    r = run(make_agent(settings, [LLMResponse(content="2000 грн [internal_polozhennia_2025#0002], раніше 1500 (internal_polozhennia_2024#0002)")]).run("q"))
    assert r.citations == ["internal_polozhennia_2024#0002", "internal_polozhennia_2025#0002"]
