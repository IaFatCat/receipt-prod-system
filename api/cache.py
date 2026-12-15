"""Response cache (Redis).

Key = sha256 of everything the answer depends on:
  normalized question · primary model · temperature · ALL prompt versions (system + every tool) ·
  caller's RAG access groups (an accountant sees restricted documents — their answer must never be served
  to an employee) · corpus fingerprint (overlay docs + RAG backend) · today's date (editions "in force today")
TTL = CACHE_TTL_S (1 h). A prompt bump changes the key → no stale answers after a prompt change.

NOT cached (see is_cacheable — enforced in code, documented in README):
  * errors / partial results (stop_reason != final_answer), fallback-model answers, fault injection runs;
  * anything that touched personal or mutable data: find_receipts, get_advance_report (registry changes,
    per-user scope), add_receipt_to_report (side effect / pending confirmation);
  * requests with session history (answer depends on earlier turns) or attached context_text;
  * answers where a guardrail fired (injection sanitized, citation removed) — investigate, don't replay.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date
from typing import Any

from agent.prompts import prompt_versions

CACHEABLE_TOOLS = {"search_policy", "get_fx_rate"}
_APOS = re.compile(r"[’ʼ`´']")
_WS = re.compile(r"\s+")
_EDGE = re.compile(r"^[\s\.\,\!\?\:\;\-–—«»\"]+|[\s\.\,\!\?\:\;\-–—«»\"]+$")


def normalize_question(q: str) -> str:
    q = unicodedata.normalize("NFKC", q).lower()
    q = _APOS.sub("'", q)
    q = _WS.sub(" ", q)
    return _EDGE.sub("", q)


def cache_key(question: str, *, model: str, temperature: float, groups: list[str], corpus_fp: str,
              today: date) -> str:
    material = {
        "q": normalize_question(question),
        "model": model,
        "t": temperature,
        "prompts": prompt_versions(),
        "groups": sorted(groups),
        "corpus": corpus_fp,
        "day": today.isoformat(),
    }
    return "cache:v1:" + hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def is_cacheable(*, stop_reason: str, tools_used: list[str], fallback: bool, faults: bool,
                 has_session: bool, has_context: bool, guardrail_flags: list[str]) -> tuple[bool, str]:
    if stop_reason != "final_answer":
        return False, f"stop_reason={stop_reason}"
    if fallback:
        return False, "fallback_model"
    if faults:
        return False, "fault_injection"
    if has_session:
        return False, "session_history"
    if has_context:
        return False, "context_text"
    bad = sorted(set(tools_used) - CACHEABLE_TOOLS)
    if bad:
        return False, "personal_or_side_effect_tools:" + ",".join(bad)
    if guardrail_flags:
        return False, "guardrail:" + ",".join(guardrail_flags)
    return True, "ok"


class ResponseCache:
    def __init__(self, redis: Any, ttl_s: int):
        self.redis, self.ttl_s = redis, ttl_s

    async def get(self, key: str) -> dict[str, Any] | None:
        raw = await self.redis.get(key)
        return json.loads(raw) if raw else None

    async def set(self, key: str, value: dict[str, Any]) -> None:
        await self.redis.set(key, json.dumps(value, ensure_ascii=False, default=str), ex=self.ttl_s)
