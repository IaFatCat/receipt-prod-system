"""User feedback: /good, /bad <comment>, /fix <correct answer>.

Effects:
  * every rating → data/feedback.jsonl (run_id, question, answer, rating, comment)
  * /fix → long-term correction in FactStore (injected next time a similar question comes)
  * /bad and /fix → evals/feedback_candidates.jsonl: candidate regression task to review and
    move into evals/tasks.yaml
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .memory import FactStore


class FeedbackEntry(BaseModel):
    ts: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    user_id: str
    run_id: str
    question: str
    answer: str
    rating: Literal["up", "down"]
    comment: str | None = None
    correction: str | None = None


class FeedbackStore:
    def __init__(self, log_path: Path, candidates_path: Path, facts: FactStore):
        self.log_path = log_path
        self.candidates_path = candidates_path
        self.facts = facts
        log_path.parent.mkdir(parents=True, exist_ok=True)
        candidates_path.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, path: Path, obj: dict) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")

    def record(self, entry: FeedbackEntry) -> None:
        self._append(self.log_path, entry.model_dump(mode="json"))
        if entry.correction:
            self.facts.add_correction(entry.user_id, entry.question, entry.correction)
        if entry.rating == "down":
            self._append(self.candidates_path, {
                "id": f"fb-{entry.run_id}",
                "category": "feedback",
                "input": entry.question,
                "bad_answer": entry.answer[:500],
                "comment": entry.comment,
                "expected_hint": entry.correction,
                "status": "needs_review",
            })
