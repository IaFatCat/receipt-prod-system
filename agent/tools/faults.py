"""Fault injection: FAULTS="[tool:]kind[@n],..."

kinds:  timeout | slow | 429 | 503 | schema | drop
tool:   tool name or * (default *)
@n:     affect only the first n calls of that tool (default: every call)

Examples:
  FAULTS=get_fx_rate:503            -> every get_fx_rate call answers 503
  FAULTS=get_fx_rate:503@1          -> first call 503, retry succeeds
  FAULTS=search_policy:slow         -> sleeps longer than tool timeout (real asyncio timeout fires)
  FAULTS=get_fx_rate:schema         -> field `rate` renamed in the raw response
  FAULTS=add_receipt_to_report:drop -> write succeeds, then connection drops (idempotency test)
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel

from .base import ConnectionDropped, TransientToolError

KINDS = {"timeout", "slow", "429", "503", "schema", "drop"}


class FaultSpec(BaseModel):
    tool: str = "*"
    kind: str
    first_n: int | None = None


def parse_faults(spec: str) -> list[FaultSpec]:
    out: list[FaultSpec] = []
    for raw in filter(None, (p.strip() for p in (spec or "").split(","))):
        first_n = None
        if "@" in raw:
            raw, n = raw.split("@", 1)
            first_n = int(n)
        tool, kind = raw.split(":", 1) if ":" in raw else ("*", raw)
        if kind not in KINDS:
            raise ValueError(f"unknown fault kind {kind!r}; expected one of {sorted(KINDS)}")
        out.append(FaultSpec(tool=tool, kind=kind, first_n=first_n))
    return out


def _rename(obj: Any, field: str) -> Any:
    if isinstance(obj, dict):
        if field in obj:
            obj = dict(obj)
            obj[f"{field}_v2"] = obj.pop(field)
            return obj
        return {k: _rename(v, field) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_rename(x, field) for x in obj]
    return obj


class FaultInjector:
    def __init__(self, spec: str = "", slow_s: float | None = None):
        self.specs = parse_faults(spec)
        self.calls: dict[str, int] = defaultdict(int)
        self.slow_s = slow_s

    def active(self, tool: str) -> list[str]:
        n = self.calls[tool]
        return [
            s.kind
            for s in self.specs
            if s.tool in ("*", tool) and (s.first_n is None or n <= s.first_n)
        ]

    async def run(
        self,
        tool: str,
        call: Callable[[], Awaitable[dict[str, Any]]],
        schema_field: str | None,
        tool_timeout_s: float,
    ) -> tuple[dict[str, Any], list[str]]:
        self.calls[tool] += 1
        kinds = self.active(tool)
        if "timeout" in kinds:
            await asyncio.sleep(0)
            raise TransientToolError("timeout", "simulated timeout (FAULTS)")
        if "429" in kinds:
            raise TransientToolError("429", "HTTP 429 Too Many Requests (FAULTS)")
        if "503" in kinds:
            raise TransientToolError("503", "HTTP 503 Service Unavailable (FAULTS)")
        if "slow" in kinds:
            await asyncio.sleep(self.slow_s if self.slow_s is not None else tool_timeout_s * 2)
        raw = await call()
        if "drop" in kinds:
            raise ConnectionDropped("connection reset after request was sent (FAULTS)")
        if "schema" in kinds and schema_field:
            raw = _rename(raw, schema_field)
        return raw, kinds
