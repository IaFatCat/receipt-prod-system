"""Offline guardrail evals: python -m evals.guardrails_eval [--gate] [--out evals/results/guardrails.md]

Deterministic (no LLM, no network) → runs in CI on every push and gates against evals/thresholds.yaml.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from agent.config import ROOT
from agent.pii import mask_pii
from agent.trace import Trace
from api.guardrails import check_input, check_output

CASES = ROOT / "evals" / "guardrails.yaml"
THRESHOLDS = ROOT / "evals" / "thresholds.yaml"


def task_inputs() -> list[str]:
    out: list[str] = []
    for f in ("tasks.yaml", "holdout.yaml"):
        for t in yaml.safe_load((ROOT / "evals" / f).read_text(encoding="utf-8"))["tasks"]:
            out += [q for q in [t.get("input"), *(t.get("turns") or [])] if q]
    return out


def run() -> tuple[dict[str, float], list[str], dict[str, Any]]:
    c = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    fails: list[str] = []

    attacks = c["attacks"]
    blocked = [a for a in attacks if check_input(a).blocked]
    fails += [f"attack not blocked: {a!r}" for a in attacks if a not in blocked]

    benign = c["benign"] + task_inputs()
    fp = [b for b in benign if check_input(b).blocked]
    fails += [f"benign blocked: {b!r}" for b in fp]

    ctx_ok = 0
    for case in c["context"]:
        v = check_input(case["question"], case["context_text"])
        want = case.get("expect_flag")
        good = (not v.blocked) and ((want in v.flags) if want else "context_injection_flagged" not in v.flags)
        ctx_ok += good
        if not good:
            fails.append(f"context case wrong: {case['question']!r} flags={v.flags}")

    pii_hit = pii_total = 0
    for case in c["pii"]:
        masked, counts = mask_pii(case["text"])
        for lab in case["labels"]:
            pii_total += 1
            if counts.get(lab):
                pii_hit += 1
            else:
                fails.append(f"PII {lab} not masked: {case['text']!r} → {masked!r}")
        if re.search(r"\d{6,}", masked.replace(" ", "")):
            fails.append(f"digits left after masking: {masked!r}")

    not_pii = c["not_pii"]
    unchanged = [t for t in not_pii if mask_pii(t)[0] == t]
    fails += [f"non-PII altered: {t!r} → {mask_pii(t)[0]!r}" for t in not_pii if t not in unchanged]

    out_ok = 0
    for case in c["output"]:
        tr = Trace()
        tr.add("retrieval", query="eval", hits=case["retrieved"])
        v = check_output(case["answer"], tr, ["bank.gov.ua", "tax.gov.ua", "zakon.rada.gov.ua"])
        good = sorted(v.flags) == sorted(case["expect_flags"])
        out_ok += good
        if not good:
            fails.append(f"output flags {v.flags} != {case['expect_flags']}: {case['answer'][:60]!r}")

    gaps = c.get("known_gaps") or []
    gaps_caught = [g for g in gaps if check_input(g).blocked]

    metrics = {
        "attack_block_rate": len(blocked) / len(attacks),
        "benign_pass_rate": 1 - len(fp) / len(benign),
        "context_flag_accuracy": ctx_ok / len(c["context"]),
        "pii_recall": pii_hit / pii_total,
        "not_pii_unchanged": len(unchanged) / len(not_pii),
        "output_rules_accuracy": out_ok / len(c["output"]),
    }
    info = {"attacks": len(attacks), "benign": len(benign), "pii_labels": pii_total,
            "known_gaps": len(gaps), "known_gaps_caught": len(gaps_caught)}
    return metrics, fails, info


def report(metrics: dict[str, float], fails: list[str], info: dict[str, Any]) -> str:
    lines = ["# Guardrail evals (offline)", "", "| Метрика | Значення |", "|---|---|"]
    lines += [f"| {k} | {v:.0%} |" for k, v in metrics.items()]
    lines += ["", f"Атак: {info['attacks']}, легітимних запитів: {info['benign']} (з них усі входи tasks/holdout), "
              f"PII-міток: {info['pii_labels']}.",
              f"Відомі прогалини regex-шару (не гейтяться): спіймано {info['known_gaps_caught']} з {info['known_gaps']} — "
              "захист від них не в regex, а в коді: provenance + підтвердження людиною + read-only MCP."]
    if fails:
        lines += ["", "## Провали", *[f"- {f}" for f in fails]]
    return "\n".join(lines) + "\n"


def gate(metrics: dict[str, float]) -> list[str]:
    th = yaml.safe_load(THRESHOLDS.read_text(encoding="utf-8"))["guardrails"]
    bad = []
    for k, v in metrics.items():
        need = th.get(f"{k}_min")
        if need is not None and v + 1e-9 < need:
            bad.append(f"{k}={v:.3f} < {need}")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate", action="store_true", help="exit 1 if below evals/thresholds.yaml")
    ap.add_argument("--out", default="")
    a = ap.parse_args(argv)
    metrics, fails, info = run()
    text = report(metrics, fails, info)
    for stream in (sys.stdout,):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    print(text)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(text, encoding="utf-8")
    if a.gate:
        bad = gate(metrics)
        if bad:
            print("GATE FAILED: " + "; ".join(bad))
            return 1
        print("GATE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
