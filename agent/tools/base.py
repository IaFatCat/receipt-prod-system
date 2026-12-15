"""Tool contract: one narrow job, Pydantic args, Pydantic result schema, description from prompts/."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

from pydantic import BaseModel

from ..config import Settings
from ..prompts import tool_description
from ..trace import Trace

class PendingConfirmation(BaseModel):
    """Returned by a non-interactive confirmer (API): the action is parked for a human, NOT executed.
    The human approves via POST /v1/confirmations/{confirmation_id}; then CODE executes the stored args."""

    confirmation_id: str
    expires_in_s: int


# (tool_name, validated_args) -> approved? | parked for a human
Confirmer = Callable[[str, dict[str, Any]], Awaitable["bool | PendingConfirmation"]]


async def deny_all(_name: str, _args: dict[str, Any]) -> bool:
    return False


async def approve_all(_name: str, _args: dict[str, Any]) -> bool:
    return True


# ---- errors a tool may raise -------------------------------------------------------------
class ToolFailure(Exception):
    code = "tool_error"
    retryable = False


class TransientToolError(ToolFailure):
    """429 / 503 / timeout — retried automatically only for SAFE tools."""

    code = "service_unavailable"
    retryable = True

    def __init__(self, kind: str, message: str = ""):
        self.kind = kind
        super().__init__(message or kind)


class ConnectionDropped(ToolFailure):
    """Connection lost AFTER the request was sent: outcome unknown."""

    code = "connection_lost"


class AccessDenied(ToolFailure):
    code = "access_denied"


class InvalidToolArgs(ToolFailure):
    """Domain-level validation the schema can't express (date in future, etc.)."""

    code = "invalid_arguments"


@dataclass
class ToolContext:
    settings: Settings
    trace: Trace
    confirmer: Confirmer = deny_all
    user_texts: list[str] = field(default_factory=list)  # what the HUMAN actually wrote (provenance)


class Tool:
    name: ClassVar[str]
    args_model: ClassVar[type[BaseModel]]
    result_model: ClassVar[type[BaseModel] | None] = None
    safe: ClassVar[bool] = True  # read-only + idempotent → can be retried with backoff
    side_effect: ClassVar[bool] = False  # changes the world → human confirmation in code
    # top-level (or list-item) field renamed by FAULTS=schema to simulate an API format change
    schema_fault_field: ClassVar[str | None] = None
    timeout_s: float | None = None  # per-tool override of Limits.tool_timeout_s (e.g. CPU reranker)

    @property
    def description(self) -> str:
        return tool_description(self.name).text

    @property
    def version(self) -> str:
        return tool_description(self.name).version

    def openai_schema(self) -> dict[str, Any]:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": schema},
        }

    async def raw_call(self, args: BaseModel, ctx: ToolContext) -> dict[str, Any]:
        """Return the RAW response (as an external API would). Validated by the registry."""
        raise NotImplementedError

    def to_model_view(self, result: BaseModel | dict[str, Any]) -> dict[str, Any]:
        """What the LLM sees after validation (can be narrower than the raw response)."""
        return result.model_dump(mode="json") if isinstance(result, BaseModel) else result
