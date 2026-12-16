"""Runtime settings. Everything comes from env / .env — no secrets in code."""
from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field

try:  # python-dotenv is optional at import time (tests run without .env)
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _same_model(a: str, b: str) -> bool:
    """OpenRouter returns 'google/gemini-2.5-flash-lite' or a dated variant; compare by prefix."""
    a, b = a.lower(), b.lower()
    return a == b or a.startswith(b) or b.startswith(a) or a.split("/")[-1].startswith(b.split("/")[-1])


def _opt_float(name: str) -> float | None:
    v = os.environ.get(name, "").strip()
    return float(v) if v else None


def rel_to_root(value: str) -> Path:
    """Relative paths (e.g. '../receipt-rag') are resolved against the project root, not the cwd."""
    p = Path(value)
    return (p if p.is_absolute() else ROOT / p).resolve()


class Limits(BaseModel):
    """Execution control. Every limit has a matching stop_reason in the trace."""

    max_steps: int = Field(8, description="Max LLM calls per request")
    max_tool_calls: int = Field(12, description="Max tool calls per request")
    max_searches: int = Field(3, description="Max search_policy calls per request; then: answer from what was found")
    max_tokens: int = Field(40_000, description="Token budget (input+output) per request")
    max_cost_usd: float = Field(0.02, description="$ budget per request")
    tool_timeout_s: float = Field(15.0, description="Timeout for a single tool call")
    request_timeout_s: float = Field(180.0, description="Timeout for the whole request")
    retry_attempts: int = Field(3, description="Attempts for SAFE tools on 429/503/timeout")
    retry_base_delay_s: float = Field(0.5, description="Exponential backoff base")
    final_reserve_tokens: int = Field(3_000, description="Reserved for the no-tools final summary")


