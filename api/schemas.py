"""Request/response contracts. Invalid input → 422 from FastAPI (never 500)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # unknown fields (e.g. "caller_id": "emp-003") → 422

    question: str = Field(..., min_length=2, max_length=2000, description="Питання користувача (те, що він написав сам)")
    session_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_\-]{1,64}$",
                                   description="Багатокрокова розмова; відповіді з сесією не кешуються")
    context_text: str | None = Field(None, max_length=8000,
                                     description="Недовірений текст (OCR чека, тікет). Не є джерелом для дій.")


class PendingAction(BaseModel):
    confirmation_id: str
    tool: str
    args: dict[str, Any]
    expires_in_s: int


class Usage(BaseModel):
    steps: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class AskResponse(BaseModel):
    trace_id: str
    answer: str
    citations: list[str] = Field(default_factory=list)
    stop_reason: str
    cached: bool = False
    model: str | None = None
    fallback_used: bool = False
    degraded: bool = False  # partial result (budget / step limit / loop guard) — said so in the answer
    pending_actions: list[PendingAction] = Field(default_factory=list)
    guardrails: list[str] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    latency_ms: float = 0.0


class ErrorResponse(BaseModel):
    error: str
    message: str
    trace_id: str | None = None
    retry_after_s: int | None = None
    details: Any | None = None


JobStatusName = Literal["queued", "running", "done", "failed"]


class JobAccepted(BaseModel):
    job_id: str
    status: JobStatusName = "queued"
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    status: JobStatusName
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    result: AskResponse | None = None
    error: ErrorResponse | None = None


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: bool


class ConfirmResponse(BaseModel):
    confirmation_id: str
    status: Literal["executed", "already_exists", "rejected_by_user"]
    tool: str
    result: dict[str, Any] | None = None
    trace_id: str


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    redis: bool
    models: list[str]
    circuit_open: list[str] = Field(default_factory=list)
    rag_backend: str
    version: str
