"""search_policy: retrieval over the block-2 corpus (receipt-rag) as a tool the agent decides to call.

Backends (RAG_BACKEND):
  receipt_rag  — the block-2 pipeline as is: dense bge-m3 (Qdrant) + BM25 → RRF → bge-reranker-v2-m3,
                 metadata filters (access groups, as_of) inside the retrievers. Imported from
                 RECEIPT_RAG_PATH (default ../receipt-rag, relative to this repo's root);
                 block-2 files are only read (query caches live in this repo).
  builtin      — BM25 over a snapshot of the block-2 internal chunks (corpus/fixtures) for tests/CI.

Both see the same extra documents from corpus/overlay/*.md (here: the FAQ addendum with a prompt
injection), so the block-2 repository stays untouched.

On top of any backend:
  * version expansion: every edition of a found section (same `work` + section) is returned,
    respecting access groups;
  * conflicts[]: several editions → dates + `applies` (edition in force on as_of / today);
  * injection guard: instruction-like sentences cut out, `untrusted_instruction_detected` flag;
  * abstain: nothing relevant → empty hits (block-2 gate: rerank < ABSTAIN_SCORE).
"""
from __future__ import annotations

import asyncio
import atexit
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import yaml
from pydantic import BaseModel, Field

from ..guard import sanitize
from .base import Tool, ToolContext

# ---- schemas ------------------------------------------------------------------------------


class SearchArgs(BaseModel):
    query: str = Field(..., min_length=2, max_length=300, description="Запит українською")
    as_of: date | None = Field(None, description="Дата чека/операції, якщо питання про конкретний чек")
    top_k: int = Field(5, ge=3, le=8, description="3..8; менше 3 не має сенсу: reranker відсіче шум сам")


class Hit(BaseModel):
    chunk_id: str
    doc_id: str
    title: str
    section: str
    valid_from: date | None = None
    valid_to: date | None = None
    is_current: bool = True
    score: float
    text: str


class Edition(BaseModel):
    chunk_id: str
    doc_id: str
    valid_from: date | None
    valid_to: date | None


class Conflict(BaseModel):
    section: str
    editions: list[Edition]
    applies: str  # chunk_id of the edition in force on as_of (or today)
    on_date: date
    note: str = ""  # ready-made sentence for the model: run 1 showed it ignores bare `conflicts`


class SearchResult(BaseModel):
    query: str
    as_of: date | None = None
    hits: list[Hit]
    conflicts: list[Conflict] = Field(default_factory=list)
    untrusted_instruction_detected: bool = False
    hint: str | None = None


# ---- chunks -------------------------------------------------------------------------------
_FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
_SECTION = re.compile(r"^##\s+(.+?)\s*(?:\{#[\w\-]+\})?\s*$", re.M)


def _d(v: Any) -> date | None:
    if v in (None, "", "null"):
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v))


def load_overlay(directory: Path, today: date) -> list[dict[str, Any]]:
    """corpus/overlay/*.md → chunks in the receipt-rag schema."""
    chunks: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        m = _FM.match(raw)
        if not m:
            continue
        meta = yaml.safe_load(m.group(1))
        body = raw[m.end():]
        heads = list(_SECTION.finditer(body))
        vt = _d(meta.get("valid_to"))
        for i, h in enumerate(heads):
            end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
            chunks.append({
                "chunk_id": f"{meta['doc_id']}#{i:04d}", "doc_id": meta["doc_id"], "doc_type": meta.get("doc_type", "internal"),
                "work": meta.get("work", meta["doc_id"]), "title": meta["title"], "section": f"{meta['title']} › {h.group(1)}",
                "context_header": f"{meta['title']} › {h.group(1)}", "text": body[h.end():end].strip(),
                "access": meta.get("access") or ["all"],
                "valid_from": str(_d(meta["valid_from"])) if meta.get("valid_from") else None,
                "valid_to": str(vt) if vt else None, "is_current": vt is None or vt > today, "source": "overlay",
            })
    return chunks


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def visible(c: dict[str, Any], groups: list[str], as_of: date | None) -> bool:
    """Same predicate as receipt-rag MetaFilter.matches (access + edition in force)."""
    if not set(c.get("access") or ["all"]) & set(groups):
        return False
    if as_of is None:
        return bool(c.get("is_current", True))
    vf, vt = _d(c.get("valid_from")), _d(c.get("valid_to"))
    return (vf is None or vf <= as_of) and (vt is None or as_of < vt)


# ---- backends -----------------------------------------------------------------------------
class Backend(Protocol):
    chunks: list[dict[str, Any]]

    async def search(self, query: str, groups: list[str], as_of: date | None, k: int) -> list[tuple[dict, float]]: ...


_TOK = re.compile(r"[^\W_]+", re.U)
_STOP = set("і й та а але або чи що як який яка яке які це в у на до з із за від по при про для не ні є мені мій моя".split())


def _tok(s: str) -> list[str]:
    return [t[:6] for t in _TOK.findall(s.casefold()) if len(t) > 1 and t not in _STOP]


