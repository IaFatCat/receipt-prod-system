"""Grounding gate: the decision "does this answer need the documents?" is enforced in CODE.

Why (block-3 mentor feedback, REPORT §5.1 of block 3): on its own 32 tasks the agent scored 98%, on 10 new
colloquial questions 30%. In 10 of 30 runs it never called `search_policy` and answered "according to the
company policy" from general knowledge; in 15 of 30 the answer had no `[chunk_id]`. The system prompt
said "always search" — a rule that lives only in the prompt does not survive new wording.

The gate runs when the model produces a final answer (not on every step, so tool-driven flows and small
talk cost nothing extra):

  1. no `search_policy` in this request + the draft states rules / limits / deadlines / document
     requirements → the draft is discarded (SSE `retract`), CODE runs `search_policy(query=<the user's
     question>)` and the model answers again from those results (it may search more);
  2. search happened, but the draft cites nothing or cites chunk_ids that were not retrieved, and it
     states rules → one repair turn: cite the retrieved fragments or say the documents do not cover it;
  3. still unsupported after that → the answer goes out with an explicit "not confirmed by the
     documents" note, and the trace records `grounding_final{grounded: false}` (a metric, not a hidden fail).

"States rules" is decided by a small single-purpose classifier (one short LLM call, JSON out) with a
regex fallback when the call fails. A classifier for one yes/no question generalises to new wording far
better than an instruction buried in a long system prompt — and it is measured separately (evals).
"""
from __future__ import annotations

import json
import re
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from .llm import LLM, LLMError
from .prompts import PROMPTS_DIR

_CITE = re.compile(r"\[([a-z][a-z0-9_\-]*#\d{4})\]", re.I)

# fallback only (LLM classifier unavailable): normative statements about rules / money / documents
_NORMATIVE = re.compile(
    r"політик|положенн|правил|наказ|інструкці|законодав|кодекс|згідно|відповідно до|"
    r"відшкод|компенс|ліміт|добов|прийма\w*|прийнят\w*|приймут\w*|підтвердн\w*|обов.язков|потрібно надати|"
    r"строк|протягом \d|банківськ\w* дн|\d+\s*(грн|uah|євро|eur)",
    re.I,
)


class Verdict(BaseModel):
    needs_sources: bool
    reason: str = ""
    by: Literal["llm", "heuristic"] = "heuristic"


class DraftClassifier(Protocol):
    async def __call__(self, question: str, draft: str) -> Verdict: ...


def heuristic_verdict(question: str, draft: str) -> Verdict:
    hit = _NORMATIVE.search(draft or "")
    return Verdict(needs_sources=bool(hit), reason=f"normative: {hit.group(0)!r}" if hit else "no normative terms")


def _prompt() -> tuple[str, str]:
    import yaml

    d = yaml.safe_load((PROMPTS_DIR / "grounding.yaml").read_text(encoding="utf-8"))
    return d["text"].strip(), d["version"]


class LLMDraftClassifier:
    """One short call, no tools, JSON verdict. Falls back to the regex on any error or bad JSON."""

    def __init__(self, llm: LLM):
        self.llm = llm
        self.text, self.version = _prompt()
        self.last_response: Any = None  # the agent accounts its tokens/cost in the trace (phase="grounding")

    async def __call__(self, question: str, draft: str) -> Verdict:
        msgs = [
            {"role": "system", "content": self.text},
            {"role": "user", "content": json.dumps({"question": question[:1500], "answer": draft[:3000]},
                                                   ensure_ascii=False)},
        ]
        self.last_response = None
        try:
            r = await self.llm.chat(msgs, None)
            self.last_response = r
            raw = (r.content or "").strip()
            raw = raw[raw.find("{"): raw.rfind("}") + 1]
            d = json.loads(raw)
            return Verdict(needs_sources=bool(d["needs_sources"]), reason=str(d.get("reason", ""))[:200], by="llm")
        except (LLMError, ValueError, KeyError, TypeError) as e:
            v = heuristic_verdict(question, draft)
            v.reason = f"classifier failed ({type(e).__name__}); {v.reason}"
            return v


class HeuristicClassifier:
    async def __call__(self, question: str, draft: str) -> Verdict:
        return heuristic_verdict(question, draft)


def retrieved_ids(trace) -> set[str]:
    return {h for e in trace.events if e.type == "retrieval" for h in e.data.get("hits", [])}


def citation_state(answer: str, retrieved: set[str]) -> tuple[list[str], list[str]]:
    """(valid, invalid) chunk_id citations in the answer."""
    cited = _CITE.findall(answer or "")
    return [c for c in cited if c in retrieved], [c for c in cited if c not in retrieved]


FORCE_SEARCH_NOTE = (
    "ПЕРЕВІРКА: попередня чернетка відповіді стверджувала правила (ліміти, строки, вимоги, відшкодування) без "
    "пошуку в документах — її відкинуто. Нижче результати search_policy за питанням користувача. Відповідай ЛИШЕ "
    "на їх основі, з посиланнями [chunk_id]. Якщо тут відповіді немає — пошукай іншим формулюванням або прямо "
    "скажи, що в документах цього немає. Не посилайся на «політику компанії» без фрагмента."
)
CITE_REPAIR_NOTE = (
    "ПЕРЕВІРКА: у відповіді є твердження про правила без посилань на знайдені фрагменти{bad}. Перепиши: кожне "
    "твердження про правила — з посиланням [chunk_id] з результатів пошуку вище; те, чого у фрагментах немає, "
    "прибери або прямо скажи, що документи цього не покривають. Можеш ще раз викликати search_policy."
)
UNSUPPORTED_NOTE = "\n\n_Примітка: у знайдених документах не вдалося знайти підтвердження цій відповіді — уточніть у бухгалтерії._"
