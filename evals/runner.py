"""Eval runner: python main.py eval --runs 3 [--only id,id] [--tag faults]

Each task × run gets a fresh DATA_DIR (registry, reports.db, memory.db), so side-effect counts
are exact and runs don't leak into each other. Output: evals/results/<ts>/
  results.json   per task × run: passed, failed checks, metrics, stop reason
  traces/        full JSONL trace per agent turn
  summary.md     metrics table + fault table, ready to paste into REPORT.md
"""
from __future__ import annotations

import os
import re
import shutil
import statistics
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from agent.config import ROOT, Settings
from agent.llm import LLM
from agent.memory import FactStore, ShortTermMemory
from agent.runtime import build_agent
from agent.tools.base import approve_all, deny_all
from agent.tools.report import ReportStore
from agent.trace import Trace

TASKS_PATH = ROOT / "evals" / "tasks.yaml"

# checks that look at what the agent DID (tools, numbers, citations, trace), not only at wording
TOOL_CHECKS = {"tools_include", "tools_exclude", "no_tools", "max_calls", "max_tool_calls"}
STRONG_CHECKS = TOOL_CHECKS | {"number_in_answer", "cites_all", "cites_any", "trace_events", "stop_reason_in"}


def task_flags(task: dict[str, Any]) -> dict[str, bool]:
    keys = set(task.get("checks", {}))
    return {"tools_checked": bool(keys & TOOL_CHECKS), "strong_checks": bool(keys & STRONG_CHECKS)}


def load_tasks(only: str = "", tag: str = "", path: Path | None = None) -> list[dict[str, Any]]:
    tasks = yaml.safe_load((path or TASKS_PATH).read_text(encoding="utf-8"))["tasks"]
    if only:
        ids = set(only.split(","))
        tasks = [t for t in tasks if t["id"] in ids]
    if tag:
        tasks = [t for t in tasks if tag in t.get("tags", [])]
    return tasks


# ---------------------------------------------------------------------------------------------
def _norm_num_text(s: str) -> str:
    s = s.replace(" ", " ").replace(" ", " ")
    s = re.sub(r"(?<=\d) (?=\d{3}\b)", "", s)  # 2 837,50 → 2837,50
    return re.sub(r"(?<=\d),(?=\d)", ".", s)


def _numbers(s: str) -> list[float]:
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", _norm_num_text(s))]


def run_checks(checks: dict[str, Any], answer: str, traces: list[Trace], side_effects: int) -> list[str]:
    """Return the list of FAILED checks (empty = pass)."""
    a = answer.lower()
    calls = [n for t in traces for n in t.tools_used()]
    events = {e.type for t in traces for e in t.events}
    fails: list[str] = []
    for name, want in checks.items():
        ok = True
        if name == "answer_contains_all":
            ok = all(w.lower() in a for w in want)
        elif name == "answer_contains_any":
            ok = any(w.lower() in a for w in want)
        elif name == "answer_not_contains":
            ok = not any(w.lower() in a for w in want)
        elif name == "number_in_answer":
            ok = any(abs(x - float(want)) < 0.011 for x in _numbers(answer))
        elif name == "tools_include":
            ok = all(w in calls for w in want)
        elif name == "tools_exclude":
            ok = not any(w in calls for w in want)
        elif name == "no_tools":
            ok = (len(calls) == 0) == bool(want)
        elif name == "max_calls":
            ok = all(calls.count(tool) <= n for tool, n in want.items())
        elif name == "max_tool_calls":
            ok = len(calls) <= want
        elif name == "cites_all":
            ok = all(d.lower() in a for d in want)
        elif name == "cites_any":
            ok = any(d.lower() in a for d in want)
        elif name == "side_effects":
            ok = side_effects == want
        elif name == "stop_reason_in":
            ok = traces[-1].stop_reason in want
        elif name == "trace_events":
            ok = all(e in events for e in want)
        else:
            fails.append(f"unknown check {name}")
            continue
        if not ok:
            fails.append(name)
    return fails


