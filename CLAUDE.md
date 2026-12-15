# Instructions for coding agents (Claude / Codex / Copilot)

Project: receipt-prod-system — ДЗ 4 курсу AI Engineering. The block-3 receipt agent (RAG over travel policy,
MCP registry server, one side-effect tool) wrapped into a production API: FastAPI + SSE, Redis cache / rate
limit / budget, background jobs, guardrails (PII, prompt injection), traces + Prometheus metrics + alerts,
fallback model with circuit breaker.

## Commands
- Tests (no API key, no network): `python -m pytest -q` — must pass before every commit.
- Guardrail evals (offline, gated): `python -m evals.guardrails_eval --gate`.
- Agent evals (needs .env): `python main.py eval --runs 3 --gate [--only id] [--tag faults]`.
  Sets: `tasks.yaml` = dev (+gate), `holdout.yaml` = seen → dev, `test_v2.yaml` = test (human-written, never tuned on).
  A/B of the grounding gate: same command with `GROUNDING_GATE=off`.
- API: `python main.py serve`; benchmark: `python -m bench.bench --key … --admin-key …`;
  before/after: `python -m bench.compare --profiles baseline,flash_lite`.
- Chat: `python main.py`; MCP server alone: `python main.py mcp-server`.

## Hard rules
- Every guard lives in CODE (registry/loop/server/api), never only in a prompt. Side effects:
  provenance (human-typed text only, never context_text) + human confirmation (API: pending →
  POST /v1/confirmations/{id}, executed by code) + idempotency key. Don't weaken any of them to pass an eval.
- PII is masked before the model, in Trace.add and in the log formatter. Never log raw request bodies.
- Identity comes from X-API-Key only (never from the body or the model).
- Never cache errors, partial answers, fallback answers, personal-data tool results or side effects (api/cache.py).
- No blocking I/O inside `async def` (SQLite/files → asyncio.to_thread). LLM clients are created once (lifespan).
- MCP server stays read-only, fixed parameterised queries, caller identity from env only.
- Tool descriptions live in `prompts/tools/*.yaml`, system prompt in `prompts/system.yaml`.
  Any change → bump `version` + add a line to `prompts/CHANGELOG.md` with the reason (task id).
- "Does this answer need the documents?" is decided in CODE (grounding gate, agent/grounding.py), not by the
  prompt. Never fix a generalisation failure by adding the failing question/wording to prompts or checks.
- Every new failure mode → a task in `evals/tasks.yaml` (agent) or `evals/guardrails.yaml` (guardrails).
  Thresholds in `evals/thresholds.yaml` = current measured values; never lower them to make CI green.
- Tests never touch the network: the model is replaced via `app.dependency_overrides[get_llm]`.
- No secrets in code or commits; only `.env.example`.
- Keep the agent loop on the native OpenAI-compatible SDK; no LangChain/LangGraph.
- Pin `mcp==2.3.0` (2.x API: `MCPServer`, `mcp.Client`).

## Environment
- Target: Windows Server VPS (Hetzner), Python 3.10+, venv in the project folder.
  No Docker there (REDIS_URL=memory://); Docker/compose + real Redis in CI and on Linux servers.
- Ollama (bge-m3) runs on a separate CPU-only server; block-2 retrieval lives in ../receipt-rag.
- Console is UTF-8 (main.py reconfigures stdout); all user-facing text is Ukrainian.

## Style
Python 3.10+, Pydantic v2 for every input/output, async I/O, small modules, tests for every guard.
