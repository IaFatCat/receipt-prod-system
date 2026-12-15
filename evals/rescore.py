"""Recompute the summary of an existing run with the current metric definitions, from results.json
and the saved traces (no LLM calls). Used to apply the stricter metrics (blocked attempts, tools only
on tasks that check tools, strong vs text-only checks) to runs made before they existed.

    python main.py rescore evals/results/20261129-145926
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from evals.runner import load_tasks, summarize, task_flags


def blocked_attempts(trace_dir: Path) -> int:
    n = 0
    for f in sorted(trace_dir.glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip() and json.loads(line).get("type") == "provenance_block":
                n += 1
    return n


def rescore(results_dir: Path, tasks_path: Path | None = None) -> str:
    results = json.loads((results_dir / "results.json").read_text(encoding="utf-8"))
    tasks = {t["id"]: t for t in load_tasks(path=tasks_path)}
    runs = len({r["run"] for r in results})
    for r in results:
        r.update(task_flags(tasks.get(r["id"], {"checks": {}})))
        r["blocked_attempts"] = blocked_attempts(results_dir / "traces" / f"{r['id']}__run{r['run']}")
    md = summarize(results, runs, model="(rescored)")
    md = md.replace("# Eval summary", f"# Eval summary (rescored {results_dir.name})", 1)
    out = results_dir / "summary_rescored.md"
    out.write_text(md, encoding="utf-8")
    return md


def main(results_dir: str) -> None:
    md = rescore(Path(results_dir))
    print(md.split("## По задачах")[0])
    print(Path(results_dir) / "summary_rescored.md")


if __name__ == "__main__":
    main(sys.argv[1])