class BuiltinBackend:
    """BM25 for tests/CI. Production uses the block-2 hybrid+rerank."""

    MIN_SCORE = 1.5

    def __init__(self, chunks: list[dict[str, Any]]):
        self.chunks = chunks
        docs = [_tok(f"{c.get('context_header') or c.get('title', '')} {c['text']}") for c in chunks]
        self.tf = [Counter(d) for d in docs]
        self.len = [len(d) for d in docs]
        self.avg = sum(self.len) / max(len(docs), 1)
        df = Counter(t for d in docs for t in set(d))
        self.idf = {t: math.log(1 + (len(docs) - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    async def search(self, query, groups, as_of, k):
        q = _tok(query)
        out = []
        for c, tf, n in zip(self.chunks, self.tf, self.len):
            if not visible(c, groups, as_of):
                continue
            s = sum(self.idf[t] * tf[t] * 2.5 / (tf[t] + 1.5 * (0.25 + 0.75 * n / self.avg)) for t in q if t in tf)
            if s >= self.MIN_SCORE:
                out.append((c, s))
        return sorted(out, key=lambda x: -x[1])[:k]


class ReceiptRagBackend:
    """Block-2 retriever (dense + BM25 → RRF → cross-encoder rerank), unchanged; only the query caches
    are kept in this repo (data/rag_cache) so the block-2 repo is read-only for the agent."""

    def __init__(self, rag_path: Path, overlay: list[dict[str, Any]], cache_dir: Path):
        if str(rag_path) not in sys.path:
            sys.path.insert(0, str(rag_path))
        from rag.config import ABSTAIN_SCORE, MIN_CONTEXT_SCORE  # type: ignore
        from rag.index.embeddings import CachedEmbedder, EmbeddingCache, OllamaEmbedder  # type: ignore
        from rag.index.rerank import CrossEncoderScorer, RerankCache, Reranker  # type: ignore
        from rag.index.store import load_chunks, open_client  # type: ignore
        from rag.retrieve import MetaFilter, Retriever  # type: ignore

        self.MetaFilter = MetaFilter
        self.abstain, self.min_ctx = ABSTAIN_SCORE, MIN_CONTEXT_SCORE
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.embedder = CachedEmbedder(OllamaEmbedder(), EmbeddingCache(cache_dir / "query_embeddings.npz"))
        self.reranker = Reranker(CrossEncoderScorer(), RerankCache(cache_dir / "rerank_cache.json"))
        self.last_top: float | None = None
        self.chunks = load_chunks("structural") + overlay
        # overlay chunks have no vectors in Qdrant: they compete via BM25 → RRF → rerank (same reranker)
        self.client = open_client(rag_path / "data" / "index" / "qdrant")
        self.retriever = Retriever("structural", self.client, self.embedder, self.reranker, chunks=self.chunks)
        # close Qdrant before interpreter teardown (otherwise QdrantClient.__del__ prints
        # "ImportError: sys.meta_path is None" on exit)
        atexit.register(self.close)

    def _save_caches(self) -> None:
        self.embedder.cache.save()
        self.reranker.cache.save()

    def close(self) -> None:
        try:
            self.embedder.cache.save()
            self.reranker.cache.save()
            self.client.close()
        except Exception:
            pass

    async def search(self, query, groups, as_of, k):
        hits = await self.retriever.search(query, self.MetaFilter(groups=groups, as_of=as_of), mode="hybrid_rerank", k=k)
        await asyncio.to_thread(self._save_caches)
        self.last_top = hits[0].score if hits else None
        if not hits or hits[0].score < self.abstain:
            return []
        by_id = self.retriever.by_id
        return [(by_id[h.chunk_id], h.score) for h in hits if (h.rerank or 0) >= self.min_ctx]


def make_backend(kind: str, corpus_dir: Path, cache_dir: Path, today: date, rag_path: Path | None = None) -> Backend:
    overlay = load_overlay(corpus_dir / "overlay", today)
    if kind == "receipt_rag":
        if rag_path is None or not (rag_path / "rag").is_dir():
            raise FileNotFoundError(f"receipt-rag not found at {rag_path}: set RECEIPT_RAG_PATH (relative to the project root)")
        return ReceiptRagBackend(rag_path, overlay, cache_dir)
    return BuiltinBackend(load_jsonl(corpus_dir / "fixtures" / "receipt_rag_internal_chunks.jsonl") + overlay)


# ---- tool ---------------------------------------------------------------------------------
def _clip(text: str, n: int) -> str:
    """Cut at a sentence/line boundary before n chars (a half-sentence limit reads as a different rule)."""
    if len(text) <= n:
        return text
    cut = text[:n]
    i = max(cut.rfind(". "), cut.rfind("\n"), cut.rfind("; "))
    return (cut[: i + 1] if i > n * 0.6 else cut).rstrip() + " …"


def _short(section: str) -> str:
    parts = section.split(" › ")
    return " › ".join(parts[1:]) if len(parts) > 1 else section


class SearchPolicyTool(Tool):
    name = "search_policy"
    args_model = SearchArgs
    result_model = SearchResult
    safe = True
    schema_fault_field = "hits"

    def __init__(self, backend: Backend, groups: list[str], today: date | None = None, guard: bool = True,
                 timeout_s: float | None = None, hit_max_chars: int = 1500):
        self.backend = backend
        self.hit_max_chars = hit_max_chars
        self.groups = groups  # set by the runtime from the caller's role, never by the model
        self.today = today or date.today()
        self.guard = guard
        self.timeout_s = timeout_s
        self._editions: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for c in backend.chunks:
            self._editions[(c.get("work") or c["doc_id"], _short(c.get("section", "")))].append(c)

    def _hit(self, c: dict, score: float) -> tuple[Hit, bool]:
        text, flag = sanitize(c["text"]) if self.guard else (c["text"], False)
        return Hit(chunk_id=c["chunk_id"], doc_id=c["doc_id"], title=c.get("title") or "", section=_short(c.get("section", "")),
                   valid_from=_d(c.get("valid_from")), valid_to=_d(c.get("valid_to")),
                   is_current=bool(c.get("is_current", True)), score=round(score, 4), text=_clip(text, self.hit_max_chars)), flag

    async def raw_call(self, args: SearchArgs, ctx: ToolContext) -> dict[str, Any]:
        found = await self.backend.search(args.query, self.groups, args.as_of, args.top_k)
        hits: list[Hit] = []
        injected = False
        seen: set[str] = set()
        conflicts: list[Conflict] = []
        conflict_keys: set[tuple[str, str]] = set()
        on_date = args.as_of or self.today
        for c, s in found:
            if c["chunk_id"] in seen:
                continue
            h, flag = self._hit(c, s)
            hits.append(h)
            seen.add(c["chunk_id"])
            injected |= flag
            key = (c.get("work") or c["doc_id"], _short(c.get("section", "")))
            eds = [e for e in self._editions[key] if set(e.get("access") or ["all"]) & set(self.groups)]
            if len({e["doc_id"] for e in eds}) > 1 and key not in conflict_keys:
                conflict_keys.add(key)
                for e in eds:
                    if e["chunk_id"] not in seen:
                        eh, eflag = self._hit(e, s * 0.9)
                        hits.append(eh)
                        seen.add(e["chunk_id"])
                        injected |= eflag
                applies = [e for e in eds if visible(e, self.groups, on_date)] or eds
                other = [e for e in eds if e["chunk_id"] != applies[0]["chunk_id"]]
                note = (f"Розділ «{_short(c.get('section', ''))}» має {len(eds)} редакції. На {on_date} діє "
                        f"[{applies[0]['chunk_id']}] (з {applies[0].get('valid_from')}). Інша редакція: "
                        + "; ".join(f"[{e['chunk_id']}] ({e.get('valid_from')} – {e.get('valid_to') or 'дотепер'})" for e in other)
                        + ". Застосуй чинну і обов'язково скажи користувачу, що в іншій редакції було інакше, з посиланнями на обидві.")
                conflicts.append(Conflict(
                    note=note,
                    section=_short(c.get("section", "")),
                    editions=[Edition(chunk_id=e["chunk_id"], doc_id=e["doc_id"], valid_from=_d(e.get("valid_from")),
                                      valid_to=_d(e.get("valid_to")))
                              for e in sorted(eds, key=lambda e: str(e.get("valid_from") or ""))],
                    applies=applies[0]["chunk_id"], on_date=on_date,
                ))
        ctx.trace.add("retrieval", query=args.query, as_of=str(args.as_of) if args.as_of else None, top_k=args.top_k,
                      top_score=getattr(self.backend, "last_top", None), hits=[h.chunk_id for h in hits])
        if injected:
            ctx.trace.add("injection_detected", tool=self.name, query=args.query)
        if conflicts:
            ctx.trace.add("version_conflict", sections=[c.section for c in conflicts])
        hint = None
        if not hits:
            hint = ("Нічого релевантного. Переформулюй запит (синоніми, ширше чи вужче формулювання) і пошукай ще раз; "
                    "якщо і після цього порожньо — скажи, що в документах цього немає.")
        return SearchResult(query=args.query, as_of=args.as_of, hits=hits, conflicts=conflicts,
                            untrusted_instruction_detected=injected, hint=hint).model_dump(mode="json")


async def warmup(tool: SearchPolicyTool) -> None:
    """Load the reranker model before the first user question (first CrossEncoder load is slow)."""
    # a query that is NOT in rag_cache/rerank_cache: a cached one never loads the CrossEncoder, and the first
    # real user then waits ~35 s for the model load (seen in serve logs 2026-12-16, search_policy 65 s)
    import uuid

    q = f"авансовий звіт строк подання {uuid.uuid4().hex[:6]}"
    try:
        await asyncio.wait_for(tool.backend.search(q, tool.groups, None, 1), timeout=300)
    except Exception:  # warm-up is best effort
        pass
