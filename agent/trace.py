"""Structured trace: every LLM call, tool call, guard decision and the stop reason."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .pii import mask_obj, mask_pii

StopReason = Literal[
    "final_answer",
    "max_steps",
    "max_tool_calls",
    "token_budget",
    "cost_budget",
    "request_timeout",
    "loop_detected",
    "llm_error",
]


class TraceEvent(BaseModel):
    t: float = Field(default_factory=time.time)
    type: str
    data: dict[str, Any] = Field(default_factory=dict)


class Trace(BaseModel):
    run_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    question: str = ""
    events: list[TraceEvent] = Field(default_factory=list)
    stop_reason: StopReason | None = None

    # aggregated metrics
    steps: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    @field_validator("question")
    @classmethod
    def _mask_question(cls, v: str) -> str:
        return mask_pii(v)[0]

    @property
    def trace_id(self) -> str:
        return self.run_id

    def add(self, type_: str, **data: Any) -> None:
        # PII never enters the trace: masked here, before any sink (file, log, Langfuse) sees it
        self.events.append(TraceEvent(type=type_, data=mask_obj(data)))

    def stage(self, name: str, started: float, **data: Any) -> float:
        """Record a pipeline stage (guard_in, cache, agent, guard_out...) with its duration; returns now."""
        now = time.perf_counter()
        self.add("stage", name=name, ms=round((now - started) * 1000, 1), **data)
        return now

    def stages(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for e in self.events:
            if e.type == "stage":
                out[e.data["name"]] = out.get(e.data["name"], 0.0) + e.data["ms"]
        return out

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def tools_used(self) -> list[str]:
        return [e.data["name"] for e in self.events if e.type == "tool_call"]

    def has_event(self, type_: str) -> bool:
        return any(e.type == type_ for e in self.events)

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.run_id}.jsonl"
        with path.open("w", encoding="utf-8") as f:
            header = self.model_dump(exclude={"events"})
            f.write(json.dumps({"type": "header", **header}, ensure_ascii=False) + "\n")
            for e in self.events:
                f.write(json.dumps(e.model_dump(), ensure_ascii=False, default=str) + "\n")
        return path
