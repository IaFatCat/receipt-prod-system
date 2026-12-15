"""MCP client side: spawn receipt-registry over stdio and expose its tools to the registry.

Arguments are validated by the SERVER (its schema is what the model sees); responses are
validated HERE against the shared contract (mcp_server/models.py), so FAULTS=schema and real
server drift surface as schema_mismatch in the trace instead of a silent None.
"""
from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, ClassVar

from pydantic import BaseModel, ConfigDict

from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp_server.models import AdvanceReport, ReceiptsPage

from ..config import ROOT, Settings
from .base import AccessDenied, InvalidToolArgs, Tool, ToolContext, ToolFailure, TransientToolError

RESULT_MODELS: dict[str, type[BaseModel]] = {"get_advance_report": AdvanceReport, "find_receipts": ReceiptsPage}
SCHEMA_FIELDS = {"get_advance_report": "trip_end", "find_receipts": "items"}


class PassThroughArgs(BaseModel):
    model_config = ConfigDict(extra="allow")


class McpTool(Tool):
    args_model: ClassVar[type[BaseModel]] = PassThroughArgs
    safe = True  # both registry tools are read-only

    def __init__(self, client: Client, name: str, description: str, input_schema: dict[str, Any]):
        self.client = client
        self.name = name  # type: ignore[misc]
        self._description = description
        self._schema = input_schema
        self.result_model = RESULT_MODELS.get(name)  # type: ignore[misc]
        self.schema_fault_field = SCHEMA_FIELDS.get(name)  # type: ignore[misc]

    @property
    def description(self) -> str:  # served by the MCP server (single source: prompts/tools/*.yaml)
        return self._description

    @property
    def version(self) -> str:
        return "mcp"

    def openai_schema(self) -> dict[str, Any]:
        schema = dict(self._schema)
        schema.pop("title", None)
        return {"type": "function", "function": {"name": self.name, "description": self._description, "parameters": schema}}

    async def raw_call(self, args: BaseModel, ctx: ToolContext) -> dict[str, Any]:
        payload = args.model_dump(exclude_none=True)
        try:
            r = await self.client.call_tool(self.name, payload, read_timeout_seconds=ctx.settings.limits.tool_timeout_s)
        except TimeoutError as e:
            raise TransientToolError("timeout", "MCP read timeout") from e
        except Exception as e:  # transport / protocol problems
            raise TransientToolError("503", f"MCP transport error: {type(e).__name__}: {e}") from e
        if r.is_error:
            text = " ".join(getattr(b, "text", "") for b in r.content)
            if "ACCESS_DENIED" in text:
                raise AccessDenied(text.split("ACCESS_DENIED:", 1)[1].strip())
            if "NOT_FOUND:" in text:
                raise InvalidToolArgs(text.split("NOT_FOUND:", 1)[1].strip())
            if "validation error" in text or "INVALID:" in text:
                raise InvalidToolArgs(text[-600:])
            raise ToolFailure(text[-600:])
        return r.structured_content or {}


@asynccontextmanager
async def mcp_tools(s: Settings) -> AsyncIterator[list[McpTool]]:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server.server"],
        cwd=str(ROOT),
        env={
            "RECEIPT_MCP_CALLER": s.caller_id,  # identity set by the host, never by the model
            "MCP_DB_PATH": str(s.mcp_db_path),
            "PYTHONPATH": str(ROOT),
            "PYTHONIOENCODING": "utf-8",
            **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if "SYSTEMROOT" in os.environ else {}),
        },
    )
    async with Client(params, read_timeout_seconds=s.limits.tool_timeout_s) as client:
        listed = await client.list_tools()
        yield [McpTool(client, t.name, t.description or "", t.input_schema) for t in listed.tools]
