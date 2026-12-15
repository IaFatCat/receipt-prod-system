"""receipt-agent CLI.

  python main.py                       interactive chat (default session)
  python main.py chat --session trip1  chat with a persisted session
  python main.py ask "питання"         one question, prints answer + trace path
  python main.py eval [--runs 3] [--only id1,id2] [--tag faults] [--tasks evals/holdout.yaml]
  python main.py rescore evals/results/<ts>   recompute metrics of an old run from results.json + traces
  python main.py mcp-server            run the MCP server on stdio (the agent spawns it itself)
  python main.py seed                  (re)create the demo registry DB
  python main.py serve [--port 8000]   HTTP API (FastAPI): /v1/ask, /v1/ask/stream, /v1/jobs, /metrics

Chat commands: /good  /bad <коментар>  /fix <правильна відповідь>
               /remember <ключ> <значення>  /forget <ключ>  /facts  /trace  /exit
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from agent.config import Settings


def _utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # Windows console
        except (AttributeError, ValueError):
            pass


async def cli_confirm(name: str, args: dict) -> bool:
    print(f"\n⚠️  Агент хоче виконати дію з побічним ефектом: {name}")
    for k, v in args.items():
        print(f"    {k}: {v}")
    ans = await asyncio.to_thread(input, "Підтвердити? [y/N] ")
    return ans.strip().lower() in ("y", "yes", "т", "так")


async def chat(session_id: str) -> None:
    from agent.feedback import FeedbackEntry, FeedbackStore
    from agent.memory import FactStore, ShortTermMemory
    from agent.runtime import build_agent

    s = Settings.from_env()
    sessions = s.data_dir / "sessions"
    memory = ShortTermMemory.load(sessions, session_id, s.short_memory_tokens)
    facts = FactStore(s.data_dir / "memory.db", s.fact_ttl_days, s.correction_ttl_days)
    fb = FeedbackStore(s.data_dir / "feedback.jsonl", s.data_dir.parent / "evals" / "feedback_candidates.jsonl", facts)
    last = None
    async with build_agent(s, confirmer=cli_confirm, memory=memory) as agent:
        print(f"receipt-agent · модель {s.llm_model} · користувач {s.caller_id} · сесія {session_id}. /exit — вихід")
        while True:
            try:
                q = (await asyncio.to_thread(input, "\nВи: ")).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not q:
                continue
            if q in ("/exit", "/quit"):
                break
            if q.startswith("/"):
                cmd, _, rest = q.partition(" ")
                if cmd in ("/good", "/bad", "/fix") and last is None:
                    print("Немає відповіді для оцінки.")
                    continue
                if cmd == "/good":
                    fb.record(FeedbackEntry(user_id=s.caller_id, run_id=last.trace.run_id, question=last.trace.question,
                                            answer=last.answer, rating="up"))
                    print("👍 збережено")
                elif cmd == "/bad":
                    fb.record(FeedbackEntry(user_id=s.caller_id, run_id=last.trace.run_id, question=last.trace.question,
                                            answer=last.answer, rating="down", comment=rest or None))
                    print("👎 збережено (кандидат у evals/feedback_candidates.jsonl)")
                elif cmd == "/fix":
                    if not rest:
                        print("Використання: /fix <правильна відповідь>")
                        continue
                    fb.record(FeedbackEntry(user_id=s.caller_id, run_id=last.trace.run_id, question=last.trace.question,
                                            answer=last.answer, rating="down", correction=rest))
                    print("✏️  виправлення збережено — врахую на схожих питаннях")
                elif cmd == "/remember":
                    key, _, val = rest.partition(" ")
                    facts.remember(s.caller_id, key, val)
                    print(f"запам'ятав {key}")
                elif cmd == "/forget":
                    print(f"видалено: {facts.forget(s.caller_id, rest)}")
                elif cmd == "/facts":
                    for f in facts.all(s.caller_id):
                        print(f"  [{f.kind}] {f.key}: {f.value}  (до {f.expires_at:%Y-%m-%d})")
                elif cmd == "/trace" and last is not None:
                    print(last.trace.save(s.traces_dir))
                else:
                    print("Невідома команда")
                continue
            last = await agent.run(q)
            memory.save(sessions)
            last.trace.save(s.traces_dir)
            t = last.trace
            print(f"\nАгент: {last.answer}")
            print(f"   [stop={t.stop_reason} steps={t.steps} tools={t.tools_used()} "
                  f"tokens={t.total_tokens} ${t.cost_usd:.5f}]")


async def ask(question: str) -> None:
    from agent.runtime import build_agent

    s = Settings.from_env()
    async with build_agent(s, confirmer=cli_confirm) as agent:
        r = await agent.run(question)
    path = r.trace.save(s.traces_dir)
    print(r.answer)
    print(f"\n[stop={r.stop_reason} steps={r.trace.steps} tools={r.trace.tools_used()} "
          f"${r.trace.cost_usd:.5f}] trace: {path}")


def main() -> None:
    _utf8_console()
    p = argparse.ArgumentParser(description="receipt-agent")
    sub = p.add_subparsers(dest="cmd")
    c = sub.add_parser("chat")
    c.add_argument("--session", default="default")
    a = sub.add_parser("ask")
    a.add_argument("question")
    e = sub.add_parser("eval")
    e.add_argument("--runs", type=int, default=1)
    e.add_argument("--only", default="")
    e.add_argument("--tag", default="")
    e.add_argument("--tasks", default="", help="інший файл задач, напр. evals/holdout.yaml")
    e.add_argument("--gate", action="store_true", help="exit 1, якщо нижче порогів evals/thresholds.yaml → agent")
    r = sub.add_parser("rescore", help="перерахувати метрики старого прогону з results.json + trace")
    r.add_argument("results_dir")
    sub.add_parser("mcp-server")
    sub.add_parser("seed")
    sv = sub.add_parser("serve", help="HTTP API (один процес: семафор, circuit breaker і memory:// Redis — у процесі)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    args = p.parse_args()

    if args.cmd in (None, "chat"):
        asyncio.run(chat(getattr(args, "session", "default")))
    elif args.cmd == "ask":
        asyncio.run(ask(args.question))
    elif args.cmd == "eval":
        from evals.runner import main as eval_main

        from pathlib import Path

        asyncio.run(eval_main(runs=args.runs, only=args.only, tag=args.tag,
                              tasks_path=Path(args.tasks) if args.tasks else None, gate=args.gate))
    elif args.cmd == "rescore":
        from evals.rescore import main as rescore_main

        rescore_main(args.results_dir)
    elif args.cmd == "mcp-server":
        from mcp_server.server import server

        server.run()
    elif args.cmd == "serve":
        import uvicorn

        uvicorn.run("api.main:app", host=args.host, port=args.port, workers=1, log_config=None,
                    timeout_graceful_shutdown=20)
    elif args.cmd == "seed":
        from mcp_server.db import seed

        print(seed(Settings.from_env().mcp_db_path, overwrite=True))


if __name__ == "__main__":
    main()
