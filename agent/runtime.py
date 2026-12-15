"""Wiring: settings → tools (local + MCP) → registry → agent."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import AsyncIterator

from mcp_server.db import seed

from .config import ROOT, Settings
from .llm import LLM, make_llm
from .loop import Agent
from .memory import FactStore, ShortTermMemory
from .tools.base import Confirmer, deny_all
from .tools.faults import FaultInjector
from .tools.fx_rate import FxRateTool
from .tools.mcp_tools import mcp_tools
from .tools.policy_search import SearchPolicyTool, make_backend, warmup
from .tools.registry import ToolRegistry
from .tools.report import AddReceiptTool, ReportStore


_BACKENDS: dict = {}
RAG_CACHE = ROOT / "rag_cache"  # query embeddings + rerank scores, committed → reproducible eval reruns


def _backend(s: Settings, today: date) -> tuple[object, bool]:
    """One backend per process: the block-2 retriever loads Qdrant + BM25 + reranker once (eval reuses it).
    Returns (backend, is_new)."""
    key = (s.rag_backend, str(s.corpus_dir), today)
    new = key not in _BACKENDS
    if new:
        _BACKENDS[key] = make_backend(s.rag_backend, s.corpus_dir, RAG_CACHE, today, s.receipt_rag_path)
    return _BACKENDS[key], new


@asynccontextmanager
async def build_agent(
    s: Settings,
    llm: LLM | None = None,
    confirmer: Confirmer = deny_all,
    memory: ShortTermMemory | None = None,
    today: date | None = None,
    use_mcp: bool = True,
    warm: bool = True,
) -> AsyncIterator[Agent]:
    llm = llm or make_llm(s)  # fail fast (missing SDK/key) before spawning the MCP subprocess
    seed(s.mcp_db_path)
    today = today or date.today()
    backend, is_new = _backend(s, today)
    search = SearchPolicyTool(backend, groups=s.rag_groups, today=today, guard=s.injection_guard,
                              timeout_s=s.rag_timeout_s, hit_max_chars=s.search_hit_max_chars)
    if s.rag_backend == "receipt_rag" and warm and is_new:
        await warmup(search)
    local = [
        search,
        FxRateTool(source=s.fx_source),
        AddReceiptTool(ReportStore(s.data_dir / "reports.db")),
    ]
    facts = FactStore(s.data_dir / "memory.db", s.fact_ttl_days, s.correction_ttl_days)
    faults = FaultInjector(s.faults)

    def make(tools) -> Agent:
        return Agent(s, llm, ToolRegistry(tools, faults), memory=memory, facts=facts,
                     confirmer=confirmer, today=today)

    if use_mcp:
        async with mcp_tools(s) as remote:
            yield make([*local, *remote])
    else:
        yield make(local)
