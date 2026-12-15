"""Grounding gate (agent/grounding.py): rules-claims without documents are caught in CODE, not by the prompt.

Each test reproduces a failure seen on the block-3 holdout set (REPORT §5.1 of block 3)."""
import json

from agent.grounding import LLMDraftClassifier, Verdict, heuristic_verdict
from agent.llm import LLMError, LLMResponse, ScriptedLLM, tool_call
from agent.loop import Agent
from agent.tools.faults import FaultInjector
from agent.tools.fx_rate import FxRateTool
from agent.tools.registry import ToolRegistry

from .conftest import TODAY, run, search_tool

CITED = "Ліміт на проживання — 2000 грн за ніч [internal_polozhennia_2025#0002]."


class FakeClassifier:
    """Deterministic stand-in for the LLM classifier: rules-claims = mentions of policy / money."""

    def __init__(self):
        self.calls: list[str] = []

    async def __call__(self, question, draft):
        self.calls.append(draft)
        return heuristic_verdict(question, draft)


def make(settings, script, classifier=None):
    settings.grounding_gate = True
    tools = [search_tool(settings), FxRateTool()]
    llm = ScriptedLLM(script)
    return Agent(settings, llm, ToolRegistry(tools, FaultInjector("")), today=TODAY,
                 classifier=classifier or FakeClassifier()), llm


def gate_actions(trace):
    return [e.data["action"] for e in trace.events if e.type == "grounding_gate"]


def test_rules_answer_without_search_is_discarded_and_code_searches(settings):
    """holdout: "Згідно з політикою компанії…" with no search_policy call (10 of 30 runs)."""
    script = [
        LLMResponse(content="Згідно з політикою компанії компенсують пальне в межах встановлених норм."),
        LLMResponse(content=CITED),
    ]
    agent, llm = make(settings, script)
    events = []

    async def on_event(e):
        events.append(e)

    r = run(agent.run("Який ліміт на готель?", on_event=on_event))
    assert gate_actions(r.trace) == ["force_search"]
    assert r.trace.tools_used() == ["search_policy"]  # executed by code, with the user's question
    forced = [e for e in r.trace.events if e.type == "tool_call"][0]
    assert json.loads(forced.data["arguments"])["query"] == "Який ліміт на готель?"
    assert r.answer == CITED and "політикою компанії" not in r.answer
    assert {"type": "retract"} in events  # the streamed draft is withdrawn on the client
    second_call = llm.calls[1]["messages"]
    assert any(m["role"] == "tool" for m in second_call)  # the model answers from search results
    assert not any("пальне" in (m.get("content") or "") for m in second_call)  # the draft is not re-fed
    assert any(e.type == "grounding_final" and e.data["grounded"] for e in r.trace.events)


def test_small_talk_and_action_results_pass_untouched(settings):
    agent, llm = make(settings, [LLMResponse(content="Привіт! Чим допомогти?")])
    r = run(agent.run("Привіт"))
    assert r.answer == "Привіт! Чим допомогти?" and r.trace.tool_calls == 0
    assert gate_actions(r.trace) == [] and len(llm.calls) == 1


def test_searched_but_uncited_gets_one_repair(settings):
    """holdout: answers with no [chunk_id] (15 of 30)."""
    script = [
        LLMResponse(tool_calls=[tool_call("search_policy", {"query": "ліміт готель"}, "s1")]),
        LLMResponse(content="Ліміт на готель 2000 грн за ніч згідно з положенням."),
        LLMResponse(content=CITED),
    ]
    agent, llm = make(settings, script)
    r = run(agent.run("Скільки можна за готель?"))
    assert gate_actions(r.trace) == ["cite_repair"]
    assert r.answer == CITED
    assert "ПЕРЕВІРКА" in llm.calls[2]["messages"][-1]["content"]


def test_fabricated_citation_triggers_repair(settings):
    script = [
        LLMResponse(tool_calls=[tool_call("search_policy", {"query": "ліміт готель"}, "s1")]),
        LLMResponse(content="Виписку приймуть [mfu_59#0022]."),  # not among retrieved chunks
        LLMResponse(content=CITED),
    ]
    agent, llm = make(settings, script)
    r = run(agent.run("Приймуть виписку банку замість чека?"))
    assert gate_actions(r.trace) == ["cite_repair"]
    assert "mfu_59#0022" in llm.calls[2]["messages"][-1]["content"]


def test_still_unsupported_after_corrections_is_marked_not_hidden(settings):
    script = [
        LLMResponse(content="Згідно з політикою добові 5000 грн."),
        LLMResponse(content="Добові 5000 грн згідно з політикою."),
        LLMResponse(content="Добові 5000 грн згідно з політикою."),
    ]
    agent, _ = make(settings, script)
    r = run(agent.run("Які добові?"))
    assert gate_actions(r.trace) == ["force_search", "cite_repair"]
    assert "не вдалося знайти підтвердження" in r.answer
    assert any(e.type == "grounding_final" and e.data["grounded"] is False for e in r.trace.events)


