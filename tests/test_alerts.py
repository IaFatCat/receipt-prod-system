"""Alert fires once on provider degradation, respects cooldown, resolves; budget alert once per day."""
import asyncio
import json

from api.alerts import AlertManager, file_notifier


def test_llm_degraded_fires_once_and_resolves(tmp_path):
    clock = [0.0]
    fired = []
    am = AlertManager([file_notifier(tmp_path / "alerts.jsonl")], window_s=300, min_requests=5,
                      degraded_ratio=0.2, cooldown_s=900, clock=lambda: clock[0], on_fire=fired.append)

    async def scenario():
        for o in ["ok", "ok", "ok", "ok"]:
            am.record_llm_outcome(o)
        assert not fired  # 4 requests < min_requests
        am.record_llm_outcome("fallback")  # 1/5 = 20% → fire
        assert [a.status for a in fired] == ["firing"]
        for _ in range(5):
            clock[0] += 10
            am.record_llm_outcome("fallback")
        assert len(fired) == 1  # cooldown: no spam
        clock[0] += 400  # old events leave the window
        for _ in range(10):
            am.record_llm_outcome("ok")
        assert [a.status for a in fired] == ["firing", "resolved"]
        await am.drain()

    asyncio.run(scenario())
    lines = [json.loads(x) for x in (tmp_path / "alerts.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [x["status"] for x in lines] == ["firing", "resolved"]
    assert lines[0]["name"] == "llm_provider_degraded" and lines[0]["runbook"]


def test_budget_alert_once_per_key_per_day():
    fired = []
    am = AlertManager([], budget_ratio=0.8, on_fire=fired.append)
    assert am.record_budget("k1", 0.5, "2026-12-07") == []
    assert len(am.record_budget("k1", 0.85, "2026-12-07")) == 1
    assert am.record_budget("k1", 0.95, "2026-12-07") == []
    assert len(am.record_budget("k1", 0.85, "2026-12-08")) == 1
