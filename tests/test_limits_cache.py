"""Rate limit (INCR+EXPIRE NX in one transaction), daily budget, cache key/cacheability.
Runs against MemoryRedis and, in CI, against a real Redis (REDIS_TEST_URL)."""
import asyncio
import uuid
from datetime import date, datetime, timezone

import pytest

from api import limits as lim
from api.cache import cache_key, is_cacheable, normalize_question
from api.redis_store import connect

from .conftest import redis_backends


@pytest.fixture(params=redis_backends())
def redis_url(request):
    return request.param


def _run(url, fn):
    async def go():
        r = connect(url)
        try:
            return await fn(r)
        finally:
            await r.aclose()
    return asyncio.run(go())


def test_rate_limit_429_with_retry_after(redis_url):
    kid = "t" + uuid.uuid4().hex[:8]

    async def fn(r):
        out = [await lim.check_rate(r, kid, limit=3, window_s=60, now=1_000_020.0) for _ in range(5)]
        return out

    out = _run(redis_url, fn)
    assert [d.allowed for d in out] == [True, True, True, False, False]
    assert out[3].count == 4 and 0 < out[3].retry_after_s <= 60


def test_expire_nx_spam_does_not_push_reset(redis_url):
    """A client in a loop must not keep the window open forever: TTL is set once per window."""
    kid = "t" + uuid.uuid4().hex[:8]

    async def fn(r):
        first = await lim.check_rate(r, kid, limit=100, window_s=60, now=2_000_000.0)
        await asyncio.sleep(1.1)
        later = await lim.check_rate(r, kid, limit=100, window_s=60, now=2_000_000.0)
        return first.retry_after_s, later.retry_after_s

    a, b = _run(redis_url, fn)
    assert b < a


def test_daily_budget(redis_url):
    kid = "t" + uuid.uuid4().hex[:8]
    now = datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc)

    async def fn(r):
        await lim.charge(r, kid, 0.6, 1000, now=now)
        s1 = await lim.budget_state(r, kid, 1.0, 10_000, now=now)
        await lim.charge(r, kid, 0.5, 1000, now=now)
        s2 = await lim.budget_state(r, kid, 1.0, 10_000, now=now)
        return s1, s2

    s1, s2 = _run(redis_url, fn)
    assert not s1.exhausted and abs(s1.usd_left - 0.4) < 1e-9
    assert s2.exhausted and s2.retry_after_s == 2 * 3600 and s2.tokens_used == 2000


def test_cache_key_depends_on_everything_the_answer_depends_on(monkeypatch):
    base = dict(model="m", temperature=0.0, groups=["all"], corpus_fp="c1", today=date(2026, 12, 7))
    k = cache_key("Ліміт на готель?", **base)
    assert k == cache_key("  ліміт   НА готель ", **base)  # normalised
    assert k != cache_key("Ліміт на готель?", **{**base, "groups": ["all", "accounting"]})  # access scope
    assert k != cache_key("Ліміт на готель?", **{**base, "model": "m2"})
    assert k != cache_key("Ліміт на готель?", **{**base, "corpus_fp": "c2"})
    import api.cache as c

    monkeypatch.setattr(c, "prompt_versions", lambda: {"system": "9.9.9"})
    assert k != cache_key("Ліміт на готель?", **base)  # prompt bump → new key


def test_normalize_apostrophes():
    assert normalize_question("Об’єкт") == normalize_question("об'єкт") == normalize_question("ОБʼЄКТ")


@pytest.mark.parametrize("kw,ok", [
    (dict(stop_reason="final_answer", tools_used=["search_policy"]), True),
    (dict(stop_reason="final_answer", tools_used=[]), True),
    (dict(stop_reason="max_steps", tools_used=["search_policy"]), False),
    (dict(stop_reason="final_answer", tools_used=["search_policy", "find_receipts"]), False),
    (dict(stop_reason="final_answer", tools_used=["add_receipt_to_report"]), False),
    (dict(stop_reason="final_answer", tools_used=[], fallback=True), False),
    (dict(stop_reason="final_answer", tools_used=[], has_session=True), False),
    (dict(stop_reason="final_answer", tools_used=[], guardrail_flags=["citation_removed"]), False),
])
def test_is_cacheable(kw, ok):
    args = dict(fallback=False, faults=False, has_session=False, has_context=False, guardrail_flags=[]) | kw
    assert is_cacheable(**args)[0] is ok
