"""Latency & cost benchmark against a RUNNING API (python main.py serve).

  python -m bench.bench --key <emp key> --admin-key <admin key> --runs 3            warm, cache bypassed
  python -m bench.bench --key ... --admin-key ... --mode hit                         cache hits
  python -m bench.bench --key ... --admin-key ... --mode cold --n 1                  first request after a restart
  python -m bench.bench --key ... --admin-key ... --concurrency 20 --runs 1          20 clients at once

Each request goes to /v1/ask/stream (SSE), so the client measures:
  TTFT  time to the first `token` event (first guarded sentence — what the user sees)
  E2E   time to the `final` event
The server-side breakdown comes from the request trace (GET /v1/traces/{id}, admin key):
  guard_in · cache · queue · agent (= Σ LLM calls + Σ tools incl. retrieval) · guard_out
Results: bench/results/<ts>/raw.json + summary.md (paste into REPORT.md).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_TAGS = {"side_effect", "memory", "faults", "feedback", "llm_fallback"}


def queries(n: int) -> list[str]:
    """≥20 different questions from the eval sets (no side effects, no fault injection)."""
    out: list[str] = []
    for f in ("tasks.yaml", "holdout.yaml"):
        for t in yaml.safe_load((ROOT / "evals" / f).read_text(encoding="utf-8"))["tasks"]:
            if t.get("input") and not (set(t.get("tags", [])) & EXCLUDE_TAGS) and t["input"] not in out:
                out.append(t["input"])
    return out[:n]


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = (len(xs) - 1) * p / 100
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


async def one(client: httpx.AsyncClient, q: str, key: str, no_cache: bool) -> dict[str, Any]:
    headers = {"X-API-Key": key, "Accept": "text/event-stream"}
    if no_cache:
        headers["Cache-Control"] = "no-cache"
    t0 = time.perf_counter()
    ttft = None
    final: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    status = None
    async with client.stream("POST", "/v1/ask/stream", json={"question": q}, headers=headers) as r:
        status = r.status_code
        if r.status_code != 200:
            body = await r.aread()
            return {"q": q, "status": status, "error": body.decode("utf-8", "replace")[:300],
                    "e2e_s": time.perf_counter() - t0}
        event = None
        async for line in r.aiter_lines():
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and event:
                data = json.loads(line.split(":", 1)[1].strip())
                if event == "token" and ttft is None:
                    ttft = time.perf_counter() - t0
                elif event == "final":
                    final = data
                elif event == "error":
                    error = data
    e2e = time.perf_counter() - t0
    return {"q": q, "status": status, "ttft_s": ttft, "e2e_s": e2e, "final": final, "error": error,
            "trace_id": (final or error or {}).get("trace_id")}


async def breakdown(client: httpx.AsyncClient, trace_id: str, admin_key: str) -> dict[str, float]:
    r = await client.get(f"/v1/traces/{trace_id}", headers={"X-API-Key": admin_key})
    if r.status_code != 200:
        return {}
    out: dict[str, float] = {}
    for line in r.text.splitlines():
        e = json.loads(line)
        d = e.get("data", {})
        if e.get("type") == "stage":
            out[f"stage.{d['name']}"] = out.get(f"stage.{d['name']}", 0) + d["ms"]
        elif e.get("type") == "llm_call":
            out["llm.total"] = out.get("llm.total", 0) + (d.get("latency_ms") or 0)
            out["llm.calls"] = out.get("llm.calls", 0) + 1
            if d.get("ttft_ms") is not None and "llm.first_ttft" not in out:
                out["llm.first_ttft"] = d["ttft_ms"]
        elif e.get("type") == "tool_call":
            k = f"tool.{d['name']}"
            out[k] = out.get(k, 0) + (d.get("latency_ms") or 0)
    return out


async def main(a: argparse.Namespace) -> Path:
    qs = queries(a.n)
    if len(qs) < min(a.n, 20):
        print(f"only {len(qs)} queries available", file=sys.stderr)
    no_cache = a.mode != "hit"
    rows: list[dict[str, Any]] = []
    limits = httpx.Limits(max_connections=max(20, a.concurrency))
    async with httpx.AsyncClient(base_url=a.base_url, timeout=a.timeout, limits=limits) as client:
        if a.mode == "hit":  # prime the cache once, then measure hits
            for q in qs:
                await one(client, q, a.key, no_cache=False)
        sem = asyncio.Semaphore(a.concurrency)

        async def task(run: int, q: str) -> None:
            async with sem:
                r = await one(client, q, a.key, no_cache)
            r["run"] = run
            if r.get("trace_id") and a.admin_key:
                r["breakdown"] = await breakdown(client, r["trace_id"], a.admin_key)
            rows.append(r)
            ok = "✅" if r["status"] == 200 and r.get("final") else "❌"
            ttft = f"{r['ttft_s']:.2f}" if r.get("ttft_s") else "—"
            print(f"{ok} run{run} ttft={ttft}s e2e={r['e2e_s']:.2f}s {q[:60]}")

        for run in range(a.runs):
            await asyncio.gather(*(task(run, q) for q in qs))
            if any(_err_kind(r).endswith("budget_exceeded") for r in rows):
                print("\n!!! 429 budget_exceeded: денний бюджет ключа вичерпано. Перезапустіть serve з "
                      "DAILY_BUDGET_TOKENS=5000000 і DAILY_BUDGET_USD=5 і запустіть бенчмарк знову.", file=sys.stderr)
                break

    out = ROOT / "bench" / "results" / f"{datetime.now():%Y%m%d-%H%M%S}-{a.mode}-c{a.concurrency}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "raw.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (out / "summary.md").write_text(summarize(rows, a), encoding="utf-8")
    print(f"\n{out / 'summary.md'}")
    return out


def summarize(rows: list[dict[str, Any]], a: argparse.Namespace) -> str:
    ok = [r for r in rows if r["status"] == 200 and r.get("final")]
    ttft = [r["ttft_s"] for r in ok if r.get("ttft_s")]
    e2e = [r["e2e_s"] for r in ok]
    usage = [r["final"]["usage"] for r in ok]
    cost = [u["cost_usd"] for u in usage]
    toks_in = [u["input_tokens"] for u in usage]
    toks_cached = [u["cached_input_tokens"] for u in usage]
    toks_out = [u["output_tokens"] for u in usage]
    lines = [
        f"# Benchmark — {datetime.now():%Y-%m-%d %H:%M} · mode={a.mode} · concurrency={a.concurrency} · "
        f"{len({r['q'] for r in rows})} запитів × {a.runs} прогони",
        "",
        f"Успішних: {len(ok)} з {len(rows)} · помилок: "
        + (", ".join(f"{s}×{n}" for s, n in sorted(_count(_err_kind(r) for r in rows if r not in ok).items())) or "0"),
        "",
        "| Метрика | p50 | p95 | p99 | max | n |",
        "|---|---|---|---|---|---|",
        f"| TTFT, с (перше речення клієнту) | {pct(ttft, 50):.2f} | {pct(ttft, 95):.2f} | {pct(ttft, 99):.2f} | "
        f"{max(ttft, default=float('nan')):.2f} | {len(ttft)} |",
        f"| E2E, с | {pct(e2e, 50):.2f} | {pct(e2e, 95):.2f} | {pct(e2e, 99):.2f} | {max(e2e, default=float('nan')):.2f} | {len(e2e)} |",
        "",
        "p99 на ~60 вимірах — фактично максимум; дивитись разом з max.",
        "",
    ]
    bds = [r.get("breakdown") or {} for r in ok]
    keys = sorted({k for b in bds for k in b if k != "llm.calls"})
    if keys:
        lines += ["## Де йде час (сервер, з trace), мс", "", "| Етап | середнє | p50 | p95 | частка E2E |", "|---|---|---|---|---|"]
        e2e_ms = statistics.mean(e2e) * 1000 if e2e else 1
        for k in keys:
            xs = [b.get(k, 0.0) for b in bds]
            lines.append(f"| {k} | {statistics.mean(xs):.0f} | {pct(xs, 50):.0f} | {pct(xs, 95):.0f} | "
                         f"{statistics.mean(xs) / e2e_ms:.0%} |")
        calls = [b.get("llm.calls", 0) for b in bds]
        lines += ["", f"Викликів LLM на запит (сер.): {statistics.mean(calls):.1f}", ""]
    if usage:
        lines += [
            "## Токени і вартість (реальні `usage` з відповіді)", "",
            "| | на запит (сер.) | на 1000 запитів |", "|---|---|---|",
            f"| вхідні токени | {statistics.mean(toks_in):.0f} | {1000 * statistics.mean(toks_in):,.0f} |",
            f"| з них кешовані провайдером | {statistics.mean(toks_cached):.0f} "
            f"({sum(toks_cached) / max(1, sum(toks_in)):.0%}) | |",
            f"| вихідні токени | {statistics.mean(toks_out):.0f} | {1000 * statistics.mean(toks_out):,.0f} |",
            f"| **LLM, $** | {statistics.mean(cost):.5f} | **{1000 * statistics.mean(cost):.2f}** |",
            "",
        ]
        lines += cost_split(ok)
    return "\n".join(lines) + "\n"


def cost_split(ok: list[dict[str, Any]]) -> list[str]:
    """Where the $ goes: cached prefix vs uncached input vs output, priced per answering model (.env prices).
    Embeddings / rerank are local ($0 per token, CPU time is in the stage table); evals use no LLM judge."""
    try:
        from agent.config import Settings

        s = Settings.from_env()
    except Exception:  # noqa: BLE001
        return []
    parts = {"cached": 0.0, "uncached": 0.0, "output": 0.0}
    for r in ok:
        u, model = r["final"]["usage"], r["final"].get("model")
        p_in, p_cached, p_out = s.prices_for(model)
        parts["cached"] += u["cached_input_tokens"] * p_cached / 1e6
        parts["uncached"] += max(0, u["input_tokens"] - u["cached_input_tokens"]) * p_in / 1e6
        parts["output"] += u["output_tokens"] * p_out / 1e6
    total = sum(parts.values()) or 1
    n = max(1, len(ok))
    return ["### Структура вартості", "", "| Складова | $ / 1000 запитів | частка |", "|---|---|---|",
            *[f"| {k} | {1000 * v / n:.3f} | {v / total:.0%} |" for k, v in parts.items()],
            "| embeddings bge-m3 (Ollama, локально) | 0 | — (час: tool.search_policy) |",
            "| rerank bge-reranker-v2-m3 (CPU, локально) | 0 | — (час: tool.search_policy) |",
            "| LLM-суддя | 0 | — (перевірки evals детерміновані) |", ""]


def _err_kind(r: dict[str, Any]) -> str:
    """429 budget_exceeded ≠ 429 rate_limited: the first means raise DAILY_BUDGET_* for the benchmark."""
    err = r.get("error")
    if isinstance(err, str):
        try:
            err = json.loads(err)
        except ValueError:
            err = {}
    kind = (err or {}).get("error") if isinstance(err, dict) else None
    return f"{r['status']} {kind}" if kind else str(r["status"])


def _count(xs: Any) -> dict[Any, int]:
    d: dict[Any, int] = {}
    for x in xs:
        d[x] = d.get(x, 0) + 1
    return d


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--admin-key", default="", help="for the per-stage breakdown from traces")
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--mode", choices=["miss", "hit", "cold"], default="miss")
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=300)
    args = ap.parse_args()
    if args.mode == "cold":
        args.runs = 1
    asyncio.run(main(args))