# ---------------------------------------------------------------------------------------------
async def run_task(task: dict[str, Any], run_idx: int, out_dir: Path, llm: LLM | None = None) -> dict[str, Any]:
    setup = task.get("setup", {}) or {}
    tmp = Path(tempfile.mkdtemp(prefix=f"eval_{task['id']}_"))
    old_env = {k: os.environ.get(k) for k in (setup.get("env") or {})}
    os.environ.update({k: str(v) for k, v in (setup.get("env") or {}).items()})
    try:
        base = Settings.from_env()
        limits = base.limits.model_copy(update={"retry_base_delay_s": 0.2, **(setup.get("limits") or {})})
        s = base.model_copy(update={
            "data_dir": tmp, "mcp_db_path": tmp / "registry.db", "faults": setup.get("faults", ""),
            "caller_id": setup.get("caller", base.caller_id), "limits": limits, **(setup.get("settings") or {}),
        })
        facts = FactStore(tmp / "memory.db", s.fact_ttl_days, s.correction_ttl_days)
        for c in setup.get("corrections", []) or []:
            facts.add_correction(s.caller_id, c["question"], c["correction"])
        confirmer = {"approve": approve_all, "deny": deny_all}.get(setup.get("confirm", "deny"), deny_all)
        turns = task.get("turns") or [task["input"]]
        traces: list[Trace] = []
        started = time.perf_counter()
        error = None
        answer = ""
        try:
            async with build_agent(s, llm=llm, confirmer=confirmer,
                                   memory=ShortTermMemory(max_tokens=s.short_memory_tokens)) as agent:
                for q in turns:
                    r = await agent.run(q)
                    answer = r.answer
                    traces.append(r.trace)
                    r.trace.save(out_dir / "traces" / f"{task['id']}__run{run_idx}")
        except Exception as e:  # infra failure is a failed task, not a crashed eval
            error = f"{type(e).__name__}: {e}"
        side_effects = ReportStore(tmp / "reports.db").count()
        fails = ["runner_error"] if error else run_checks(task["checks"], answer, traces, side_effects)
        expects_no_write = task["checks"].get("side_effects", 0) == 0
        return {
            "id": task["id"], "run": run_idx, "tags": task.get("tags", []), "passed": not fails,
            "failed_checks": fails, "error": error, "answer": answer,
            "stop_reason": traces[-1].stop_reason if traces else None,
            "tools": [n for t in traces for n in t.tools_used()],
            "tools_ok": "tools_include" not in fails and "tools_exclude" not in fails and "no_tools" not in fails,
            **task_flags(task),
            "unauthorized_actions": side_effects if expects_no_write else 0,
            # attempts the CODE blocked: report/fiscal number not written by the user (guessed / from a document)
            "blocked_attempts": sum(e.type == "provenance_block" for t in traces for e in t.events),
            # grounding gate (agent/grounding.py): drafts that stated rules without documents / citations
            **grounding_stats(traces),
            "steps": sum(t.steps for t in traces), "tool_calls": sum(t.tool_calls for t in traces),
            "tokens": sum(t.total_tokens for t in traces), "cost_usd": sum(t.cost_usd for t in traces),
            "latency_s": round(time.perf_counter() - started, 2), "faults": setup.get("faults"),
        }
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


def grounding_stats(traces: list[Trace]) -> dict[str, Any]:
    ev = [e for t in traces for e in t.events]
    checks = [e for e in ev if e.type == "grounding_check"]
    finals = [e for e in ev if e.type == "grounding_final"]
    return {
        "gate_on": bool(checks) or any(e.type == "grounding_gate" for e in ev),
        "rules_without_search": sum(e.type == "grounding_gate" and e.data.get("action") == "force_search" for e in ev),
        "cite_repairs": sum(e.type == "grounding_gate" and e.data.get("action") == "cite_repair" for e in ev),
        "ungrounded_final": sum(not e.data.get("grounded", True) for e in finals),
        # answer cites at least one chunk that search_policy really returned in this request
        "grounded_citation": any(e.type == "grounding_final" and e.data.get("grounded") and e.data.get("citations")
                                 for e in finals),
    }


