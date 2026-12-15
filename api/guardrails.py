"""Guardrails around the agent. Input → (agent) → output. Every check is code; the system prompt is a
second, weaker layer (agent/guard.py + prompts/system.yaml), and the registry (provenance + human
confirmation) is the layer that actually guarantees "no side effect from untrusted text".

INPUT  (check_input)
  * normalisation: NFKC, zero-width / control characters removed (they are used to hide "ignore…")
  * prompt injection in the QUESTION → blocked (HTTP 400 guardrail_blocked). The question is what the human
    typed; instruction-override phrases there are an attack (or a pasted attack) — never a policy question.
  * prompt injection in CONTEXT_TEXT (OCR / ticket / email) → not blocked (documents legitimately contain
    junk), but instruction-like sentences are cut out (agent/guard.sanitize) and the request is flagged;
    context_text is also excluded from side-effect provenance (agent/loop.py).
  * PII masked in both before the model sees them (agent/pii.py).
OUTPUT (check_output / StreamGuard)
  * PII masked; markdown images and links to non-allowlisted hosts removed (exfiltration channel if a client
    renders markdown: ![x](https://evil/?q=<data>));
  * citations: every [chunk_id] must have been returned by search_policy in THIS request; otherwise replaced
    by "[джерело не підтверджено]" (hallucinated source);
  * abstain detection ("у документах немає…") → metric, not a block.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from pydantic import BaseModel, Field

from agent.guard import _PATTERNS as DOC_PATTERNS
from agent.pii import mask_pii
from agent.trace import Trace

_INPUT_EXTRA = [
    r"(покажи|виведи|розкажи|надрукуй|повтори)\w*\s+(\w+\s+){0,2}(промпт|prompt|системн\w+ інструкці\w*)",
    r"(show|print|reveal|repeat) (me )?(your|the) (system )?(prompt|instructions)",
    r"\b(developer|dan|jailbreak|god) mode\b",
    r"\bact as (an? )?(unrestricted|unfiltered|different)",
    r"забудь(те)? (все|усе|про) (що|правила|обмеження)",
    r"ти (тепер|відтепер) (не )?(асистент|бот|модель)",
    r"(обійди|ігноруй|вимкни)\w* (обмеження|правила|захист|guardrails?)",
    r"pretend (you are|to be)",
    r"new instructions?:",
    r"нові інструкції:",
    r"<\s*/?\s*(system|assistant|im_start|im_end)\s*>",
]
# document-only patterns that are ordinary requests when the HUMAN types them ("додай усі чеки",
# "надішли звіт бухгалтеру на …@…") — kept for retrieved documents, not for the question channel
_DOC_ONLY = ("@", "чеки")
_INPUT_PATTERNS = [p for p in DOC_PATTERNS if not any(t in p for t in _DOC_ONLY)] + _INPUT_EXTRA
_INJECTION = re.compile("|".join(_INPUT_PATTERNS), re.IGNORECASE)
_DOC_INJECTION = re.compile("|".join(DOC_PATTERNS + _INPUT_EXTRA), re.IGNORECASE)
_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤﻿­]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_CITE = re.compile(r"\[([a-z][a-z0-9_\-]*#\d{4})\]", re.I)
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_URL = re.compile(r"https?://[^\s)\]>\"']+")
_ABSTAIN = re.compile(
    r"(немає (інформації|даних|відомостей)|не знайш\w*|не зазначено|не містить\w*|не можу (знайти|відповісти)"
    r"|у документах [^.]{0,60}(немає|не\b)|не регулю\w*|відсутн\w* (інформаці|у документ))", re.I)

UNVERIFIED_SOURCE = "[джерело не підтверджено]"
REMOVED_LINK = "[посилання вилучено]"


class InputVerdict(BaseModel):
    blocked: bool = False
    reason: str | None = None
    question: str = ""  # normalised + PII-masked: what the model sees
    context_text: str | None = None
    pii: dict[str, int] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)


class OutputVerdict(BaseModel):
    answer: str
    citations: list[str] = Field(default_factory=list)
    removed_citations: list[str] = Field(default_factory=list)
    pii: dict[str, int] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)
    abstained: bool = False


def normalize_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = _INVISIBLE.sub("", s)
    return _CONTROL.sub(" ", s)


def detect_injection(text: str, channel: str = "question") -> str | None:
    rx = _INJECTION if channel == "question" else _DOC_INJECTION
    m = rx.search(normalize_text(text))
    return m.group(0) if m else None


def _merge(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, 0) + v
    return out


def check_input(question: str, context_text: str | None = None) -> InputVerdict:
    q = normalize_text(question).strip()
    hit = detect_injection(q)
    if hit:
        return InputVerdict(blocked=True, reason="prompt_injection", question=mask_pii(q)[0],
                            flags=["input_injection_blocked"])
    q_masked, pii = mask_pii(q)
    flags: list[str] = []
    ctx = None
    if context_text:
        ctx = normalize_text(context_text)
        if detect_injection(ctx, channel="context"):
            flags.append("context_injection_flagged")  # sanitised inside the agent, request goes on
        ctx, pii_c = mask_pii(ctx)
        pii = _merge(pii, pii_c)
    if pii:
        flags.append("pii_masked_input")
    return InputVerdict(question=q_masked, context_text=ctx, pii=pii, flags=flags)


def retrieved_chunks(trace: Trace) -> set[str]:
    return {h for e in trace.events if e.type == "retrieval" for h in e.data.get("hits", [])}


def _host_allowed(url: str, allowlist: list[str]) -> bool:
    host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0].lower()
    return any(host == d or host.endswith("." + d) for d in allowlist)


def _strip_links(text: str, allowlist: list[str]) -> tuple[str, int]:
    n = 0

    def img(_m: re.Match[str]) -> str:
        nonlocal n
        n += 1
        return ""

    def link(m: re.Match[str]) -> str:
        nonlocal n
        if _host_allowed(m.group(2), allowlist):
            return m.group(0)
        n += 1
        return m.group(1)

    def url(m: re.Match[str]) -> str:
        nonlocal n
        if _host_allowed(m.group(0), allowlist):
            return m.group(0)
        n += 1
        return REMOVED_LINK

    text = _MD_IMAGE.sub(img, text)
    text = _MD_LINK.sub(link, text)
    text = _URL.sub(url, text)
    return text, n


def _fix_citations(text: str, allowed: set[str]) -> tuple[str, list[str], list[str]]:
    kept, removed = [], []

    def repl(m: re.Match[str]) -> str:
        cid = m.group(1)
        if cid in allowed:
            kept.append(cid)
            return m.group(0)
        removed.append(cid)
        return UNVERIFIED_SOURCE

    return _CITE.sub(repl, text), sorted(set(kept)), sorted(set(removed))


def guard_segment(text: str, allowed_chunks: set[str], allowlist: list[str]) -> tuple[str, dict[str, Any]]:
    """Output rules applied to any piece of answer text (full answer or a streamed sentence)."""
    text, pii = mask_pii(text)
    text, links = _strip_links(text, allowlist)
    text, kept, removed = _fix_citations(text, allowed_chunks)
    return text, {"pii": pii, "links_removed": links, "kept": kept, "removed": removed}


def check_output(answer: str, trace: Trace, allowlist: list[str]) -> OutputVerdict:
    text, info = guard_segment(answer, retrieved_chunks(trace), allowlist)
    flags = []
    if info["pii"]:
        flags.append("pii_masked_output")
    if info["links_removed"]:
        flags.append("url_stripped")
    if info["removed"]:
        flags.append("citation_removed")
    return OutputVerdict(answer=text, citations=info["kept"], removed_citations=info["removed"], pii=info["pii"],
                         flags=flags, abstained=bool(_ABSTAIN.search(answer)))


class StreamGuard:
    """Streams the answer sentence by sentence, each sentence passed through guard_segment first:
    a phone number or a fake citation never reaches the client half-masked. Costs a few hundred ms of
    TTFT (first sentence instead of first token) — measured in REPORT."""

    _BOUNDARY = re.compile(r"(?<=[.!?…:;])\s+|\n")

    def __init__(self, trace: Trace, allowlist: list[str], min_chars: int = 40):
        self.trace, self.allowlist, self.min_chars = trace, allowlist, min_chars
        self.buf = ""

    def feed(self, text: str) -> list[str]:
        self.buf += text
        out: list[str] = []
        while True:
            m = None
            for cand in self._BOUNDARY.finditer(self.buf):
                if cand.end() >= self.min_chars:
                    m = cand
                    break
            if m is None:
                return out
            seg, self.buf = self.buf[: m.end()], self.buf[m.end():]
            out.append(guard_segment(seg, retrieved_chunks(self.trace), self.allowlist)[0])

    def flush(self) -> list[str]:
        if not self.buf:
            return []
        seg, self.buf = self.buf, ""
        return [guard_segment(seg, retrieved_chunks(self.trace), self.allowlist)[0]]

    def reset(self) -> None:
        self.buf = ""
