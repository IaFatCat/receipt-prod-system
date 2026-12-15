"""API-layer settings (env / .env). Agent settings stay in agent/config.py."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from pydantic import BaseModel, Field

from agent.config import ROOT


class Principal(BaseModel):
    """Who is calling. Derived from the API key ONLY — never from the request body or the model."""

    key_id: str  # sha256(key)[:12] — what goes into Redis keys, logs, metrics (never the raw key)
    caller_id: str  # employee id → MCP scope + RAG access groups
    groups: list[str] = Field(default_factory=lambda: ["all"])
    admin: bool = False


def key_id(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def parse_api_keys(spec: str) -> dict[str, Principal]:
    """API_KEYS="<key>:<caller_id>:<group,group>[:admin];<key2>:..."  e.g.
    "dev-emp001-key:emp-001:all;dev-acc-key:emp-003:all,accounting:admin" """
    out: dict[str, Principal] = {}
    for entry in filter(None, (e.strip() for e in (spec or "").split(";"))):
        parts = entry.split(":")
        if len(parts) < 2:
            raise ValueError(f"API_KEYS entry must be key:caller[:groups[:admin]], got {entry[:6]}…")
        raw, caller = parts[0], parts[1]
        groups = [g for g in (parts[2].split(",") if len(parts) > 2 and parts[2] else ["all"]) if g]
        out[raw] = Principal(key_id=key_id(raw), caller_id=caller, groups=groups,
                             admin=len(parts) > 3 and parts[3] == "admin")
    return out


def _f(name: str, default: str) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: str) -> int:
    return int(os.environ.get(name, default))


class ApiSettings(BaseModel):
    redis_url: str = "memory://"
    api_keys: dict[str, Principal] = Field(default_factory=dict)

    rate_limit_per_min: int = 30  # requests / key / minute (INCR+EXPIRE NX in one MULTI)
    daily_budget_usd: float = 1.0  # $ / key / day (UTC)
    daily_budget_tokens: int = 500_000  # tokens / key / day
    max_concurrency: int = 8  # agent runs in flight per process (LLM + CPU reranker are the bottleneck)
    queue_timeout_s: float = 20.0  # wait for a slot, then 503 + Retry-After

    cache_ttl_s: int = 3600
    session_ttl_s: int = 86_400
    job_ttl_s: int = 86_400
    confirmation_ttl_s: int = 900

    traces_dir: Path = ROOT / "traces"
    alerts_log: Path = ROOT / "data" / "alerts.jsonl"
    log_file: Path | None = None

    # alerting
    alert_window_s: int = 300
    alert_min_requests: int = 5
    alert_llm_degraded_ratio: float = 0.2
    alert_cooldown_s: int = 900
    alert_budget_ratio: float = 0.8
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    alert_webhook_url: str = ""

    output_url_allowlist: list[str] = Field(default_factory=lambda: ["bank.gov.ua", "tax.gov.ua", "zakon.rada.gov.ua"])
    mcp_enabled: bool = True  # registry tools over MCP stdio; MCP_ENABLED=0 in API tests
    max_question_chars: int = 2000
    max_context_chars: int = 8000

    @classmethod
    def from_env(cls, **overrides) -> "ApiSettings":
        log_file = os.environ.get("LOG_FILE", "").strip()
        s = cls(
            redis_url=os.environ.get("REDIS_URL", "memory://"),
            api_keys=parse_api_keys(os.environ.get("API_KEYS", "")),
            rate_limit_per_min=_i("RATE_LIMIT_PER_MIN", "30"),
            daily_budget_usd=_f("DAILY_BUDGET_USD", "1.0"),
            daily_budget_tokens=_i("DAILY_BUDGET_TOKENS", "500000"),
            max_concurrency=_i("MAX_CONCURRENCY", "8"),
            queue_timeout_s=_f("QUEUE_TIMEOUT_S", "20"),
            cache_ttl_s=_i("CACHE_TTL_S", "3600"),
            session_ttl_s=_i("SESSION_TTL_S", "86400"),
            job_ttl_s=_i("JOB_TTL_S", "86400"),
            confirmation_ttl_s=_i("CONFIRMATION_TTL_S", "900"),
            traces_dir=Path(os.environ.get("TRACES_DIR", str(ROOT / "traces"))),
            alerts_log=Path(os.environ.get("ALERTS_LOG", str(ROOT / "data" / "alerts.jsonl"))),
            log_file=Path(log_file) if log_file else None,
            alert_window_s=_i("ALERT_WINDOW_S", "300"),
            alert_min_requests=_i("ALERT_MIN_REQUESTS", "5"),
            alert_llm_degraded_ratio=_f("ALERT_LLM_DEGRADED_RATIO", "0.2"),
            alert_cooldown_s=_i("ALERT_COOLDOWN_S", "900"),
            alert_budget_ratio=_f("ALERT_BUDGET_RATIO", "0.8"),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            alert_webhook_url=os.environ.get("ALERT_WEBHOOK_URL", ""),
            mcp_enabled=os.environ.get("MCP_ENABLED", "1").lower() not in ("0", "false", "off"),
            output_url_allowlist=[d.strip() for d in os.environ.get(
                "OUTPUT_URL_ALLOWLIST", "bank.gov.ua,tax.gov.ua,zakon.rada.gov.ua").split(",") if d.strip()],
        )
        return s.model_copy(update=overrides)
