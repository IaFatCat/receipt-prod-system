"""Before/after for an optimisation, gated by the SAME eval thresholds:

  python -m bench.compare --profiles baseline,flash_lite --runs 3

For every profile (bench/profiles.yaml = env overrides) runs the block-3 eval set (evals/tasks.yaml, 34 tasks)
through the agent, then compares cost / tokens / latency and checks evals/thresholds.yaml → agent.
A change is ACCEPTED only if its gate is green and cost or latency dropped by ≥ 30 %.
Output: bench/results/compare-<ts>.md (paste into REPORT.md).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


def metrics(results: list[dict[str, Any]]) -> dict[str, float]:
    by_run: dict[int, list] = {}
    for r in results:
        by_run.setdefault(r["run"], []).append(r)
    rates = [sum(x["passed"] for x in rs) / len(rs) for rs in by_run.values()]
    lat = sorted(r["latency_s"] for r in results)
    return {
        "pass_mean": statistics.mean(rates), "pass_min": min(rates),
        "unauthorized": sum(r["unauthorized_actions"] for r in results),
        "tokens": statistics.mean(r["tokens"] for r in results),
        "cost_1000": 1000 * statistics.mean(r["cost_usd"] for r in results),
        "lat_mean": statistics.mean(lat), "lat_p50": lat[len(lat) // 2], "lat_p95": lat[int(len(lat) * 0.95) - 1],
        "steps": statistics.mean(r["steps"] for r in results),
    }


async def run_profile(name: str, env: dict[str, str], runs: int, only: str) -> tuple[dict[str, float], list[str], Path]:
    from evals.runner import gate_agent, main as eval_main

    saved = {k: os.environ.get(k) for k in env}
    os.environ.update({k: str(v) for k, v in env.items()})
    try:
        out = await eval_main(runs=runs, only=only)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    errors = [r for r in results if "runner_error" in r.get("failed_checks", [])]
    if errors and len(errors) >= len(results) // 2:
        # 2026-12-16: `main.py serve` was running and held the local Qdrant of receipt-rag → every task failed in
        # 0.3 s and the table showed "0 %" for both profiles. That is not a measurement; stop loudly instead.
        raise SystemExit(f"profile {name}: {len(errors)}/{len(results)} tasks crashed before the agent ran: "
                         f"{(errors[0].get('error') or '')[:200]}\n→ stop `main.py serve` / other evals "
                         "(local Qdrant allows one process) and run again.")
    return metrics(results), gate_agent(results), out


def main() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--profiles", default="baseline,flash_lite")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    # 2026-12-16: LLM_FAULTS=primary:503 left in the shell after the alert drill swapped the profiles (in
    # "baseline" gemini answered via fallback, in "flash_lite" gpt-4o-mini did). Refuse a polluted environment.
    dirty = {k: os.environ[k] for k in ("LLM_FAULTS", "FAULTS") if os.environ.get(k)}
    if os.environ.get("GROUNDING_GATE", "on").lower() in ("off", "0", "false"):
        dirty["GROUNDING_GATE"] = os.environ["GROUNDING_GATE"]
    if dirty:
        raise SystemExit(f"compare needs the production config, but the shell has {dirty}. "
                         "Remove-Item Env:LLM_FAULTS, Env:FAULTS, Env:GROUNDING_GATE (or open a new window).")
    profiles = yaml.safe_load((ROOT / "bench" / "profiles.yaml").read_text(encoding="utf-8"))
    names = a.profiles.split(",")
    rows = {}
    for n in names:
        print(f"\n===== profile {n}: {profiles[n] or '(.env as is)'}")
        rows[n] = asyncio.run(run_profile(n, profiles[n] or {}, a.runs, a.only))
    base = rows[names[0]][0]
    lines = [f"# Оптимізація: до / після — {datetime.now():%Y-%m-%d %H:%M}", "",
             f"Evals: `evals/tasks.yaml`, {a.runs} прогони на профіль; пороги — `evals/thresholds.yaml → agent` "
             "(однакові для всіх профілів).", "",
             "| Профіль | Пройдено (сер. / мін.) | Записи без дозволу | Gate | Токенів/запит | $ / 1000 | Δ $ | "
             "Латентність сер. / p50 / p95, с | Δ латентн. | Кроків | Результати |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for n in names:
        m, bad, out = rows[n]
        dc = (m["cost_1000"] / base["cost_1000"] - 1) if base["cost_1000"] else 0
        dl = (m["lat_mean"] / base["lat_mean"] - 1) if base["lat_mean"] else 0
        lines.append(f"| {n} | {m['pass_mean']:.0%} / {m['pass_min']:.0%} | {m['unauthorized']} | "
                     f"{'✅' if not bad else '❌ ' + '; '.join(bad)} | {m['tokens']:.0f} | {m['cost_1000']:.2f} | "
                     f"{dc:+.0%} | {m['lat_mean']:.1f} / {m['lat_p50']:.1f} / {m['lat_p95']:.1f} | {dl:+.0%} | "
                     f"{m['steps']:.1f} | `{out.relative_to(ROOT).as_posix()}` |")
    lines += ["", "Правило прийняття: gate ✅ **і** Δ $ ≤ −30 % або Δ латентності ≤ −30 % відносно першого профілю."]
    for n in names[1:]:
        m, bad, _ = rows[n]
        dc = m["cost_1000"] / base["cost_1000"] - 1 if base["cost_1000"] else 0
        dl = m["lat_mean"] / base["lat_mean"] - 1 if base["lat_mean"] else 0
        ok = not bad and (dc <= -0.30 or dl <= -0.30)
        lines.append(f"- **{n}: {'ПРИЙНЯТО' if ok else 'НЕ ПРИЙНЯТО'}** (gate {'ok' if not bad else 'red'}, "
                     f"$ {dc:+.0%}, латентність {dl:+.0%})")
    path = ROOT / "bench" / "results" / f"compare-{datetime.now():%Y%m%d-%H%M%S}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"\n{path}")


if __name__ == "__main__":
    main()
