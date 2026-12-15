"""Two alerts — each one means "a human should do something now", nothing else pages.

1. llm_provider_degraded (severity: page)
   Condition: over the last ALERT_WINDOW_S (5 min), at least ALERT_MIN_REQUESTS (5) requests reached the
   LLM and ≥ ALERT_LLM_DEGRADED_RATIO (20%) of them were served by the fallback model or failed (503 to the
   client). Fires once, repeats at most every ALERT_COOLDOWN_S (15 min), sends "resolved" when the
   share drops below half the threshold.
   Why this one: it is the 3 a.m. scenario — users still get answers (fallback), so nobody complains,
   but quality/cost changed and the primary may stay down for hours. Error-rate alone would not fire
   while the fallback is healthy.
   Runbook: README → «Алерти».

2. daily_budget_80 (severity: warning)
   Condition: an API key used ≥ ALERT_BUDGET_RATIO (80%) of its daily $ or token budget. Once per key/day.
   Why: at 100% the key gets 429 until midnight — someone must decide before that (raise the limit or
   find the client in a loop).

Delivery: always data/alerts.jsonl + WARNING log line (proof that it fired); Telegram if TELEGRAM_BOT_TOKEN
and TELEGRAM_CHAT_ID are set; generic JSON webhook if ALERT_WEBHOOK_URL is set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

log = logging.getLogger("receipt.alerts")

Outcome = Literal["ok", "fallback", "llm_failed"]


class Alert(BaseModel):
    name: str
    severity: Literal["page", "warning"]
    status: Literal["firing", "resolved"] = "firing"
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    runbook: str = ""
    at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def text(self) -> str:
        icon = "🔴" if self.status == "firing" and self.severity == "page" else ("🟠" if self.status == "firing" else "✅")
        lines = [f"{icon} [{self.status.upper()}] {self.name}: {self.summary}"]
        lines += [f"  {k}: {v}" for k, v in self.details.items()]
        if self.runbook and self.status == "firing":
            lines.append(f"Що робити: {self.runbook}")
        return "\n".join(lines)


Notifier = Callable[[Alert], Awaitable[None]]

RUNBOOK_LLM = ("1) /metrics → llm_requests_total{outcome!=\"ok\"}: 429 чи 5xx/timeout у primary; "
               "2) статус провайдера (status.openrouter.ai / openai); 3) fallback тримає — нічого не перемикати, "
               "стежити за llm_cost_usd_total; fallback теж падає → клієнти отримують 503: тимчасово "
               "LLM_MODEL=<fallback>, рестарт; 4) після відновлення — 'resolved' прийде сам.")
RUNBOOK_BUDGET = ("1) знайти ключ у логах (key_id) і подивитись trace його запитів: цикл/спам чи реальне "
                  "навантаження; 2) спам → відкликати ключ; реальне → підняти DAILY_BUDGET_USD свідомо.")


class AlertManager:
    def __init__(self, notifiers: list[Notifier], window_s: int = 300, min_requests: int = 5,
                 degraded_ratio: float = 0.2, cooldown_s: int = 900, budget_ratio: float = 0.8,
                 clock: Callable[[], float] = time.monotonic, on_fire: Callable[[Alert], None] | None = None):
        self.notifiers = notifiers
        self.window_s, self.min_requests, self.degraded_ratio = window_s, min_requests, degraded_ratio
        self.cooldown_s, self.budget_ratio = cooldown_s, budget_ratio
        self.clock = clock
        self.on_fire = on_fire or (lambda _a: None)
        self.events: deque[tuple[float, Outcome]] = deque()
        self.firing_since: float | None = None
        self.last_sent: float = -1e18
        self.budget_sent: set[tuple[str, str]] = set()
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------------------------
    def record_llm_outcome(self, outcome: Outcome) -> list[Alert]:
        now = self.clock()
        self.events.append((now, outcome))
        return self._evaluate_llm(now)

    def _window(self, now: float) -> tuple[int, int]:
        while self.events and self.events[0][0] < now - self.window_s:
            self.events.popleft()
        total = len(self.events)
        bad = sum(1 for _, o in self.events if o != "ok")
        return total, bad

    def _evaluate_llm(self, now: float) -> list[Alert]:
        total, bad = self._window(now)
        ratio = bad / total if total else 0.0
        out: list[Alert] = []
        details = {"window": f"{self.window_s // 60} хв", "requests": total, "fallback_or_failed": bad,
                   "ratio": f"{ratio:.0%}", "threshold": f"{self.degraded_ratio:.0%}"}
        if total >= self.min_requests and ratio >= self.degraded_ratio:
            if self.firing_since is None or now - self.last_sent >= self.cooldown_s:
                self.firing_since = self.firing_since or now
                self.last_sent = now
                out.append(Alert(name="llm_provider_degraded", severity="page",
                                 summary="основна модель не відповідає — запити йдуть на fallback або падають",
                                 details=details, runbook=RUNBOOK_LLM))
        elif self.firing_since is not None and ratio < self.degraded_ratio / 2:
            self.firing_since = None
            out.append(Alert(name="llm_provider_degraded", severity="page", status="resolved",
                             summary="основна модель знову відповідає", details=details))
        for a in out:
            self._dispatch(a)
        return out

    def record_budget(self, key_id: str, ratio: float, day: str | None = None) -> list[Alert]:
        day = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if ratio < self.budget_ratio or (key_id, day) in self.budget_sent:
            return []
        self.budget_sent.add((key_id, day))
        a = Alert(name="daily_budget_80", severity="warning",
                  summary=f"ключ {key_id} використав {ratio:.0%} денного бюджету",
                  details={"key_id": key_id, "day": day, "threshold": f"{self.budget_ratio:.0%}"},
                  runbook=RUNBOOK_BUDGET)
        self._dispatch(a)
        return [a]

    # ------------------------------------------------------------------------------------
    def _dispatch(self, alert: Alert) -> None:
        self.on_fire(alert)
        log.warning("ALERT %s", alert.text(), extra={"alert": alert.model_dump()})
        for n in self.notifiers:
            try:
                task = asyncio.get_running_loop().create_task(self._safe(n, alert))
            except RuntimeError:  # no loop (sync caller in tests) → run inline
                asyncio.run(self._safe(n, alert))
                continue
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _safe(n: Notifier, alert: Alert) -> None:
        try:
            await n(alert)
        except Exception as e:  # a broken Telegram must not break requests
            log.error("alert delivery failed: %s", type(e).__name__)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


# ---- notifiers ----------------------------------------------------------------------------
def file_notifier(path: Path) -> Notifier:
    lock: list[asyncio.Lock] = []  # created lazily inside the running loop; FIFO → lines keep firing order

    async def send(alert: Alert) -> None:
        if not lock:
            lock.append(asyncio.Lock())

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(alert.model_dump(), ensure_ascii=False) + "\n")
        async with lock[0]:
            await asyncio.to_thread(write)
    return send


def telegram_notifier(token: str, chat_id: str) -> Notifier:
    async def send(alert: Alert) -> None:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage",
                             json={"chat_id": chat_id, "text": alert.text()})
            r.raise_for_status()
    return send


def webhook_notifier(url: str) -> Notifier:
    async def send(alert: Alert) -> None:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as c:
            (await c.post(url, json=alert.model_dump())).raise_for_status()
    return send
