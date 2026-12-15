"""Contract shared by the MCP server and the agent-side proxy (response schemas)."""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

Status = Literal["open", "submitted", "closed"]


class AdvanceReport(BaseModel):
    report_id: str
    employee_id: str
    destination: str
    trip_start: date
    trip_end: date
    advance_uah: float = Field(..., ge=0)
    status: Status
    receipts_count: int
    receipts_total_uah: float


class Receipt(BaseModel):
    fiscal_number: str
    employee_id: str
    receipt_date: date
    amount: float
    currency: str
    category: str
    seller: str
    report_id: str | None = None


class ReceiptsPage(BaseModel):
    items: list[Receipt]
    page: int
    total_pages: int
    total: int
