"""Fallback chain + circuit breaker + LLM_FAULTS (provider outage on demand)."""
import asyncio

import pytest

from agent.llm import CircuitBreaker, FallbackLLM, FaultyLLM, LLMError, LLMResponse, ScriptedLLM


def down(model="primary", kind="5xx"):
    return ScriptedLLM(lambda m, t: (_ for _ in ()).throw(LLMError("503", kind=kind)), model=model)


def test_fallback_answers_when_primary_fails():
    events = []
    llm = FallbackLLM([down(), ScriptedLLM([LLMResponse(content="ok")], model="backup")], observer=events.append)
    r = asyncio.run(llm.chat([], None))
    assert r.content == "ok" and r.fallback_from == "primary" and r.model == "backup"
    kinds = [(e["event"], e.get("model"), e.get("outcome")) for e in events]
    assert ("llm_call", "primary", "5xx") in kinds and ("llm_call", "backup", "ok") in kinds
    assert any(e["event"] == "llm_fallback" for e in events)


def test_breaker_skips_primary_after_threshold():
    clock = [0.0]
    br = CircuitBreaker(threshold=2, cooldown_s=30, clock=lambda: clock[0])
    primary = down()
    backup = ScriptedLLM(lambda m, t: LLMResponse(content="b"), model="backup")
    llm = FallbackLLM([primary, backup], br)
    for _ in range(4):
        asyncio.run(llm.chat([], None))
    assert len(primary.calls) == 2  # 3rd and 4th went straight to the fallback
    clock[0] = 31  # half-open: one trial call
    asyncio.run(llm.chat([], None))
    assert len(primary.calls) == 3


def test_all_models_fail():
    with pytest.raises(LLMError) as e:
        asyncio.run(FallbackLLM([down("a"), down("b", "timeout")]).chat([], None))
    assert e.value.kind == "all_failed"


def test_llm_faults_spec():
    ok = ScriptedLLM(lambda m, t: LLMResponse(content="x"), model="p")
    f = FaultyLLM(ok, "primary", "primary:503@2")
    for _ in range(2):
        with pytest.raises(LLMError):
            asyncio.run(f.chat([], None))
    assert asyncio.run(f.chat([], None)).content == "x"  # recovers after the first 2 calls
    assert asyncio.run(FaultyLLM(ok, "fallback", "primary:503").chat([], None)).content == "x"
