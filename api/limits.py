"""Per-key rate limit and daily budget, both in Redis (shared by every API process/container).

Rate limit — fixed window, ONE MULTI/EXEC transaction:
    INCR rl:{key}:{window}        → n
    EXPIRE rl:{key}:{window} 60 NX → TTL set only by the first request of the window, so a client
                                     hammering in a loop cannot keep pushing the reset forward
    TTL rl:{key}:{window}         → Retry-After
  If the process dies between INCR and EXPIRE without a transaction, the key would never expire and the
  client would be locked out forever — that is why the three commands go in one transaction.

Daily budget — $ and tokens per key per UTC day:
  check before the run (GET both counters; also lowers the per-request $ cap to what is left),
  charge after the run (INCRBYFLOAT/INCRBY + EXPIRE in one transaction).
  Concurrent requests can overshoot by at most MAX_CONCURRENCY × AGENT_MAX_COST_USD — bounded by design.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel


class RateDecision(BaseModel):
    allowed: bool
    count: int
    limit: int
    retry_after_s: int


class BudgetState(BaseModel):
    usd_used: float
    tokens_used: int
    usd_limit: float
    tokens_limit: int
    retry_after_s: int  # seconds to the next UTC midnight

    @property
    def exhausted(self) -> bool:
        return self.usd_used >= self.usd_limit or self.tokens_used >= self.tokens_limit

    @property
    def usd_left(self) -> float:
        return max(0.0, self.usd_limit - self.usd_used)

    @property
    def ratio(self) -> float:
        return max(self.usd_used / self.usd_limit if self.usd_limit else 0.0,
                   self.tokens_used / self.tokens_limit if self.tokens_limit else 0.0)


async def check_rate(redis: Any, key_id: str, limit: int, window_s: int = 60, now: float | None = None) -> RateDecision:
    ts = now if now is not None else datetime.now(timezone.utc).timestamp()
    k = f"rl:{key_id}:{int(ts // window_s)}"
    pipe = redis.pipeline(transaction=True)
    pipe.incr(k)
    pipe.expire(k, window_s, nx=True)
    pipe.ttl(k)
    n, _, ttl = await pipe.execute()
    retry = int(ttl) if ttl and int(ttl) > 0 else window_s
    return RateDecision(allowed=int(n) <= limit, count=int(n), limit=limit, retry_after_s=retry)


def _day(now: datetime | None = None) -> tuple[str, int]:
    now = now or datetime.now(timezone.utc)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return now.strftime("%Y-%m-%d"), max(1, int((midnight - now).total_seconds()))


async def budget_state(redis: Any, key_id: str, usd_limit: float, tokens_limit: int,
                       now: datetime | None = None) -> BudgetState:
    day, retry = _day(now)
    usd, tok = await redis.mget(f"budget:{key_id}:{day}:usd", f"budget:{key_id}:{day}:tok")
    return BudgetState(usd_used=float(usd or 0), tokens_used=int(tok or 0), usd_limit=usd_limit,
                       tokens_limit=tokens_limit, retry_after_s=retry)


async def charge(redis: Any, key_id: str, usd: float, tokens: int, now: datetime | None = None) -> None:
    if usd <= 0 and tokens <= 0:
        return
    day, _ = _day(now)
    ku, kt = f"budget:{key_id}:{day}:usd", f"budget:{key_id}:{day}:tok"
    pipe = redis.pipeline(transaction=True)
    pipe.incrbyfloat(ku, float(usd))
    pipe.incrby(kt, int(tokens))
    pipe.expire(ku, 2 * 86_400)
    pipe.expire(kt, 2 * 86_400)
    await pipe.execute()
