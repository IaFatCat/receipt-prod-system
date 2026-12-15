"""get_fx_rate: NBU official rate. Raw response mirrors the real NBU API
(https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?valcode=USD&date=YYYYMMDD&json),
so FAULTS=schema (rename `rate`) is a realistic "API changed format" case."""
from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
import datetime as dt
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .base import InvalidToolArgs, Tool, ToolContext, TransientToolError

# Deterministic fixture for evals (FX_SOURCE=fixture). Not real rates.
FIXTURE = {"USD": 41.50, "EUR": 48.30, "PLN": 11.35, "GBP": 55.10, "CZK": 1.93}
_NAMES = {"USD": "Долар США", "EUR": "Євро", "PLN": "Злотий", "GBP": "Фунт стерлінгів", "CZK": "Чеська крона"}


class FxArgs(BaseModel):
    currency: str = Field(..., pattern=r"^[A-Z]{3}$", description="ISO 4217, напр. EUR")
    date: dt.date

    @field_validator("currency", mode="before")
    @classmethod
    def up(cls, v: Any) -> Any:
        return v.upper().strip() if isinstance(v, str) else v


class NbuRate(BaseModel):
    """Schema of the NBU response item — response is validated against it."""

    cc: str
    rate: float = Field(..., gt=0)
    exchangedate: str


class FxView(BaseModel):
    currency: str
    date: str
    rate: float
    source: str = "НБУ"


class FxRateTool(Tool):
    name = "get_fx_rate"
    args_model = FxArgs
    result_model = NbuRate
    safe = True
    schema_fault_field = "rate"

    def __init__(self, source: str = "fixture"):
        self.source = source

    async def raw_call(self, args: FxArgs, ctx: ToolContext) -> dict[str, Any]:
        if args.date > dt.date.today():
            raise InvalidToolArgs(f"Дата {args.date} у майбутньому — курсу ще немає.")
        if args.currency == "UAH":
            raise InvalidToolArgs("Чек уже в гривнях — конвертація не потрібна.")
        if self.source == "nbu":
            return await asyncio.to_thread(self._fetch_nbu, args)
        if args.currency not in FIXTURE:
            raise InvalidToolArgs(f"Невідома валюта {args.currency}.")
        return {
            "r030": 0,
            "txt": _NAMES[args.currency],
            "rate": FIXTURE[args.currency],
            "cc": args.currency,
            "exchangedate": args.date.strftime("%d.%m.%Y"),
        }

    @staticmethod
    def _fetch_nbu(args: FxArgs) -> dict[str, Any]:
        url = (
            "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange"
            f"?valcode={args.currency}&date={args.date:%Y%m%d}&json"
        )
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                raise TransientToolError(str(e.code)) from e
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            raise TransientToolError("timeout", str(e)) from e
        if not data:
            raise InvalidToolArgs(f"НБУ не має курсу {args.currency} на {args.date}.")
        return data[0]

    def to_model_view(self, result: NbuRate) -> dict[str, Any]:  # type: ignore[override]
        d = datetime.strptime(result.exchangedate, "%d.%m.%Y").date()
        return FxView(currency=result.cc, date=d.isoformat(), rate=result.rate).model_dump()
