"""Redis connection. REDIS_URL=redis://... → redis.asyncio (compose, CI service container);
REDIS_URL=memory:// → MemoryRedis, an in-process stand-in for a single-process dev run on the Windows VPS
(no Docker there). MemoryRedis implements only the commands this service uses, with Redis semantics
(atomic MULTI pipelines, EXPIRE NX, TTL -1/-2); CI runs the same tests against a real Redis too.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any


class MemoryRedis:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._exp: dict[str, float] = {}
        self._lock = asyncio.Lock()

    # -- internals (call with the lock held) -------------------------------------------------
    def _alive(self, k: str) -> bool:
        exp = self._exp.get(k)
        if exp is not None and time.monotonic() >= exp:
            self._data.pop(k, None)
            self._exp.pop(k, None)
        return k in self._data

    def _get(self, k: str) -> Any:
        return self._data[k] if self._alive(k) else None

    def _incrbyfloat(self, k: str, by: float) -> float:
        v = float(self._get(k) or 0) + float(by)
        self._data[k] = repr(v)
        return v

    def _incrby(self, k: str, by: int) -> int:
        v = int(self._get(k) or 0) + int(by)
        self._data[k] = str(v)
        return v

    def _expire(self, k: str, seconds: int, nx: bool = False) -> bool:
        if not self._alive(k):
            return False
        if nx and k in self._exp:
            return False
        self._exp[k] = time.monotonic() + seconds
        return True

    def _ttl(self, k: str) -> int:
        if not self._alive(k):
            return -2
        exp = self._exp.get(k)
        return -1 if exp is None else max(0, int(round(exp - time.monotonic())))

    def _set(self, k: str, v: Any, ex: int | None = None, nx: bool = False) -> bool | None:
        if nx and self._alive(k):
            return None
        self._data[k] = v if isinstance(v, (str, bytes)) else str(v)
        self._exp.pop(k, None)
        if ex:
            self._exp[k] = time.monotonic() + ex
        return True

    # -- public async API (subset of redis.asyncio.Redis) ------------------------------------
    async def ping(self) -> bool:
        return True

    async def get(self, k: str) -> Any:
        async with self._lock:
            return self._get(k)

    async def set(self, k: str, v: Any, ex: int | None = None, nx: bool = False) -> bool | None:
        async with self._lock:
            return self._set(k, v, ex, nx)

    async def getdel(self, k: str) -> Any:
        async with self._lock:
            v = self._get(k)
            self._data.pop(k, None)
            self._exp.pop(k, None)
            return v

    async def delete(self, *keys: str) -> int:
        async with self._lock:
            n = 0
            for k in keys:
                if self._alive(k):
                    n += 1
                self._data.pop(k, None)
                self._exp.pop(k, None)
            return n

    async def incr(self, k: str) -> int:
        async with self._lock:
            return self._incrby(k, 1)

    async def incrby(self, k: str, by: int) -> int:
        async with self._lock:
            return self._incrby(k, by)

    async def incrbyfloat(self, k: str, by: float) -> float:
        async with self._lock:
            return self._incrbyfloat(k, by)

    async def expire(self, k: str, seconds: int, nx: bool = False) -> bool:
        async with self._lock:
            return self._expire(k, seconds, nx)

    async def ttl(self, k: str) -> int:
        async with self._lock:
            return self._ttl(k)

    async def mget(self, *keys: str) -> list[Any]:
        async with self._lock:
            return [self._get(k) for k in keys]

    async def sadd(self, k: str, *members: str) -> int:
        async with self._lock:
            s = self._get(k) or set()
            before = len(s)
            s = set(s) | set(members)
            self._data[k] = s
            return len(s) - before

    async def srem(self, k: str, *members: str) -> int:
        async with self._lock:
            s = set(self._get(k) or set())
            before = len(s)
            s -= set(members)
            self._data[k] = s
            return before - len(s)

    async def smembers(self, k: str) -> set[str]:
        async with self._lock:
            return set(self._get(k) or set())

    def pipeline(self, transaction: bool = True) -> "_MemoryPipeline":
        return _MemoryPipeline(self)

    async def aclose(self) -> None:
        return None


class _MemoryPipeline:
    """Queues commands; execute() runs them under one lock = atomic, like MULTI/EXEC."""

    def __init__(self, r: MemoryRedis):
        self.r = r
        self.ops: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str):
        def queue(*args, **kwargs):
            self.ops.append((name, args, kwargs))
            return self
        return queue

    async def execute(self) -> list[Any]:
        async with self.r._lock:
            out = []
            for name, args, kwargs in self.ops:
                if name == "incr":
                    out.append(self.r._incrby(args[0], 1))
                elif name == "incrby":
                    out.append(self.r._incrby(*args))
                elif name == "incrbyfloat":
                    out.append(self.r._incrbyfloat(*args))
                elif name == "expire":
                    out.append(self.r._expire(*args, **kwargs))
                elif name == "ttl":
                    out.append(self.r._ttl(*args))
                elif name == "get":
                    out.append(self.r._get(*args))
                elif name == "set":
                    out.append(self.r._set(*args, **kwargs))
                else:
                    raise NotImplementedError(f"MemoryRedis pipeline: {name}")
            self.ops = []
            return out

    async def __aenter__(self) -> "_MemoryPipeline":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.ops = []


def connect(url: str) -> Any:
    if url.startswith("memory://"):
        return MemoryRedis()
    import redis.asyncio as aioredis

    return aioredis.from_url(url, decode_responses=True, socket_timeout=2.0, socket_connect_timeout=2.0,
                             health_check_interval=30)