def test_honest_not_found_after_force_is_accepted(settings):
    class Clf(FakeClassifier):
        async def __call__(self, question, draft):
            self.calls.append(draft)
            return Verdict(needs_sources="немає" not in draft, reason="")

    script = [LLMResponse(content="Депозит включайте у звіт за політикою."),
              LLMResponse(content="У документах про депозит за оренду авто нічого немає.")]
    agent, _ = make(settings, script, Clf())
    r = run(agent.run("Депозит за оренду авто включати?"))
    assert gate_actions(r.trace) == ["force_search"] and "нічого немає" in r.answer
    assert "Примітка" not in r.answer


def test_gate_off_keeps_old_behaviour(settings):
    agent, _ = make(settings, [LLMResponse(content="Згідно з політикою компанії так.")])
    agent.classifier = None
    r = run(agent.run("Компенсують?"))
    assert r.answer == "Згідно з політикою компанії так." and r.trace.tool_calls == 0


def test_classifier_is_not_an_agent_step_but_its_cost_is_counted(settings):
    llm_clf = ScriptedLLM([LLMResponse(content='{"needs_sources": false, "reason": "вітання"}')])
    agent, _ = make(settings, [LLMResponse(content="Привіт!")], LLMDraftClassifier(llm_clf))
    r = run(agent.run("Привіт"))
    assert r.trace.steps == 1
    assert any(e.type == "llm_call" and e.data["phase"] == "grounding" for e in r.trace.events)
    assert any(e.type == "grounding_check" and e.data["by"] == "llm" for e in r.trace.events)


def test_llm_classifier_falls_back_to_heuristic():
    bad_json = LLMDraftClassifier(ScriptedLLM([LLMResponse(content="так, потребує")]))
    down = LLMDraftClassifier(ScriptedLLM([LLMError("503", kind="5xx")]))
    v1 = run(bad_json("q", "Ліміт 2000 грн"))
    v2 = run(down("q", "Привіт"))
    assert v1.by == "heuristic" and v1.needs_sources
    assert v2.by == "heuristic" and not v2.needs_sources


def test_heuristic_catches_holdout_phrasings():
    for draft in ("Згідно з політикою компанії, компенсація витрат на паливо здійснюється в межах норм.",
                  "Витрати у звіті потрібно рахувати за курсом НБУ на дату операції. Це правило закріплене в політиці.",
                  "Звіт подається протягом 5 робочих днів, штрафи не передбачені.",
                  "Виписка з банківського рахунку може бути прийнята як підтвердження витрат."):
        assert heuristic_verdict("q", draft).needs_sources, draft
    for draft in ("Привіт! Чим допомогти?", "15% від 2400 — це 360.", "Вкажіть, будь ласка, номер звіту."):
        assert not heuristic_verdict("q", draft).needs_sources, draft


# ---- through the API pipeline (streaming + cache) -----------------------------------------------
def test_api_stream_retracts_ungrounded_draft_and_answers_from_documents(settings, api_settings):
    from api.redis_store import MemoryRedis
    from api.schemas import AskRequest
    from api.service import AgentService
    from agent.trace import Trace
    import asyncio

    from .conftest import principal

    settings.grounding_gate = True

    def script(messages, tools):
        if messages[0]["content"].startswith("Ти — контролер"):  # the gate's classifier (LLMDraftClassifier)
            draft = json.loads(messages[1]["content"])["answer"]
            return LLMResponse(content=json.dumps({"needs_sources": "грн" in draft, "reason": "t"}))
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if not tool_msgs:
            return LLMResponse(content="Згідно з політикою компанії ліміт 1800 грн.")  # no search, made up
        hits = json.loads(tool_msgs[-1]["content"])["untrusted_data"]["hits"]
        return LLMResponse(content=f"Ліміт — 2000 грн за ніч [{hits[0]['chunk_id']}].")  # answers from results

    svc = AgentService(settings, api_settings, MemoryRedis(), llm=ScriptedLLM(script), use_mcp=False, warm=False)
    events = []

    async def emit(kind, data):
        events.append((kind, data))

    async def go():
        await svc.start()
        try:
            return await svc.handle(principal(api_settings), AskRequest(question="скільки можна за готель за ніч?"),
                                    Trace(question="q"), emit=emit)
        finally:
            await svc.close()

    r = asyncio.run(go())
    kinds = [k for k, _ in events]
    assert "retract" in kinds and r.answer.startswith("Ліміт — 2000 грн") and "Примітка" not in r.answer
    assert len(r.citations) == 1 and "ungrounded_answer" not in r.guardrails
    streamed_after = "".join(d.get("text", "") for k, d in events[kinds.index("retract"):] if k == "token")
    assert "1800" not in streamed_after
