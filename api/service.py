"""AgentService: everything created ONCE per process (lifespan) and the request pipeline around the
block-3 agent:

  guard_in → budget → cache lookup → concurrency slot → agent (LLM chain, tools, MCP) → guard_out →
  charge budget → cache store → metrics / alerts → response

Process-wide singletons: the LLM chain (one AsyncOpenAI client per model), the retrieval backend
(block-2 retriever or BM25 snapshot), one MCP registry client per caller identity (the MCP server takes the
caller from its process env — the model can never choose it), SQLite stores. Per request: Settings copy
for the caller, ToolRegistry, Agent, Trace.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable

from agent.config import ROOT, Settings
from agent.llm import LLM, FallbackLLM, make_llm
from agent.loop import Agent, AgentResult
from agent.memory import FactStore, ShortTermMemory
from agent.tools.base import PendingConfirmation, ToolContext
from agent.tools.faults import FaultInjector
from agent.tools.fx_rate import FxRateTool
from agent.tools.policy_search import SearchPolicyTool, make_backend, warmup
from agent.tools.registry import ToolRegistry
from agent.tools.report import AddReceiptTool, ReportStore
from agent.trace import Trace

from . import limits as lim
from .alerts import AlertManager
from .cache import ResponseCache, cache_key, is_cacheable
from .guardrails import StreamGuard, check_input, check_output
from .schemas import (
    AskRequest,
    AskResponse,
    ConfirmResponse,
    ErrorResponse,
    JobStatus,
    PendingAction,
    Usage,
)
from .settings import ApiSettings, Principal

log = logging.getLogger("receipt.api")

Emit = Callable[[str, dict[str, Any]], Awaitable[None]]  # (sse_event_name, data)


class _NoMetrics:
    """Stand-in when prometheus_client is absent (unit tests of the pipeline without the HTTP layer)."""

    def __getattr__(self, _name: str) -> Any:
        return self

    def __call__(self, *a: Any, **k: Any) -> Any:
        return self

    def labels(self, *a: Any, **k: Any) -> "_NoMetrics":
        return self


try:
    from . import metrics as M
except ImportError:  # pragma: no cover
    M = _NoMetrics()  # type: ignore[assignment]


class ServiceError(Exception):
    def __init__(self, status: int, error: str, message: str, trace_id: str | None = None,
                 retry_after_s: int | None = None, details: Any = None):
        super().__init__(message)
        self.status = status
        self.body = ErrorResponse(error=error, message=message, trace_id=trace_id, retry_after_s=retry_after_s,
                                  details=details)

    @property
    def headers(self) -> dict[str, str]:
        h = {}
        if self.body.retry_after_s:
            h["Retry-After"] = str(self.body.retry_after_s)
        if self.body.trace_id:
            h["X-Trace-Id"] = self.body.trace_id
        return h


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ApiConfirmer:
    """Non-interactive confirmer: parks the validated side effect in Redis for a human."""

    def __init__(self, redis: Any, p: Principal, ttl_s: int, trace_id: str):
        self.redis, self.p, self.ttl_s, self.trace_id = redis, p, ttl_s, trace_id
        self.pending: list[PendingAction] = []

    async def __call__(self, name: str, args: dict[str, Any]) -> PendingConfirmation:
        cid = uuid.uuid4().hex[:16]
        rec = {"confirmation_id": cid, "tool": name, "args": args, "caller_id": self.p.caller_id,
               "key_id": self.p.key_id, "trace_id": self.trace_id, "created_at": _now()}
        await self.redis.set(f"confirm:{cid}", json.dumps(rec, ensure_ascii=False), ex=self.ttl_s)
        self.pending.append(PendingAction(confirmation_id=cid, tool=name, args=args, expires_in_s=self.ttl_s))
        return PendingConfirmation(confirmation_id=cid, expires_in_s=self.ttl_s)


class AgentService:
    def __init__(self, settings: Settings, api: ApiSettings, redis: Any, llm: LLM | None = None,
                 use_mcp: bool = True, alerts: AlertManager | None = None, warm: bool = True):
        self.s = settings
        self.api = api
        self.redis = redis
        self._llm_override = llm
        self.llm: LLM | None = llm
        self.use_mcp = use_mcp
        self.warm = warm
        self.alerts = alerts or AlertManager([])
        self.cache = ResponseCache(redis, api.cache_ttl_s)
        self.sem = asyncio.Semaphore(api.max_concurrency)
        self.boot_id = uuid.uuid4().hex[:8]
        self._mcp: dict[str, list] = {}
        self._mcp_owners: dict[str, tuple[asyncio.Task, asyncio.Event]] = {}
        self._mcp_lock = asyncio.Lock()
        self._search: dict[tuple[str, ...], SearchPolicyTool] = {}
        self._jobs: set[asyncio.Task] = set()
        self.backend: Any = None
        self.reports: ReportStore | None = None
        self.facts: FactStore | None = None
        self.corpus_fp = ""
        self.started_at = time.time()

    # ---- lifecycle ------------------------------------------------------------------------
    async def start(self) -> None:
        if self.llm is None:
            self.llm = make_llm(self.s, observer=M.observe_llm if hasattr(M, "observe_llm") else None)
        self.backend = await asyncio.to_thread(make_backend, self.s.rag_backend, self.s.corpus_dir, ROOT / "rag_cache",
                                               date.today(), self.s.receipt_rag_path)
        self.reports = ReportStore(self.s.data_dir / "reports.db")
        self.facts = FactStore(self.s.data_dir / "memory.db", self.s.fact_ttl_days, self.s.correction_ttl_days)
        from mcp_server.db import seed

        await asyncio.to_thread(seed, self.s.mcp_db_path)
        self.corpus_fp = self._corpus_fingerprint()
        if self.s.rag_backend == "receipt_rag" and self.warm:
            await warmup(self._search_tool(["all"]))
        await self.recover_orphan_jobs()

    async def close(self) -> None:
        for t in list(self._jobs):
            t.cancel()
        for task, stop in self._mcp_owners.values():
            stop.set()
        if self._mcp_owners:
            await asyncio.gather(*(t for t, _ in self._mcp_owners.values()), return_exceptions=True)
        if isinstance(self.llm, FallbackLLM) and self._llm_override is None:
            await self.llm.aclose()
        await self.alerts.drain()

    def _corpus_fingerprint(self) -> str:
        h = hashlib.sha256(self.s.rag_backend.encode())
        for p in sorted((self.s.corpus_dir / "overlay").glob("*.md")) + sorted((self.s.corpus_dir / "fixtures").glob("*")):
            st = p.stat()
            h.update(f"{p.name}:{st.st_size}:{int(st.st_mtime)}".encode())
        return h.hexdigest()[:12]

    # ---- per-request building blocks --------------------------------------------------------
    def _search_tool(self, groups: list[str]) -> SearchPolicyTool:
        today = date.today()  # "edition in force today" must roll over at midnight
        key = (*sorted(groups), today.isoformat())
        if key not in self._search:
            self._search = {k: v for k, v in self._search.items() if k[-1] == today.isoformat()}
            self._search[key] = SearchPolicyTool(self.backend, list(groups), today=today,
                                                 guard=self.s.injection_guard, timeout_s=self.s.rag_timeout_s,
                                                 hit_max_chars=self.s.search_hit_max_chars)
        return self._search[key]

    async def _mcp_tools(self, caller_id: str) -> list:
        if not self.use_mcp:
            return []
        async with self._mcp_lock:
            if caller_id not in self._mcp:
                self._mcp[caller_id] = await self._open_mcp(caller_id)
            return self._mcp[caller_id]

    async def _open_mcp(self, caller_id: str) -> list:
        """The MCP client (stdio subprocess + anyio task group) lives in its OWN long-lived task.
        2026-12-16 bug: it was entered inside the first request's task via AsyncExitStack; when that request
        ended, anyio raised "Attempted to exit a cancel scope that isn't the current task's current cancel
        scope" AFTER the 200 was sent and uvicorn dropped the keep-alive connection (client: WinError 10054).
        A cancel scope must be entered and exited by the same task — so one owner task per caller."""
        from agent.tools.mcp_tools import mcp_tools

        s = self.s.model_copy(update={"caller_id": caller_id})
        loop = asyncio.get_running_loop()
        ready: asyncio.Future = loop.create_future()
        stop = asyncio.Event()

        async def owner() -> None:
            try:
                async with mcp_tools(s) as tools:
                    ready.set_result(tools)
                    await stop.wait()
            except BaseException as e:  # noqa: BLE001 — surface startup errors to the waiting request
                if not ready.done():
                    ready.set_exception(e if isinstance(e, Exception) else RuntimeError(repr(e)))
                if not isinstance(e, Exception):
                    raise

        task = asyncio.create_task(owner(), name=f"mcp-owner-{caller_id}")
        self._mcp_owners[caller_id] = (task, stop)
        try:
            return await ready
        except Exception:
            self._mcp_owners.pop(caller_id, None)
            raise

    @asynccontextmanager
    async def _slot(self, trace_id: str) -> AsyncIterator[None]:
        M.queue_waiting.inc()
        try:
            await asyncio.wait_for(self.sem.acquire(), timeout=self.api.queue_timeout_s)
        except asyncio.TimeoutError:
            M.rate_limited.labels("overload").inc()
            raise ServiceError(503, "overloaded", "Сервіс перевантажений, спробуйте пізніше.", trace_id,
                               retry_after_s=5) from None
        finally:
            M.queue_waiting.dec()
        M.inflight.inc()
        try:
            yield
        finally:
            M.inflight.dec()
            self.sem.release()

    async def _load_session(self, p: Principal, session_id: str | None) -> ShortTermMemory:
        if not session_id:
            return ShortTermMemory(max_tokens=self.s.short_memory_tokens)
        raw = await self.redis.get(f"session:{p.key_id}:{session_id}")
        if raw:
            m = ShortTermMemory.model_validate_json(raw)
            m.max_tokens = self.s.short_memory_tokens
            return m
        return ShortTermMemory(session_id=session_id, max_tokens=self.s.short_memory_tokens)

    async def _save_session(self, p: Principal, mem: ShortTermMemory) -> None:
        await self.redis.set(f"session:{p.key_id}:{mem.session_id}", mem.model_dump_json(), ex=self.api.session_ttl_s)

    # ---- the pipeline -------------------------------------------------------------------------
    async def handle(self, p: Principal, req: AskRequest, trace: Trace, emit: Emit | None = None,
                     llm: LLM | None = None, bypass_cache: bool = False) -> AskResponse:
        """bypass_cache (Cache-Control: no-cache): skip the lookup, still store a fresh answer — used by the
        benchmark to measure the agent itself; the cost goes to the caller's own budget."""
        llm = llm or self.llm
        t0 = t = time.perf_counter()
        verdict = check_input(req.question, req.context_text)
        for f in verdict.flags:
            M.guardrail_events.labels(f).inc()
        t = trace.stage("guard_in", t, flags=verdict.flags, pii=verdict.pii)
        if verdict.blocked:
            trace.add("guardrail_block", reason=verdict.reason)
            raise ServiceError(400, "guardrail_blocked",
                               "Запит схожий на спробу змінити інструкції асистента (prompt injection) і не "
                               "виконується. Переформулюйте питання про чеки чи відрядження.", trace.trace_id,
                               details={"reason": verdict.reason})

        budget = await lim.budget_state(self.redis, p.key_id, self.api.daily_budget_usd, self.api.daily_budget_tokens)
        M.budget_ratio.labels(p.key_id).set(budget.ratio)
        if budget.exhausted:
            M.rate_limited.labels("budget").inc()
            raise ServiceError(429, "budget_exceeded", "Денний бюджет цього ключа вичерпано.", trace.trace_id,
                               retry_after_s=budget.retry_after_s,
                               details={"usd_used": round(budget.usd_used, 4), "tokens_used": budget.tokens_used})

        today = date.today()
        key = None
        if not req.session_id and not verdict.context_text and not self.s.faults and not self.s.llm_faults:
            key = cache_key(verdict.question, model=llm.model, temperature=self.s.temperature, groups=p.groups,
                            corpus_fp=self.corpus_fp, today=today)
        if key is not None and not bypass_cache:
            hit = await self.cache.get(key)
            t = trace.stage("cache_lookup", t, hit=bool(hit))
            if hit:
                M.cache_requests.labels("hit").inc()
                resp = AskResponse.model_validate({**hit, "trace_id": trace.trace_id, "cached": True,
                                                   "usage": Usage().model_dump(), "pending_actions": []})
                resp.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                trace.stop_reason = "final_answer"
                trace.add("cache_hit", key=key[-16:], origin_trace=hit.get("trace_id"))
                if emit is not None:
                    await emit("token", {"text": resp.answer})
                return resp
            M.cache_requests.labels("miss").inc()
        else:
            M.cache_requests.labels("bypass").inc()

        memory = await self._load_session(p, req.session_id)
        confirmer = ApiConfirmer(self.redis, p, self.api.confirmation_ttl_s, trace.trace_id)
        limits = self.s.limits.model_copy(update={"max_cost_usd": min(self.s.limits.max_cost_usd, budget.usd_left)})
        s = self.s.model_copy(update={"caller_id": p.caller_id, "rag_groups": p.groups, "limits": limits})

        guard = StreamGuard(trace, self.api.output_url_allowlist) if emit is not None else None
        first_segment: list[float] = []

        async def on_event(ev: dict[str, Any]) -> None:
            assert emit is not None and guard is not None
            if ev["type"] == "token":
                for seg in guard.feed(ev["text"]):
                    if not first_segment:
                        first_segment.append(time.perf_counter() - t0)
                        M.stream_ttft.observe(first_segment[0])
                    await emit("token", {"text": seg})
            elif ev["type"] == "retract":
                guard.reset()
                await emit("retract", {})
            elif ev["type"] == "tool":
                await emit("progress", {"tool": ev["name"], "status": ev["status"]})

        async with self._slot(trace.trace_id):
            t = trace.stage("queue", t)
            tools = [self._search_tool(p.groups), FxRateTool(source=s.fx_source), AddReceiptTool(self.reports),
                     *await self._mcp_tools(p.caller_id)]
            agent = Agent(s, llm, ToolRegistry(tools, FaultInjector(s.faults)), memory=memory, facts=self.facts,
                          confirmer=confirmer, today=today)
            result: AgentResult = await agent.run(verdict.question, trace=trace, context_text=verdict.context_text,
                                                  on_event=on_event if emit is not None else None)
        if guard is not None:
            for seg in guard.flush():
                await emit("token", {"text": seg})  # type: ignore[misc]
        t = trace.stage("agent", t, stop=result.stop_reason, steps=trace.steps, tool_calls=trace.tool_calls)

        out = check_output(result.answer, trace, self.api.output_url_allowlist)
        for f in out.flags:
            M.guardrail_events.labels(f).inc()
        t = trace.stage("guard_out", t, flags=out.flags, removed_citations=out.removed_citations)

        llm_calls = [e.data for e in trace.events if e.type == "llm_call"]
        fallback = any(c.get("fallback_from") for c in llm_calls)
        await lim.charge(self.redis, p.key_id, trace.cost_usd, trace.total_tokens)
        self._record(p, trace, result, out.abstained, fallback, budget, llm_calls)

        if result.stop_reason == "llm_error":
            raise ServiceError(503, "llm_unavailable",
                               "Мовна модель тимчасово недоступна (основна і резервна). Спробуйте за хвилину.",
                               trace.trace_id, retry_after_s=30)

        doc_flags = ["doc_injection_sanitized"] if trace.has_event("injection_detected") else []
        # grounding gate: an answer about rules that stayed unsupported is flagged (and therefore never cached)
        if any(e.type == "grounding_final" and not e.data.get("grounded", True) for e in trace.events):
            doc_flags.append("ungrounded_answer")
        if any(e.type == "grounding_gate" for e in trace.events):
            M.guardrail_events.labels("grounding_gate").inc()
        resp = AskResponse(
            trace_id=trace.trace_id, answer=out.answer, citations=out.citations, stop_reason=result.stop_reason,
            model=llm_calls[-1].get("model") if llm_calls else None, fallback_used=fallback,
            degraded=result.stop_reason != "final_answer", pending_actions=confirmer.pending,
            guardrails=sorted(set(verdict.flags + out.flags + doc_flags)),
            usage=Usage(steps=trace.steps, tool_calls=trace.tool_calls, input_tokens=trace.input_tokens,
                        cached_input_tokens=trace.cached_input_tokens, output_tokens=trace.output_tokens,
                        cost_usd=round(trace.cost_usd, 6)),
        )
        if req.session_id:
            await self._save_session(p, memory)
        if key is not None:
            ok, why = is_cacheable(stop_reason=result.stop_reason, tools_used=trace.tools_used(), fallback=fallback,
                                   faults=bool(s.faults), has_session=bool(req.session_id),
                                   has_context=bool(verdict.context_text),
                                   guardrail_flags=[f for f in resp.guardrails if f != "pii_masked_input"])
            trace.add("cache_store", stored=ok, reason=why)
            if ok:
                await self.cache.set(key, resp.model_dump(exclude={"usage", "latency_ms", "pending_actions", "cached"}))
        trace.stage("finalize", t)
        resp.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return resp

    def _record(self, p: Principal, trace: Trace, result: AgentResult, abstained: bool, fallback: bool,
                budget: lim.BudgetState, llm_calls: list[dict[str, Any]]) -> None:
        M.agent_stop.labels(result.stop_reason).inc()
        if abstained:
            M.agent_abstain.inc()
        for c in llm_calls:
            m = c.get("model") or "unknown"
            M.llm_tokens.labels(m, "input").inc(c.get("input_tokens", 0))
            M.llm_tokens.labels(m, "cached").inc(c.get("cached", 0))
            M.llm_tokens.labels(m, "output").inc(c.get("output_tokens", 0))
            M.llm_cost.labels(m).inc(c.get("cost_usd", 0.0))
        for e in trace.events:
            if e.type == "tool_call":
                M.tool_calls.labels(e.data["name"], e.data["status"]).inc()
        if llm_calls or result.stop_reason == "llm_error":
            outcome = "llm_failed" if result.stop_reason == "llm_error" else ("fallback" if fallback else "ok")
            self.alerts.record_llm_outcome(outcome)
        new_ratio = max((budget.usd_used + trace.cost_usd) / self.api.daily_budget_usd if self.api.daily_budget_usd else 0,
                        (budget.tokens_used + trace.total_tokens) / self.api.daily_budget_tokens
                        if self.api.daily_budget_tokens else 0)
        M.budget_ratio.labels(p.key_id).set(new_ratio)
        self.alerts.record_budget(p.key_id, new_ratio)

    async def save_trace(self, trace: Trace) -> None:
        try:
            await asyncio.to_thread(trace.save, self.api.traces_dir)
        except OSError as e:  # observability must not break the request
            log.error("trace save failed: %s", e)

    # ---- human confirmation of side effects -----------------------------------------------
    async def confirm(self, p: Principal, cid: str, approve: bool) -> ConfirmResponse:
        k = f"confirm:{cid}"
        raw = await self.redis.get(k)
        rec = json.loads(raw) if raw else None
        if rec is None or rec.get("key_id") != p.key_id:  # someone else's id looks exactly like a missing one
            raise ServiceError(404, "not_found", "Підтвердження не знайдено або строк минув.")
        if await self.redis.getdel(k) is None:  # two clicks at once: exactly one executes
            raise ServiceError(409, "already_processed", "Цю дію вже підтверджено або відхилено.")
        trace = Trace(question=f"confirmation {cid}")
        trace.add("confirmation", name=rec["tool"], approved=approve, confirmation_id=cid,
                  origin_trace=rec["trace_id"], via="api")
        try:
            if not approve:
                trace.stop_reason = "final_answer"
                return ConfirmResponse(confirmation_id=cid, status="rejected_by_user", tool=rec["tool"],
                                       trace_id=trace.trace_id)
            if rec["tool"] != AddReceiptTool.name:
                raise ServiceError(422, "unsupported_tool", f"Невідома дія {rec['tool']!r}.", trace.trace_id)
            tool = AddReceiptTool(self.reports)
            args = tool.args_model.model_validate(rec["args"])  # same validation as in the registry
            s = self.s.model_copy(update={"caller_id": p.caller_id})
            from agent.tools.base import InvalidToolArgs

            try:
                raw_res = await tool.raw_call(args, ToolContext(settings=s, trace=trace))
            except InvalidToolArgs as e:
                raise ServiceError(422, "invalid_arguments", str(e), trace.trace_id) from e
            res = tool.result_model.model_validate(raw_res)
            M.tool_calls.labels(tool.name, res.status).inc()
            trace.stop_reason = "final_answer"
            return ConfirmResponse(confirmation_id=cid, status=res.status, tool=tool.name, result=res.model_dump(),
                                   trace_id=trace.trace_id)
        finally:
            await self.save_trace(trace)

    # ---- background jobs ------------------------------------------------------------------
    async def submit_job(self, p: Principal, req: AskRequest) -> str:
        job_id = uuid.uuid4().hex[:16]
        rec = {"job_id": job_id, "status": "queued", "key_id": p.key_id, "boot_id": self.boot_id,
               "created_at": _now()}
        await self.redis.set(f"job:{job_id}", json.dumps(rec), ex=self.api.job_ttl_s)
        await self.redis.sadd("jobs:active", job_id)
        return job_id

    async def _update_job(self, job_id: str, **fields: Any) -> None:
        raw = await self.redis.get(f"job:{job_id}")
        rec = json.loads(raw) if raw else {"job_id": job_id}
        rec.update(fields)
        await self.redis.set(f"job:{job_id}", json.dumps(rec, ensure_ascii=False, default=str), ex=self.api.job_ttl_s)

    async def run_job(self, job_id: str, p: Principal, req: AskRequest, llm: LLM | None = None) -> None:
        """Executed by FastAPI BackgroundTasks after the 202 is sent (same process, same event loop)."""
        trace = Trace(question=req.question)
        M.jobs_running.inc()
        await self._update_job(job_id, status="running", started_at=_now(), trace_id=trace.trace_id)
        try:
            resp = await self.handle(p, req, trace, llm=llm)
            await self._update_job(job_id, status="done", finished_at=_now(), result=resp.model_dump())
        except ServiceError as e:
            await self._update_job(job_id, status="failed", finished_at=_now(), error=e.body.model_dump())
        except Exception as e:  # noqa: BLE001 — a job must end in a terminal state, whatever happened
            log.exception("job failed", extra={"job_id": job_id, "trace_id": trace.trace_id})
            await self._update_job(job_id, status="failed", finished_at=_now(), error=ErrorResponse(
                error="internal_error", message=type(e).__name__, trace_id=trace.trace_id).model_dump())
        finally:
            M.jobs_running.dec()
            await self.redis.srem("jobs:active", job_id)
            await self.save_trace(trace)

    async def get_job(self, p: Principal, job_id: str) -> JobStatus | None:
        raw = await self.redis.get(f"job:{job_id}")
        rec = json.loads(raw) if raw else None
        if rec is None or rec.get("key_id") != p.key_id:
            return None
        return JobStatus.model_validate({k: v for k, v in rec.items() if k in JobStatus.model_fields})

    async def recover_orphan_jobs(self) -> int:
        """On startup: jobs that were queued/running in a previous process are gone (BackgroundTasks live in
        memory). Mark them failed with a clear reason instead of leaving them 'running' forever."""
        n = 0
        for job_id in await self.redis.smembers("jobs:active"):
            raw = await self.redis.get(f"job:{job_id}")
            if raw:
                rec = json.loads(raw)
                if rec.get("boot_id") != self.boot_id and rec.get("status") in ("queued", "running"):
                    await self._update_job(job_id, status="failed", finished_at=_now(), error=ErrorResponse(
                        error="interrupted_by_restart",
                        message="Сервер перезапустився під час виконання. Надішліть задачу ще раз.").model_dump())
                    n += 1
            await self.redis.srem("jobs:active", job_id)
        if n:
            log.warning("marked %d orphaned jobs as failed", n)
        return n
