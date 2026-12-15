"""Memory.

Short-term (per session): final user/assistant turns only (tool chatter stays inside a request).
  Budget: SHORT_MEMORY_TOKENS. When exceeded, the oldest turns are folded into a running
  summary (extractive by default — deterministic and free; SUMMARY_MODE=llm to summarise with
  the model). Persisted to data/sessions/<session_id>.json so `chat --session X` resumes.

Long-term (per user, between sessions), SQLite data/memory.db:
  kind=fact        explicit facts the user asked to remember (/remember key value), TTL 90 days
  kind=correction  user corrections of answers (/fix ...), TTL 180 days, matched to new
                   questions by token overlap and injected as context
  Upsert by (user, kind, key) → newer value replaces older; expired rows are purged on every
  read; /forget deletes immediately.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_TOK = re.compile(r"[\w']+", re.U)


def estimate_tokens(text: str) -> int:
    # Cyrillic ≈ 3 chars/token on GPT-4o-class tokenizers; good enough for a budget
    return max(1, len(text) // 3)


def stems(text: str) -> set[str]:
    return {t[:6] for t in _TOK.findall(text.lower()) if len(t) > 2}


class Turn(BaseModel):
    user: str
    assistant: str


class ShortTermMemory(BaseModel):
    session_id: str = "default"
    max_tokens: int = 3_000
    summary: str = ""
    turns: list[Turn] = Field(default_factory=list)
    folded_turns: int = 0

    def tokens(self) -> int:
        return estimate_tokens(self.summary) + sum(estimate_tokens(t.user + t.assistant) for t in self.turns)

    def add_turn(self, user: str, assistant: str) -> None:
        self.turns.append(Turn(user=user, assistant=assistant))
        self.compact()

    def compact(self) -> None:
        while self.tokens() > self.max_tokens and len(self.turns) > 1:
            old = self.turns.pop(0)
            line = f"- Користувач: {old.user[:160]} → Асистент: {old.assistant[:200]}"
            self.summary = (self.summary + "\n" + line).strip()
            self.folded_turns += 1
            # summary itself is capped at ~1/3 of the budget: drop the oldest summary lines
            while estimate_tokens(self.summary) > self.max_tokens // 3 and "\n" in self.summary:
                self.summary = self.summary.split("\n", 1)[1]

    def messages(self) -> list[dict[str, Any]]:
        msgs: list[dict[str, Any]] = []
        if self.summary:
            msgs.append({"role": "system", "content": f"Підсумок попередньої частини розмови:\n{self.summary}"})
        for t in self.turns:
            msgs += [{"role": "user", "content": t.user}, {"role": "assistant", "content": t.assistant}]
        return msgs

    def user_texts(self) -> list[str]:
        return [t.user for t in self.turns]

    # persistence
    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{self.session_id}.json").write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, directory: Path, session_id: str, max_tokens: int) -> "ShortTermMemory":
        p = directory / f"{session_id}.json"
        if p.exists():
            m = cls.model_validate_json(p.read_text(encoding="utf-8"))
            m.max_tokens = max_tokens
            return m
        return cls(session_id=session_id, max_tokens=max_tokens)


class Fact(BaseModel):
    kind: str
    key: str
    value: str
    question: str | None = None
    created_at: datetime
    expires_at: datetime


class FactStore:
    SCHEMA = """CREATE TABLE IF NOT EXISTS facts (
        user_id TEXT, kind TEXT, key TEXT, value TEXT, question TEXT,
        created_at TEXT, expires_at TEXT, PRIMARY KEY (user_id, kind, key))"""

    def __init__(self, path: Path, fact_ttl_days: int = 90, correction_ttl_days: int = 180):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.fact_ttl = timedelta(days=fact_ttl_days)
        self.correction_ttl = timedelta(days=correction_ttl_days)
        with self._c() as c:
            c.execute(self.SCHEMA)

    def _c(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _upsert(self, user_id: str, kind: str, key: str, value: str, question: str | None, ttl: timedelta,
                now: datetime | None = None) -> None:
        now = now or self._now()
        with self._c() as c:
            c.execute(
                "INSERT INTO facts VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id, kind, key) DO UPDATE SET "
                "value=excluded.value, question=excluded.question, created_at=excluded.created_at, "
                "expires_at=excluded.expires_at",
                (user_id, kind, key, value, question, now.isoformat(), (now + ttl).isoformat()),
            )

    def remember(self, user_id: str, key: str, value: str, now: datetime | None = None) -> None:
        self._upsert(user_id, "fact", key, value, None, self.fact_ttl, now)

    def add_correction(self, user_id: str, question: str, correction: str, now: datetime | None = None) -> str:
        key = hashlib.sha1(" ".join(sorted(stems(question))).encode()).hexdigest()[:12]
        self._upsert(user_id, "correction", key, correction, question, self.correction_ttl, now)
        return key

    def forget(self, user_id: str, key: str) -> int:
        with self._c() as c:
            return c.execute("DELETE FROM facts WHERE user_id=? AND key=?", (user_id, key)).rowcount

    def purge_expired(self, now: datetime | None = None) -> int:
        with self._c() as c:
            return c.execute("DELETE FROM facts WHERE expires_at < ?", ((now or self._now()).isoformat(),)).rowcount

    def all(self, user_id: str, kind: str | None = None, now: datetime | None = None) -> list[Fact]:
        self.purge_expired(now)
        sql, params = "SELECT kind, key, value, question, created_at, expires_at FROM facts WHERE user_id=?", [user_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        with self._c() as c:
            rows = c.execute(sql + " ORDER BY created_at", params).fetchall()
        return [Fact(kind=r[0], key=r[1], value=r[2], question=r[3], created_at=r[4], expires_at=r[5]) for r in rows]

    def relevant_corrections(self, user_id: str, question: str, k: int = 2, min_overlap: float = 0.35,
                             now: datetime | None = None) -> list[Fact]:
        q = stems(question)
        scored = []
        for f in self.all(user_id, "correction", now):
            fq = stems(f.question or "")
            if not q or not fq:
                continue
            j = len(q & fq) / len(q | fq)
            if j >= min_overlap:
                scored.append((j, f))
        return [f for _, f in sorted(scored, key=lambda x: -x[0])[:k]]


def context_block(facts: FactStore | None, user_id: str, question: str) -> tuple[str, dict[str, Any]]:
    """Dynamic system message (after the cached static prefix)."""
    if facts is None:
        return "", {}
    lines, used = [], {"facts": [], "corrections": []}
    fs = facts.all(user_id, "fact")
    if fs:
        lines.append("Факти про користувача (збережені на його прохання):")
        lines += [f"- {f.key}: {f.value}" for f in fs]
        used["facts"] = [f.key for f in fs]
    cs = facts.relevant_corrections(user_id, question)
    if cs:
        lines.append(
            "Раніше користувач ВИПРАВИВ твою відповідь на схоже питання. Врахуй виправлення; "
            "якщо воно суперечить джерелам — скажи про це:"
        )
        lines += [f"- Питання: «{c.question}» → Виправлення: {c.value}" for c in cs]
        used["corrections"] = [c.key for c in cs]
    return "\n".join(lines), used


def dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
