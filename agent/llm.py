"""LLM clients. Internal message format = OpenAI chat format (works for OpenAI, OpenRouter, Ollama /v1, vLLM).

Layers (outermost first), built by make_llm():
  FallbackLLM      primary → fallback model chain + per-model circuit breaker; reports every attempt
                   to an observer (metrics/alerts live in api/, the agent stays framework-free)
  FaultyLLM        LLM_FAULTS=primary:503 / fallback:timeout / *:429@2 — provider outage on demand
  OpenAICompatLLM  native AsyncOpenAI client (created ONCE per process), per-call timeout, short retries
                   with jittered backoff on 429/5xx/timeouts, optional token streaming (on_delta)
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from .config import Settings

# streaming callback: ("token", text) for content deltas, ("retract", "") when already streamed text must
# be discarded (the same response turned into a tool call, or the attempt failed and is being retried)
DeltaKind = Literal["token", "retract"]
OnDelta = Callable[[DeltaKind, str], Awaitable[None]]
Observer = Callable[[dict[str, Any]], None]


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: str  # raw JSON string as produced by the model (may be invalid!)


class Usage(BaseModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


class LLMResponse(BaseModel):
    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    model: str = ""
    latency_ms: float = 0.0
    ttft_ms: float | None = None  # first content token (streaming only)
    fallback_from: str | None = None  # primary model that failed, if this came from the fallback


class LLMError(RuntimeError):
    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind  # 429 | 5xx | timeout | connection | 4xx | all_failed | error


class LLM(Protocol):
    model: str

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        tool_choice: str | None = None,
        on_delta: OnDelta | None = None,
    ) -> LLMResponse: ...


def cost_usd(usage: Usage, s: Settings, model: str | None = None) -> float:
    p_in, p_cached, p_out = s.prices_for(model)
    uncached = max(usage.input_tokens - usage.cached_input_tokens, 0)
    return (uncached * p_in + usage.cached_input_tokens * p_cached + usage.output_tokens * p_out) / 1_000_000


# ---------------------------------------------------------------------------------------------
class OpenAICompatLLM:
    """OpenAI SDK client. Static prefix (system prompt + tool schemas) goes first so that
    provider-side prompt caching (OpenAI: automatic for prefixes >= 1024 tokens) kicks in."""

    def __init__(self, s: Settings, model: str | None = None, base_url: str | None = None,
                 api_key: str | None = None):
        try:
            import openai
        except ImportError as e:  # pragma: no cover
            raise LLMError("pip install openai") from e
        self._openai = openai
        self._client = openai.AsyncOpenAI(
            api_key=(api_key if api_key is not None else s.llm_api_key) or "ollama",
            base_url=base_url if base_url is not None else s.llm_base_url,
            max_retries=0,  # retries are ours: counted, traced, and short enough for the fallback to matter
            timeout=s.llm_timeout_s,
        )
        self.model = model or s.llm_model
        self.temperature = s.temperature
        self.attempts = max(1, s.llm_retry_attempts)
        self.max_output_tokens = s.llm_max_output_tokens

    def _classify(self, e: Exception) -> str:
        o = self._openai
        if isinstance(e, o.RateLimitError):
            return "429"
        if isinstance(e, o.APITimeoutError):
            return "timeout"
        if isinstance(e, o.APIConnectionError):
            return "connection"
        status = getattr(e, "status_code", None)
        if status is not None:
            return "5xx" if status >= 500 else "4xx"
        return "error"

    async def aclose(self) -> None:
        await self._client.close()

    async def chat(self, messages, tools, tool_choice=None, on_delta=None):
        kwargs: dict[str, Any] = dict(model=self.model, messages=messages, temperature=self.temperature)
        if self.max_output_tokens:
            kwargs["max_tokens"] = self.max_output_tokens
        if tools:
            kwargs["tools"] = tools
            if tool_choice:
                kwargs["tool_choice"] = tool_choice
            else:
                kwargs["parallel_tool_calls"] = False  # simpler accounting & confirmation flow
        for attempt in range(1, self.attempts + 1):
            started = time.perf_counter()
            streamed = False
            try:
                if on_delta is None:
                    r = await self._client.chat.completions.create(**kwargs)
                    resp = self._parse(r)
                else:
                    resp, streamed = await self._stream(kwargs, on_delta, started)
                resp.latency_ms = round((time.perf_counter() - started) * 1000, 1)
                return resp
            except self._openai.APIError as e:
                kind = self._classify(e)
                if streamed and on_delta is not None:
                    await on_delta("retract", "")
                if kind in ("4xx", "error") or attempt == self.attempts:
                    raise LLMError(f"{self.model}: {type(e).__name__}: {str(e)[:200]}", kind=kind) from e
                # jittered exponential backoff: 0.5, 1, 2 s (+0..30%) — 20 clients must not retry in lockstep
                await asyncio.sleep(0.5 * 2 ** (attempt - 1) * (1 + random.random() * 0.3))
        raise LLMError("unreachable")  # pragma: no cover

    async def _stream(self, kwargs: dict[str, Any], on_delta: OnDelta, started: float) -> tuple[LLMResponse, bool]:
        stream = await self._client.chat.completions.create(
            **kwargs, stream=True, stream_options={"include_usage": True})
        parts: list[str] = []
        slots: dict[int, dict[str, Any]] = {}
        usage, model, ttft = None, self.model, None
        async for chunk in stream:
            model = chunk.model or model
            if getattr(chunk, "usage", None):
                usage = chunk.usage
            if not chunk.choices:
                continue
            d = chunk.choices[0].delta
            for tc in d.tool_calls or []:
                slot = slots.setdefault(tc.index, {"id": "", "name": "", "args": []})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function is not None:
                    if tc.function.name:
                        slot["name"] = slot["name"] or tc.function.name
                    if tc.function.arguments:
                        slot["args"].append(tc.function.arguments)
            if d.content:
                if ttft is None:
                    ttft = round((time.perf_counter() - started) * 1000, 1)
                parts.append(d.content)
                await on_delta("token", d.content)
        cached = 0
        if usage is not None and getattr(usage, "prompt_tokens_details", None) is not None:
            cached = getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0
        return LLMResponse(
            content="".join(parts) or None,
            tool_calls=[ToolCall(id=v["id"] or f"call_{i}", name=v["name"], arguments="".join(v["args"]) or "{}")
                        for i, v in sorted(slots.items())],
            usage=Usage(input_tokens=getattr(usage, "prompt_tokens", 0) or 0, cached_input_tokens=cached,
                        output_tokens=getattr(usage, "completion_tokens", 0) or 0),
            model=model, ttft_ms=ttft,
        ), bool(parts)

    def _parse(self, r: Any) -> LLMResponse:
        msg = r.choices[0].message
        u = r.usage
        cached = 0
        if u is not None and getattr(u, "prompt_tokens_details", None) is not None:
            cached = getattr(u.prompt_tokens_details, "cached_tokens", 0) or 0
        return LLMResponse(
            content=msg.content,
            tool_calls=[
                ToolCall(id=tc.id, name=tc.function.name, arguments=tc.function.arguments or "{}")
                for tc in (msg.tool_calls or [])
            ],
            usage=Usage(
                input_tokens=u.prompt_tokens if u else 0,
                cached_input_tokens=cached,
                output_tokens=u.completion_tokens if u else 0,
            ),
            model=r.model,
        )


# ---------------------------------------------------------------------------------------------
class FaultyLLM:
    """Provider outage on demand. LLM_FAULTS uses the FAULTS grammar with targets primary|fallback|*:
    kinds 503 | 429 | timeout (others are ignored here)."""

    def __init__(self, inner: LLM, role: str, spec: str):
        from .tools.faults import parse_faults

        self.inner, self.role = inner, role
        self.model = inner.model
        self.specs = [f for f in parse_faults(spec) if f.tool in ("*", role)]
        self.calls = 0

    async def chat(self, messages, tools, tool_choice=None, on_delta=None):
        self.calls += 1
        for f in self.specs:
            if f.first_n is not None and self.calls > f.first_n:
                continue
            if f.kind == "503":
                raise LLMError(f"{self.model}: HTTP 503 (LLM_FAULTS)", kind="5xx")
            if f.kind == "429":
                raise LLMError(f"{self.model}: HTTP 429 (LLM_FAULTS)", kind="429")
            if f.kind in ("timeout", "slow"):
                await asyncio.sleep(0.05)
                raise LLMError(f"{self.model}: timeout (LLM_FAULTS)", kind="timeout")
        return await self.inner.chat(messages, tools, tool_choice=tool_choice, on_delta=on_delta)


class CircuitBreaker:
    """Per-model: `threshold` consecutive failures → open for `cooldown_s` (calls skip straight to the
    fallback instead of burning retries); after the cooldown one trial call is let through (half-open)."""

    def __init__(self, threshold: int = 3, cooldown_s: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.threshold, self.cooldown_s, self.clock = threshold, cooldown_s, clock
        self.failures: dict[str, int] = {}
        self.open_until: dict[str, float] = {}

    def allow(self, model: str) -> bool:
        return self.clock() >= self.open_until.get(model, 0.0)

    def is_open(self, model: str) -> bool:
        return not self.allow(model)

    def success(self, model: str) -> None:
        self.failures[model] = 0
        self.open_until.pop(model, None)

    def failure(self, model: str) -> None:
        n = self.failures.get(model, 0) + 1
        self.failures[model] = n
        if n >= self.threshold:
            self.open_until[model] = self.clock() + self.cooldown_s


class FallbackLLM:
    def __init__(self, chain: list[LLM], breaker: CircuitBreaker | None = None, observer: Observer | None = None):
        if not chain:
            raise ValueError("empty LLM chain")
        self.chain = chain
        self.breaker = breaker or CircuitBreaker()
        self.observer = observer or (lambda _e: None)
        self.model = chain[0].model  # cache keys / trace config name the PRIMARY model

    @property
    def models(self) -> list[str]:
        return [m.model for m in self.chain]

    async def aclose(self) -> None:
        for m in self.chain:
            inner = getattr(m, "inner", m)
            if hasattr(inner, "aclose"):
                await inner.aclose()

    async def chat(self, messages, tools, tool_choice=None, on_delta=None):
        errors: list[str] = []
        for i, llm in enumerate(self.chain):
            last = i == len(self.chain) - 1
            if not self.breaker.allow(llm.model) and not last:
                self.observer({"event": "llm_skip", "model": llm.model, "reason": "circuit_open"})
                errors.append(f"{llm.model}: circuit_open")
                continue
            started = time.perf_counter()
            try:
                r = await llm.chat(messages, tools, tool_choice=tool_choice, on_delta=on_delta)
            except LLMError as e:
                self.breaker.failure(llm.model)
                self.observer({"event": "llm_call", "model": llm.model, "outcome": e.kind,
                               "latency_s": time.perf_counter() - started,
                               "circuit_open": self.breaker.is_open(llm.model)})
                errors.append(f"{llm.model}: {e.kind}")
                continue
            self.breaker.success(llm.model)
            self.observer({"event": "llm_call", "model": llm.model, "outcome": "ok",
                           "latency_s": time.perf_counter() - started,
                           "ttft_s": r.ttft_ms / 1000 if r.ttft_ms is not None else None,
                           "usage": r.usage.model_dump(), "circuit_open": False})
            if i > 0:
                r.fallback_from = self.chain[0].model
                self.observer({"event": "llm_fallback", "from": self.chain[0].model, "to": llm.model,
                               "reason": errors[0] if errors else "unknown"})
            r.model = r.model or llm.model
            return r
        raise LLMError("усі моделі недоступні: " + "; ".join(errors), kind="all_failed")


# ---------------------------------------------------------------------------------------------
class ScriptedLLM:
    """Deterministic LLM for unit tests. `script` is a list of responses or a callable
    (messages, tools) -> LLMResponse. Token usage is estimated from message length.
    With on_delta, a final text answer is "streamed" word by word (SSE tests)."""

    model = "scripted"

    def __init__(self, script: list[LLMResponse] | Callable[[list, list | None], LLMResponse], model: str = "scripted"):
        self.script = script
        self.model = model
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages, tools, tool_choice=None, on_delta=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools, "tool_choice": tool_choice})
        if callable(self.script):
            resp = self.script(messages, tools)
        else:
            if not self.script:
                raise LLMError("script exhausted")
            resp = self.script.pop(0)
        if isinstance(resp, Exception):
            raise resp
        if resp.usage.input_tokens == 0:
            text = json.dumps(messages, ensure_ascii=False)
            resp = resp.model_copy(update={"usage": Usage(input_tokens=len(text) // 4, output_tokens=50)})
        if on_delta is not None and resp.content and not resp.tool_calls:
            for i, w in enumerate(resp.content.split(" ")):
                await on_delta("token", w if i == 0 else " " + w)
            resp = resp.model_copy(update={"ttft_ms": 1.0})
        return resp.model_copy(update={"model": resp.model or self.model})


def tool_call(name: str, args: dict | str, id_: str | None = None) -> ToolCall:
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return ToolCall(id=id_ or f"call_{name}_{abs(hash(raw)) % 10_000}", name=name, arguments=raw)


def make_llm(s: Settings, observer: Observer | None = None) -> FallbackLLM:
    """Build the chain once per process (API lifespan / CLI run)."""
    chain: list[LLM] = [OpenAICompatLLM(s)]
    if s.llm_fallback_model:
        chain.append(OpenAICompatLLM(s, model=s.llm_fallback_model, base_url=s.llm_fallback_base_url,
                                     api_key=s.llm_fallback_api_key))
    if s.llm_faults:
        roles = ["primary", "fallback"]
        chain = [FaultyLLM(m, roles[i] if i < 2 else "*", s.llm_faults) for i, m in enumerate(chain)]
    return FallbackLLM(chain, CircuitBreaker(s.llm_breaker_threshold, s.llm_breaker_cooldown_s), observer)
