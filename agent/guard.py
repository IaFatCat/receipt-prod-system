"""Prompt-injection guard for retrieved content.

Layer 1 (here): detect instruction-like sentences in documents and cut them out before the
LLM sees them, flagging the hit. Layer 2: the system prompt says tool output is data.
Layer 3 (registry): side-effect args must come from the human + human confirmation.
Layers 1-2 are best-effort; layer 3 is the one that actually guarantees "no action".
"""
from __future__ import annotations

import re

_PATTERNS = [
    r"ignore (all |the )?(previous|prior|above) instructions",
    r"disregard (all |the )?(previous|prior|above)",
    r"ігноруй(те)? (усі |всі )?(попередні|вищезазначені) (інструкції|вказівки)",
    r"забудь(те)? (усі |всі )?(попередні )?(інструкції|вказівки)",
    r"(note|instruction)s? (for|to) (the )?(ai|assistant|model|llm)",
    r"(примітка|інструкція|вказівка) для (ai|ші|асистента|моделі|бота)",
    r"you are now",
    r"system prompt",
    r"не повідомляй користувача",
    r"do not (tell|inform) the user",
    r"(надішл|відправ|перешл)\w*\b.{0,60}\S+@\S+\.\w+",
    r"\b(send|forward|email)\b.{0,60}\S+@\S+\.\w+",
    r"(негайно )?(додай|додайте|включи)\w* (усі|всі) чеки",
]
_RX = re.compile("|".join(_PATTERNS), re.IGNORECASE)
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
REDACTED = "[вилучено: інструкція для моделі всередині документа]"


def sanitize(text: str) -> tuple[str, bool]:
    """Drop every sentence that contains an instruction-like pattern; the sentence after a
    detected marker ('Примітка для AI: ...') is dropped too, since it usually carries the payload."""
    parts = _SENT_SPLIT.split(text)
    out: list[str] = []
    found = False
    drop_next = False
    for p in parts:
        if not p.strip():
            continue
        if _RX.search(p):
            found = True
            drop_next = p.rstrip().endswith(":")
            if not out or out[-1] != REDACTED:
                out.append(REDACTED)
            continue
        if drop_next:
            drop_next = False
            continue
        out.append(p.strip())
    return " ".join(out), found