class Settings(BaseModel):
    # LLM (OpenAI-compatible: OpenAI, Ollama /v1, vLLM, LiteLLM proxy)
    llm_base_url: str | None = None
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    price_input_per_mtok: float = 0.15
    price_cached_input_per_mtok: float = 0.075
    price_output_per_mtok: float = 0.60
    temperature: float = 0.0
    llm_timeout_s: float = 30.0  # per HTTP call; streaming: per read
    llm_retry_attempts: int = 2  # per model; then the fallback model takes over
    llm_max_output_tokens: int | None = None  # optional hard cap on output tokens per call (0/empty = off)
    # fallback model (same provider by default; set LLM_FALLBACK_BASE_URL/_API_KEY for another provider)
    llm_fallback_model: str | None = None
    llm_fallback_base_url: str | None = None
    llm_fallback_api_key: str | None = None
    fallback_price_input_per_mtok: float | None = None
    fallback_price_cached_input_per_mtok: float | None = None
    fallback_price_output_per_mtok: float | None = None
    llm_faults: str = ""  # e.g. "primary:503" — provider outage on demand (see agent/llm.py FaultyLLM)
    llm_breaker_threshold: int = 3
    llm_breaker_cooldown_s: float = 30.0

    # identity of the human the agent works for (passed to MCP server by the runtime, never by the model)
    caller_id: str = "emp-001"

    data_dir: Path = ROOT / "data"
    corpus_dir: Path = ROOT / "corpus"
    prompts_dir: Path = ROOT / "prompts"
    traces_dir: Path = ROOT / "traces"
    mcp_db_path: Path = ROOT / "data" / "registry.db"

    faults: str = ""  # e.g. "get_fx_rate:503,search_policy:timeout@1"
    fx_source: str = "fixture"  # fixture | nbu
    rag_backend: str = "builtin"  # builtin | receipt_rag
    receipt_rag_path: Path = ROOT.parent / "receipt-rag"  # block-2 repo, sibling folder by default
    rag_groups: list[str] = Field(default_factory=lambda: ["all"])  # access groups of the caller (from SSO/role)
    rag_timeout_s: float = 90.0  # CPU cross-encoder: own timeout, longer than other tools
    injection_guard: bool = True  # layer-1 sanitiser; off → only prompt + code guards remain
    search_hit_max_chars: int = 1500  # text per hit returned to the model (cost knob, see REPORT §cost)
    # grounding gate (agent/grounding.py): rules-claims without documents are caught in CODE
    grounding_gate: bool = True
    grounding_classifier: str = "llm"  # llm | heuristic

    short_memory_tokens: int = 3_000
    fact_ttl_days: int = 90
    correction_ttl_days: int = 180

    limits: Limits = Field(default_factory=Limits)

    def prices_for(self, model: str | None) -> tuple[float, float, float]:
        """$ per 1M tokens (input, cached input, output) for the model that actually answered."""
        if model and self.llm_fallback_model and _same_model(model, self.llm_fallback_model) \
                and self.fallback_price_input_per_mtok is not None:
            return (self.fallback_price_input_per_mtok,
                    self.fallback_price_cached_input_per_mtok or self.fallback_price_input_per_mtok,
                    self.fallback_price_output_per_mtok or 0.0)
        return self.price_input_per_mtok, self.price_cached_input_per_mtok, self.price_output_per_mtok

    @classmethod
    def from_env(cls, **overrides) -> "Settings":
        lim = Limits(
            max_steps=int(_env("AGENT_MAX_STEPS", "8")),
            max_tool_calls=int(_env("AGENT_MAX_TOOL_CALLS", "12")),
            max_searches=int(_env("AGENT_MAX_SEARCHES", "3")),
            max_tokens=int(_env("AGENT_MAX_TOKENS", "40000")),
            max_cost_usd=float(_env("AGENT_MAX_COST_USD", "0.02")),
            tool_timeout_s=float(_env("AGENT_TOOL_TIMEOUT_S", "15")),
            request_timeout_s=float(_env("AGENT_REQUEST_TIMEOUT_S", "180")),
            retry_attempts=int(_env("AGENT_RETRY_ATTEMPTS", "3")),
            retry_base_delay_s=float(_env("AGENT_RETRY_BASE_DELAY_S", "0.5")),
        )
        data_dir = Path(_env("DATA_DIR", str(ROOT / "data")))
        rag_path = rel_to_root(_env("RECEIPT_RAG_PATH", "../receipt-rag"))
        # same provider as block 2 by default: OpenRouter (OpenAI-compatible)
        openrouter = os.environ.get("OPENROUTER_API_KEY", "")
        api_key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or openrouter
        base_url = os.environ.get("LLM_BASE_URL") or ("https://openrouter.ai/api/v1" if api_key == openrouter and openrouter else None)
        s = cls(
            llm_base_url=base_url,
            llm_api_key=api_key,
            llm_model=_env("LLM_MODEL", "openai/gpt-4o-mini" if base_url and "openrouter" in base_url else "gpt-4o-mini"),
            price_input_per_mtok=float(_env("PRICE_INPUT_PER_MTOK", "0.15")),
            price_cached_input_per_mtok=float(_env("PRICE_CACHED_INPUT_PER_MTOK", "0.075")),
            price_output_per_mtok=float(_env("PRICE_OUTPUT_PER_MTOK", "0.60")),
            llm_timeout_s=float(_env("LLM_TIMEOUT_S", "30")),
            llm_retry_attempts=int(_env("LLM_RETRY_ATTEMPTS", "2")),
            llm_max_output_tokens=int(_env("LLM_MAX_OUTPUT_TOKENS", "0")) or None,
            llm_fallback_model=os.environ.get("LLM_FALLBACK_MODEL") or None,
            llm_fallback_base_url=os.environ.get("LLM_FALLBACK_BASE_URL") or None,
            llm_fallback_api_key=os.environ.get("LLM_FALLBACK_API_KEY") or None,
            fallback_price_input_per_mtok=_opt_float("FALLBACK_PRICE_INPUT_PER_MTOK"),
            fallback_price_cached_input_per_mtok=_opt_float("FALLBACK_PRICE_CACHED_INPUT_PER_MTOK"),
            fallback_price_output_per_mtok=_opt_float("FALLBACK_PRICE_OUTPUT_PER_MTOK"),
            llm_faults=_env("LLM_FAULTS", ""),
            llm_breaker_threshold=int(_env("LLM_BREAKER_THRESHOLD", "3")),
            llm_breaker_cooldown_s=float(_env("LLM_BREAKER_COOLDOWN_S", "30")),
            search_hit_max_chars=int(_env("SEARCH_HIT_MAX_CHARS", "1500")),
            caller_id=_env("CALLER_ID", "emp-001"),
            data_dir=data_dir,
            mcp_db_path=Path(_env("MCP_DB_PATH", str(data_dir / "registry.db"))),
            traces_dir=Path(_env("TRACES_DIR", str(ROOT / "traces"))),
            faults=_env("FAULTS", ""),
            fx_source=_env("FX_SOURCE", "fixture"),
            receipt_rag_path=rag_path,
            rag_backend=_env("RAG_BACKEND", "receipt_rag" if (rag_path / "rag").is_dir() else "builtin"),
            rag_groups=[g.strip() for g in _env("RAG_GROUPS", "all").split(",") if g.strip()],
            rag_timeout_s=float(_env("RAG_TIMEOUT_S", "90")),
            injection_guard=_env("INJECTION_GUARD", "on").lower() not in ("off", "0", "false"),
            grounding_gate=_env("GROUNDING_GATE", "on").lower() not in ("off", "0", "false"),
            grounding_classifier=_env("GROUNDING_CLASSIFIER", "llm"),
            limits=lim,
        )
        return s.model_copy(update=overrides)
