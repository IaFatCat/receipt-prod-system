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
     1b (v1.1, test_v2 `t2_no_answer_new_suitcase`): the same when the QUESTION is about a rule but the draft
     dodges it with a clarifying question ("дайте номер звіту") — the rule is answered first, details are
     asked only for an action;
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


# fallback only: the USER asks about a rule (can I / is it compensated / how much / deadline / requirements)
_RULE_QUESTION = re.compile(
    r"компенс|відшкод|покрива|покриє|покриют|оплат\w* (фірм|компані)|(фірм|компані)\w* (оплат|компенс|відшкод|покри)|за рахунок (фірм|компані)|ліміт|добов|норм[аиу]\b|"
    r"правил|положенн|наказ|строк|скільки (днів|часу|грн)|до якого числа|"
    r"(чи |)(можна|можу|може|дозволен\w*)\b.{0,60}(подат|включ|додат|здат|внести|взят|компенс|відшкод)|"
    r"чи (треба|потрібно|підходить)|приймуть|приймають|зарахують|обов.язков",
    re.I,
)


class Verdict(BaseModel):
    needs_sources: bool
    question_about_rules: bool = False  # v1.1: the QUESTION asks about a rule, whatever the draft does
    reason: str = ""
    by: Literal["llm", "heuristic"] = "heuristic"


class DraftClassifier(Protocol):
    async def __call__(self, question: str, draft: str) -> Verdict: ...


def heuristic_verdict(question: str, draft: str) -> Verdict:
    hit = _NORMATIVE.search(draft or "")
    q = _RULE_QUESTION.search(question or "")
    return Verdict(needs_sources=bool(hit), question_about_rules=bool(q),
                   reason=f"normative: {hit.group(0)!r}" if hit else "no normative terms")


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
            return Verdict(needs_sources=bool(d["needs_sources"]),
                           question_about_rules=bool(d.get("question_about_rules", False)),
                           reason=str(d.get("reason", ""))[:200], by="llm")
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
    "пошуку в документах — її відкинуто. Нижче результати search_policy за питанням користувача. ПРАВИЛА бери лише "
    "з документів, з посиланнями [chunk_id]. ФАКТИ, які ти вже отримав інструментами вище (дати й статус звіту з "
    "реєстру, знайдені чеки, курс НБУ, розрахунки), лишаються чинними — використай їх разом із правилом. Якщо "
    "потрібної норми тут немає — пошукай іншим, коротшим формулюванням саме правила (напр. «чек з датою поза "
    "строком відрядження»); якщо й тоді немає — прямо скажи, що документи цього не покривають, але дай факти. "
    "Не посилайся на «політику компанії» без фрагмента."
)
FORCE_SEARCH_QUESTION_NOTE = (
    "ПЕРЕВІРКА: користувач питає про ПРАВИЛО (чи можна, чи компенсують, скільки, який строк), а чернетка не "
    "спиралась на документи — її відкинуто. Нижче результати search_policy за питанням користувача. Відповідай на "
    "саме правило з посиланнями [chunk_id]; ФАКТИ, вже отримані інструментами вище (реєстр, курс НБУ, розрахунок), "
    "лишаються чинними — дай їх разом із правилом. Якщо норми тут немає — пошукай коротшим формулюванням правила; "
    "якщо й тоді немає — скажи, що документи цього не покривають. Номер звіту чи інші реквізити проси лише якщо "
    "користувач хоче виконати ДІЮ (додати чек)."
)
DRAFT_WITH_FACTS_NOTE = (
    "Твоя відкинута чернетка спиралась на дані інструментів (реєстр, курс НБУ):\n«{draft}»\n"
    "Її ФАКТИ і висновок, що з них випливає (дати, статус звіту, суми, курс, розрахунок), збережи у відповіді. "
    "Додай до них правило з документів з посиланням [chunk_id]. Якщо в документах норми немає — так і скажи "
    "окремим реченням, але відповідь на питання користувача все одно дай з фактів. Не заміняй відповідь фразою "
    "«в документах немає інформації»."
)
SEARCH_LIMIT_MESSAGE = (
    "Ліміт пошуків на цей запит ({n}) вичерпано; нового пошуку не буде. Відповідай з того, що вже знайдено, з "
    "посиланнями [chunk_id]. Якщо там відповіді немає — прямо скажи, що документи компанії й законодавство в "
    "корпусі цього не покривають, і порадь уточнити в бухгалтерії."
)
CITE_REPAIR_NOTE = (
    "ПЕРЕВІРКА: у відповіді є твердження про правила без посилань на знайдені фрагменти{bad}. Перепиши: кожне "
    "твердження про правила — з посиланням [chunk_id] з результатів пошуку вище; те, чого у фрагментах немає, "
    "прибери або прямо скажи, що документи цього не покривають. Можеш ще раз викликати search_policy."
)
UNSUPPORTED_NOTE = "\n\n_Примітка: у знайдених документах не вдалося знайти підтвердження цій відповіді — уточніть у бухгалтерії._"
