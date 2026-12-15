"""Alert drill: proves llm_provider_degraded fires (and where it is delivered).

  1) start the API with the primary model "down":
       PowerShell:  $env:LLM_FAULTS="primary:503"; python main.py serve
       bash:        LLM_FAULTS=primary:503 python main.py serve
  2) python -m scripts.alert_drill --key <api key> [--n 6]
  3) restart WITHOUT LLM_FAULTS and run the drill again → "resolved" after the window clears.

Every request bypasses the cache (Cache-Control: no-cache) so it really reaches the LLM chain.
Prints what the client saw (fallback_used / 503) and the alert lines from data/alerts.jsonl.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
QUESTIONS = [
    "Привіт! Чим ти можеш допомогти?",
    "Скільки буде 15% від 2400 грн?",
    "Дякую, все зрозуміло.",
    "Що ти вмієш робити з чеками?",
    "Скільки буде 7% від 1250 грн?",
    "Добрий день!",
    "Скільки буде 20% від 980 грн?",
    "Підкажи, як до тебе звертатися з питаннями про звіти?",
]


def main() -> None:
    for s in (sys.stdout,):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--alerts-log", default=str(ROOT / "data" / "alerts.jsonl"))
    a = ap.parse_args()
    started = time.time()
    with httpx.Client(base_url=a.base_url, timeout=120) as c:
        for i in range(a.n):
            q = QUESTIONS[i % len(QUESTIONS)]
            r = c.post("/v1/ask", json={"question": q}, headers={"X-API-Key": a.key, "Cache-Control": "no-cache"})
            body = r.json()
            print(f"{r.status_code} fallback_used={body.get('fallback_used')} model={body.get('model')} "
                  f"error={body.get('error')} trace={r.headers.get('X-Trace-Id')}")
        m = c.get("/metrics").text
        print("\n".join(line for line in m.splitlines()
                        if line.startswith(("llm_requests_total", "llm_fallback_total", "alerts_fired_total"))))
    time.sleep(1)
    p = Path(a.alerts_log)
    fresh = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            fresh.append(rec)
    print(f"\n{p}: {len(fresh)} alert line(s); last ones:")
    for rec in fresh[-3:]:
        print(json.dumps(rec, ensure_ascii=False, indent=2))
    print(f"(drill took {time.time() - started:.1f}s)")


if __name__ == "__main__":
    main()