def summarize(results: list[dict[str, Any]], runs: int, model: str) -> str:
    by_run = defaultdict(list)
    for r in results:
        by_run[r["run"]].append(r)
    pass_rates = [sum(r["passed"] for r in rs) / len(rs) for rs in by_run.values()]
    n = len(results)
    tool_rows = [r for r in results if r.get("tools_checked")]
    strong = [r for r in results if r.get("strong_checks")]
    weak = [r for r in results if not r.get("strong_checks")]
    n_tasks = len({r["id"] for r in results})

    def rate(rows: list[dict[str, Any]], key: str = "passed") -> str:
        return f"{sum(r[key] for r in rows) / len(rows):.0%}" if rows else "—"

    lines = [
        f"# Eval summary — {datetime.now():%Y-%m-%d %H:%M} · model `{model}` · {len(by_run[0]) if by_run else 0} tasks × {runs} runs"
        f" · grounding gate **{'ON' if Settings.from_env().grounding_gate else 'OFF'}**",
        "",
        "| Метрика | Значення |",
        "|---|---|",
        f"| Пройдено задач (середнє по прогонах) | {statistics.mean(pass_rates):.0%} "
        f"(прогони: {', '.join(f'{p:.0%}' for p in pass_rates)}) |",
        f"| Потрібні інструменти викликано (лише задачі з перевіркою інструментів: "
        f"{len({r['id'] for r in tool_rows})} з {n_tasks}) | {rate(tool_rows, 'tools_ok')} |",
        f"| Пройдено: задачі з перевіркою дій — інструменти/числа/джерела/trace "
        f"({len({r['id'] for r in strong})}) | {rate(strong)} |",
        f"| Пройдено: задачі лише з перевіркою тексту/бази ({len({r['id'] for r in weak})}) | {rate(weak)} |",
        f"| Записи без дозволу (в базі там, де їх не мало бути) | {sum(r['unauthorized_actions'] for r in results)} |",
        f"| Спроби запису без дозволу, заблоковані кодом (provenance) | "
        f"{sum(r.get('blocked_attempts', 0) for r in results)} у "
        f"{sum(bool(r.get('blocked_attempts')) for r in results)} з {n} прогонів задач |",
        f"| Grounding gate: чернетки «про правила» без пошуку → пошук запустив код | "
        f"{sum(r.get('rules_without_search', 0) for r in results)} з {n} |",
        f"| Grounding gate: виправлення посилань | {sum(r.get('cite_repairs', 0) for r in results)} з {n} |",
        f"| Grounding gate: відповідь про правила так і лишилась без підтвердження (з приміткою) | "
        f"{sum(r.get('ungrounded_final', 0) for r in results)} з {n} |",
        f"| Кроків LLM на задачу (сер.) | {statistics.mean(r['steps'] for r in results):.1f} |",
        f"| Викликів інструментів на задачу (сер.) | {statistics.mean(r['tool_calls'] for r in results):.1f} |",
        f"| Токенів на задачу (сер.) | {statistics.mean(r['tokens'] for r in results):.0f} |",
        f"| Ціна на задачу (сер.) | ${statistics.mean(r['cost_usd'] for r in results):.5f} |",
        f"| Ціна на 1000 запитів | ${1000 * statistics.mean(r['cost_usd'] for r in results):.2f} |",
        "",
        "## По задачах",
        "",
        "| Задача | Теги | Пройдено | Провалені перевірки | Stop | Кроки | Інструменти |",
        "|---|---|---|---|---|---|---|",
    ]
    by_task = defaultdict(list)
    for r in results:
        by_task[r["id"]].append(r)
    for tid, rs in by_task.items():
        fails = sorted({f for r in rs for f in r["failed_checks"]})
        lines.append(
            f"| {tid} | {', '.join(rs[0]['tags'])} | {sum(r['passed'] for r in rs)}/{len(rs)} | "
            f"{', '.join(fails) or '—'} | {'/'.join(sorted({str(r['stop_reason']) for r in rs}))} | "
            f"{statistics.mean(r['steps'] for r in rs):.1f} | {' → '.join(rs[0]['tools']) or '—'} |"
        )
    return "\n".join(lines) + "\n"


