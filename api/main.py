"""FastAPI app: python main.py serve   (or: uvicorn api.main:app)

  GET  /healthz                    liveness (no dependencies)
  GET  /readyz                     readiness: Redis ping, models, open circuit breakers
  GET  /metrics                    Prometheus
  POST /v1/ask                     JSON answer
  POST /v1/ask/stream              SSE: meta → progress* → token* (guarded sentences) → final | error
  POST /v1/jobs                    202 + job_id (long requests: "перевір усі мої чеки за рік")
  GET  /v1/jobs/{job_id}           job status/result (owner only)
  POST /v1/confirmations/{id}      human approves/rejects a parked side effect; CODE executes it
  GET  /v1/traces/{trace_id}       trace JSONL (admin key only)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from sse_starlette.sse import EventSourceResponse

from agent.config import Settings
from agent.llm import LLM
from agent.trace import Trace

from . import limits as lim
from . import metrics as M
from .alerts import AlertManager, file_notifier, telegram_notifier, webhook_notifier
from .guardrails import check_input
from .logging_setup import setup_logging
from .redis_store import connect
from .schemas import (
    AskRequest,
    AskResponse,
    ConfirmRequest,
    ConfirmResponse,
    ErrorResponse,
    Health,
    JobAccepted,
    JobStatus,
)
from .service import AgentService, ServiceError
from .settings import ApiSettings, Principal

VERSION = "4.0.0"
log = logging.getLogger("receipt.api")


# ---- dependencies (module level so tests can use app.dependency_overrides[get_llm] = ...) ----------
def get_service(request: Request) -> AgentService:
    return request.app.state.svc


def get_llm(request: Request) -> LLM:
    """The model for this request. Production: the process-wide fallback chain built in lifespan.
    Tests: app.dependency_overrides[get_llm] = lambda: ScriptedLLM([...]) — no network, no keys."""
    return request.app.state.svc.llm


def build_alerts(api: ApiSettings) -> AlertManager:
    notifiers = [file_notifier(api.alerts_log)]
    if api.telegram_bot_token and api.telegram_chat_id:
        notifiers.append(telegram_notifier(api.telegram_bot_token, api.telegram_chat_id))
    if api.alert_webhook_url:
        notifiers.append(webhook_notifier(api.alert_webhook_url))
    return AlertManager(notifiers, window_s=api.alert_window_s, min_requests=api.alert_min_requests,
                        degraded_ratio=api.alert_llm_degraded_ratio, cooldown_s=api.alert_cooldown_s,
                        budget_ratio=api.alert_budget_ratio,
                        on_fire=lambda a: M.alerts_fired.labels(a.name).inc() if a.status == "firing" else None)


def create_app(settings: Settings | None = None, api_settings: ApiSettings | None = None,
               service: AgentService | None = None) -> FastAPI:
    """Tests pass a ready AgentService (scripted LLM, no MCP); production builds everything in lifespan."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings.from_env()
        api = api_settings or ApiSettings.from_env()
        setup_logging(log_file=api.log_file)
        if not api.api_keys:
            log.warning("API_KEYS is empty: every request will get 401")
        if service is not None:
            svc = service
        else:
            redis = connect(api.redis_url)
            svc = AgentService(s, api, redis, alerts=build_alerts(api), use_mcp=api.mcp_enabled)
        await svc.start()  # LLM clients, retriever, stores: ONCE per process
        app.state.svc = svc
        log.info("started", extra={"redis": api.redis_url.split("@")[-1], "models": getattr(svc.llm, "models", [svc.llm.model]),
                                   "rag_backend": s.rag_backend, "boot_id": svc.boot_id})
        try:
            yield
        finally:
            await svc.close()
            close = getattr(svc.redis, "aclose", None)
            if close is not None:
                await close()

    app = FastAPI(title="receipt-prod-system", version=VERSION, lifespan=lifespan)

    # ---- errors: invalid input → 422, our errors → their status, never a bare 500 ----------
    @app.exception_handler(ServiceError)
    async def _service_error(_req: Request, e: ServiceError) -> JSONResponse:
        return JSONResponse(e.body.model_dump(exclude_none=True), status_code=e.status, headers=e.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(_req: Request, e: RequestValidationError) -> JSONResponse:
        errs = [{"loc": list(x.get("loc", [])), "msg": x.get("msg")} for x in e.errors()][:10]
        return JSONResponse(ErrorResponse(error="invalid_request", message="Запит не пройшов валідацію схеми.",
                                          details=errs).model_dump(exclude_none=True), status_code=422)

    @app.exception_handler(Exception)
    async def _unexpected(req: Request, e: Exception) -> JSONResponse:
        tid = getattr(req.state, "trace_id", None)
        log.exception("unhandled", extra={"trace_id": tid, "route": req.url.path})
        return JSONResponse(ErrorResponse(error="internal_error", message="Внутрішня помилка.", trace_id=tid)
                            .model_dump(exclude_none=True), status_code=500)

    # ---- access log + RED metrics per route template ---------------------------------------
    @app.middleware("http")
    async def _access(request: Request, call_next):
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            name = getattr(route, "path", "unmatched")
            dt = time.perf_counter() - started
            if name not in ("/metrics", "/healthz"):
                M.http_requests.labels(name, str(status)).inc()
                M.http_latency.labels(name).observe(dt)
                log.info("request", extra={"route": name, "method": request.method, "status": status,
                                           "latency_ms": round(dt * 1000, 1),
                                           "trace_id": getattr(request.state, "trace_id", None),
                                           "key_id": getattr(request.state, "key_id", None),
                                           **getattr(request.state, "log_extra", {})})

    # ---- dependencies ----------------------------------------------------------------------
    svc_dep = get_service

    async def principal(request: Request, x_api_key: str | None = Header(None, alias="X-API-Key")) -> Principal:
        svc: AgentService = request.app.state.svc
        p = svc.api.api_keys.get(x_api_key or "")
        if p is None:
            raise ServiceError(401, "unauthorized", "Невірний або відсутній X-API-Key.")
        request.state.key_id = p.key_id
        return p

    async def rate_limited(request: Request, p: Principal = Depends(principal)) -> Principal:
        svc: AgentService = request.app.state.svc
        d = await lim.check_rate(svc.redis, p.key_id, svc.api.rate_limit_per_min)
        if not d.allowed:
            M.rate_limited.labels("rate").inc()
            raise ServiceError(429, "rate_limited", f"Перевищено ліміт {d.limit} запитів за хвилину.",
                               retry_after_s=d.retry_after_s)
        return p

    def new_trace(request: Request, question: str) -> Trace:
        t = Trace(question=question)
        request.state.trace_id = t.trace_id
        return t

    # ---- routes ----------------------------------------------------------------------------
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", response_model=Health)
    async def readyz(svc: AgentService = Depends(svc_dep)) -> JSONResponse:
        try:
            redis_ok = bool(await asyncio.wait_for(svc.redis.ping(), timeout=1.0))
        except Exception:  # noqa: BLE001
            redis_ok = False
        models = list(getattr(svc.llm, "models", [svc.llm.model]))
        breaker = getattr(svc.llm, "breaker", None)
        open_ = [m for m in models if breaker is not None and breaker.is_open(m)]
        h = Health(status="ok" if redis_ok and len(open_) < len(models) else "degraded", redis=redis_ok,
                   models=models, circuit_open=open_, rag_backend=svc.s.rag_backend, version=VERSION)
        return JSONResponse(h.model_dump(), status_code=200 if h.status == "ok" else 503)

    @app.get("/metrics")
    async def metrics() -> Response:
        body, ctype = M.render()
        return Response(body, media_type=ctype)

    @app.post("/v1/ask", response_model=AskResponse, responses={400: {"model": ErrorResponse},
              401: {"model": ErrorResponse}, 429: {"model": ErrorResponse}, 503: {"model": ErrorResponse}})
    async def ask(req: AskRequest, request: Request, p: Principal = Depends(rate_limited),
                  svc: AgentService = Depends(svc_dep), llm: LLM = Depends(get_llm)) -> JSONResponse:
        trace = new_trace(request, req.question)
        try:
            resp = await svc.handle(p, req, trace, llm=llm, bypass_cache=_no_cache(request))
        finally:
            await svc.save_trace(trace)
        request.state.log_extra = _log_extra(resp)
        return JSONResponse(resp.model_dump(), headers={"X-Trace-Id": trace.trace_id,
                                                        "X-Cache": "hit" if resp.cached else "miss"})

    @app.post("/v1/ask/stream")
    async def ask_stream(req: AskRequest, request: Request, p: Principal = Depends(rate_limited),
                         svc: AgentService = Depends(svc_dep), llm: LLM = Depends(get_llm)) -> EventSourceResponse:
        trace = new_trace(request, req.question)
        verdict = check_input(req.question, req.context_text)  # fail fast with a real HTTP 400, before the stream
        if verdict.blocked:
            M.guardrail_events.labels("input_injection_blocked").inc()
            await svc.save_trace(trace)
            raise ServiceError(400, "guardrail_blocked", "Запит схожий на prompt injection і не виконується.",
                               trace.trace_id, details={"reason": verdict.reason})
        budget = await lim.budget_state(svc.redis, p.key_id, svc.api.daily_budget_usd, svc.api.daily_budget_tokens)
        if budget.exhausted:  # a real 429 before the stream opens (inside the stream it can only be an event)
            M.rate_limited.labels("budget").inc()
            raise ServiceError(429, "budget_exceeded", "Денний бюджет цього ключа вичерпано.", trace.trace_id,
                               retry_after_s=budget.retry_after_s)
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

        async def emit(event: str, data: dict[str, Any]) -> None:
            await queue.put((event, data))

        async def produce() -> None:
            try:
                resp = await svc.handle(p, req, trace, emit=emit, llm=llm, bypass_cache=_no_cache(request))
                await queue.put(("final", resp.model_dump()))
            except ServiceError as e:
                await queue.put(("error", {**e.body.model_dump(exclude_none=True), "status": e.status}))
            except Exception as e:  # noqa: BLE001
                log.exception("stream failed", extra={"trace_id": trace.trace_id})
                await queue.put(("error", {"error": "internal_error", "message": type(e).__name__,
                                           "trace_id": trace.trace_id, "status": 500}))
            finally:
                await svc.save_trace(trace)
                await queue.put(None)

        async def events() -> AsyncIterator[dict[str, str]]:
            task = asyncio.create_task(produce())
            try:
                yield {"event": "meta", "data": json.dumps({"trace_id": trace.trace_id})}
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    ev, data = item
                    yield {"event": ev, "data": json.dumps(data, ensure_ascii=False, default=str)}
            finally:
                if not task.done():  # client disconnected: stop spending tokens
                    task.cancel()

        return EventSourceResponse(events(), headers={"X-Trace-Id": trace.trace_id}, ping=15)

    @app.post("/v1/jobs", status_code=202, response_model=JobAccepted)
    async def submit_job(req: AskRequest, request: Request, background: BackgroundTasks,
                         p: Principal = Depends(rate_limited), svc: AgentService = Depends(svc_dep),
                         llm: LLM = Depends(get_llm)) -> JSONResponse:
        verdict = check_input(req.question, req.context_text)
        if verdict.blocked:
            M.guardrail_events.labels("input_injection_blocked").inc()
            raise ServiceError(400, "guardrail_blocked", "Запит схожий на prompt injection і не виконується.",
                               details={"reason": verdict.reason})
        job_id = await svc.submit_job(p, req)
        background.add_task(svc.run_job, job_id, p, req, llm)
        url = f"/v1/jobs/{job_id}"
        return JSONResponse(JobAccepted(job_id=job_id, status_url=url).model_dump(), status_code=202,
                            headers={"Location": url})

    @app.get("/v1/jobs/{job_id}", response_model=JobStatus)
    async def job_status(job_id: str, p: Principal = Depends(principal),
                         svc: AgentService = Depends(svc_dep)) -> JobStatus:
        if not re.fullmatch(r"[0-9a-f]{16}", job_id):
            raise ServiceError(404, "not_found", "Задачу не знайдено.")
        st = await svc.get_job(p, job_id)
        if st is None:
            raise ServiceError(404, "not_found", "Задачу не знайдено.")
        return st

    @app.post("/v1/confirmations/{confirmation_id}", response_model=ConfirmResponse)
    async def confirm(confirmation_id: str, body: ConfirmRequest, p: Principal = Depends(rate_limited),
                      svc: AgentService = Depends(svc_dep)) -> ConfirmResponse:
        if not re.fullmatch(r"[0-9a-f]{16}", confirmation_id):
            raise ServiceError(404, "not_found", "Підтвердження не знайдено або строк минув.")
        return await svc.confirm(p, confirmation_id, body.approve)

    @app.get("/v1/traces/{trace_id}")
    async def get_trace(trace_id: str, p: Principal = Depends(principal),
                        svc: AgentService = Depends(svc_dep)) -> PlainTextResponse:
        if not p.admin:
            raise HTTPException(403, "admin only")
        if not re.fullmatch(r"[0-9a-f]{12}", trace_id):
            raise HTTPException(404)
        path = svc.api.traces_dir / f"{trace_id}.jsonl"
        if not path.exists():
            raise HTTPException(404)
        return PlainTextResponse(await asyncio.to_thread(path.read_text, encoding="utf-8"),
                                 media_type="application/x-ndjson")

    return app


def _no_cache(request: Request) -> bool:
    return "no-cache" in (request.headers.get("cache-control") or "").lower()


def _log_extra(resp: AskResponse) -> dict[str, Any]:
    return {"cached": resp.cached, "stop_reason": resp.stop_reason, "model": resp.model,
            "fallback": resp.fallback_used, "cost_usd": resp.usage.cost_usd,
            "tokens": resp.usage.input_tokens + resp.usage.output_tokens, "guardrails": resp.guardrails}


app = create_app()
