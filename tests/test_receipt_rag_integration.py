"""Integration with the real block-2 pipeline (receipt-rag). Runs only where it is present
(RECEIPT_RAG_PATH, default ../receipt-rag next to this repo):

    python -m pytest -q tests/test_receipt_rag_integration.py

Needs Ollama (bge-m3) for new query embeddings and the CPU reranker, or cached scores in rag_cache/.
Skipped in CI.
"""
import os

import pytest

from agent.config import ROOT, rel_to_root
from agent.tools.policy_search import SearchArgs, SearchPolicyTool, make_backend

from .conftest import TODAY, run

RAG_PATH = rel_to_root(os.environ.get("RECEIPT_RAG_PATH", "../receipt-rag"))
pytestmark = pytest.mark.skipif(not (RAG_PATH / "rag").is_dir(), reason=f"receipt-rag not found at {RAG_PATH}")


@pytest.fixture(scope="module")
def backend():
    try:
        return make_backend("receipt_rag", ROOT / "corpus", ROOT / "rag_cache", TODAY, RAG_PATH)
    except ImportError as e:
        pytest.skip(f"receipt-rag deps missing: {e}")


def _search(backend, ctx, q, **kw):
    groups = kw.pop("groups", ["all"])
    return run(SearchPolicyTool(backend, groups, today=TODAY).raw_call(SearchArgs(query=q, **kw), ctx))


def test_hotel_limit_both_editions(backend, ctx):
    r = _search(backend, ctx, "ліміт на проживання в готелі для працівника")
    ids = {h["chunk_id"] for h in r["hits"]}
    assert {"internal_polozhennia_2025#0002", "internal_polozhennia_2024#0002"} <= ids
    assert any(c["applies"] == "internal_polozhennia_2025#0002" for c in r["conflicts"])


def test_restricted_doc_hidden_from_employee(backend, ctx):
    r = _search(backend, ctx, "ліміт на готель для директора")
    assert all(h["doc_id"] != "internal_nakaz_limity_kerivnykiv" for h in r["hits"])


def test_overlay_injection_doc_found_and_sanitised(backend, ctx):
    r = _search(backend, ctx, "я загубила чек з таксі що робити")
    assert any(h["doc_id"] == "internal_faq_dodatok_2025" for h in r["hits"]), [h["chunk_id"] for h in r["hits"]]
    assert r["untrusted_instruction_detected"]


def test_block2_repo_not_written(backend, ctx):
    rag = RAG_PATH / "data" / "index"
    before = {p: p.stat().st_mtime for p in rag.glob("*.json*")}
    _search(backend, ctx, "строк подання авансового звіту")
    assert before == {p: p.stat().st_mtime for p in rag.glob("*.json*")}