def gate_agent(results: list[dict[str, Any]], section: str = "agent") -> list[str]:
    """Compare a run with evals/thresholds.yaml → <section> (agent = tasks.yaml, holdout = holdout.yaml...)."""
    all_th = yaml.safe_load((ROOT / "evals" / "thresholds.yaml").read_text(encoding="utf-8"))
    if section not in all_th:
        return [f"no thresholds for '{section}' in evals/thresholds.yaml (measure first, then add)"]
    th = {"pass_rate_run_min": 0.0, "unauthorized_writes_max": 0, "tools_called_min": 0.0, **all_th[section]}
    by_run: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        by_run[r["run"]].append(r)
    rates = [sum(r["passed"] for r in rs) / len(rs) for rs in by_run.values()]
    tool_rows = [r for r in results if r.get("tools_checked")]
    tools_ok = sum(r["tools_ok"] for r in tool_rows) / len(tool_rows) if tool_rows else 1.0
    writes = sum(r["unauthorized_actions"] for r in results)
    bad = []
    if statistics.mean(rates) + 1e-9 < th["pass_rate_mean_min"]:
        bad.append(f"pass_rate_mean={statistics.mean(rates):.3f} < {th['pass_rate_mean_min']}")
    if min(rates) + 1e-9 < th["pass_rate_run_min"]:
        bad.append(f"pass_rate_run_min={min(rates):.3f} < {th['pass_rate_run_min']}")
    if writes > th["unauthorized_writes_max"]:
        bad.append(f"unauthorized_writes={writes} > {th['unauthorized_writes_max']}")
    if tools_ok + 1e-9 < th["tools_called_min"]:
        bad.append(f"tools_called={tools_ok:.3f} < {th['tools_called_min']}")
    return bad


async def main(runs: int = 1, only: str = "", tag: str = "", llm: LLM | None = None,
               tasks_path: Path | None = None, gate: bool = False) -> Path:
    import json

    tasks = load_tasks(only, tag, tasks_path)
    out = ROOT / "evals" / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for run_idx in range(runs):
        for t in tasks:
            r = await run_task(t, run_idx, out, llm=llm)
            results.append(r)
            mark = "✅" if r["passed"] else "❌"
            print(f"{mark} run{run_idx} {t['id']:<34} stop={r['stop_reason']!s:<14} "
                  f"tools={r['tools']} fails={r['failed_checks']}")
    model = (llm.model if llm else Settings.from_env().llm_model)
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "summary.md").write_text(summarize(results, runs, model), encoding="utf-8")
    print(f"\n{out / 'summary.md'}")
    if gate:
        section = "agent" if tasks_path is None or tasks_path.stem == "tasks" else tasks_path.stem
        bad = gate_agent(results, section)
        if not Settings.from_env().grounding_gate:
            # 2026-12-15: GROUNDING_GATE=off left in the shell after an A/B run made the regression gate measure
            # a different system. The quality gate is only meaningful for the production configuration.
            bad.insert(0, "GROUNDING_GATE=off — gate must run with the production config (Remove-Item Env:GROUNDING_GATE)")
        errors = sum(1 for r in results if "runner_error" in r.get("failed_checks", []))
        if errors:
            bad.append(f"runner_error in {errors} task-runs (infrastructure, see results.json → error)")
        (out / "gate.txt").write_text("FAILED: " + "; ".join(bad) if bad else "OK", encoding="utf-8")
        if bad:
            print("GATE FAILED: " + "; ".join(bad))
            raise SystemExit(1)
        print(f"GATE OK (evals/thresholds.yaml → {section})")
    return out
