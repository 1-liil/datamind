"""Experiment D: aggregate execution traces into resource and latency metrics.

Reads the raw JSONL produced by the ablation scripts (which record per-run
tokens, steps and per-step durations) and emits the tables the report needs.

Boundary: token counts come from the model API's own `usage` field via
StepTrace.total_tokens. Cost is a *derived* figure using a published unit price,
not a billed amount, and is labelled as such in the output.

Tool-call counting is explicit and separated: an LLM call is a planner decision
that produced a trace; a tool call is any action other than `finish`.

Usage:
    python -m evals.trace_metrics --inputs ../data/agent_eval/exp_a_run1.jsonl \
        --out ../docs/final/agent_eval/exp_d_trace.json
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

# DeepSeek published list price (USD per 1M tokens), used only for estimation.
PRICE = {"input": 0.28, "output": 0.42}


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(p * (len(s) - 1)))))
    return round(s[idx], 1)


def summarize(records: list[dict], label: str) -> dict:
    if not records:
        return {"label": label, "n": 0}

    tokens = [r.get("total_tokens") or 0 for r in records]
    elapsed = [r.get("elapsed_ms") or 0 for r in records]
    steps = [r.get("steps") or 0 for r in records]
    sql = [r.get("sql_attempts") or 0 for r in records]
    rounds = [max(0, (r.get("sql_attempts") or 0) - 1) for r in records]
    llm = [r.get("llm_calls") or r.get("steps") or 0 for r in records]

    ok = [r for r in records if r.get("a1", {}).get("correct") or r.get("correct")]
    fail = [r for r in records if r not in ok]

    def mean(xs: list[float]) -> float:
        return round(statistics.mean(xs), 1) if xs else 0.0

    # Token split is not recorded per-direction in the trace; report total only
    # and mark the split as unavailable rather than inventing it.
    cost = sum(t / 1e6 * PRICE["input"] for t in tokens)  # conservative: all input

    return {
        "label": label,
        "n": len(records),
        "tokens": {
            "mean": mean(tokens), "p50": pct(tokens, 0.50),
            "p95": pct(tokens, 0.95), "max": max(tokens) if tokens else 0,
            "direction_split": "unavailable (trace stores total only)",
        },
        "calls": {
            "mean_llm": mean(llm),
            "mean_tool": mean([max(0, s - 1) for s in steps]),   # finish is not a tool
            "mean_sql": mean(sql),
            "mean_repair_rounds": mean(rounds),
            "max_repair_rounds": max(rounds) if rounds else 0,
        },
        "latency_ms": {
            "mean": mean(elapsed), "p50": pct(elapsed, 0.50),
            "p95": pct(elapsed, 0.95), "p99": pct(elapsed, 0.99),
            "max": max(elapsed) if elapsed else 0,
        },
        "cost_usd_est": round(cost, 6),
        "cost_note": "estimated from total tokens at list price; not a billed amount",
        "success_breakdown": {
            "correct": len(ok), "incorrect_or_failed": len(fail),
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", nargs="+", required=True)
    ap.add_argument("--out", default="docs/final/agent_eval/exp_d_trace.json")
    args = ap.parse_args()

    groups: dict[str, list[dict]] = {}
    for path in args.inputs:
        p = Path(path)
        if not p.exists():
            print(f"[skip] {p} missing")
            continue
        rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
        groups[p.stem] = rows

    out = {"groups": {}, "price_used": PRICE}
    for label, rows in groups.items():
        out["groups"][label] = summarize(rows, label)

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'group':<26}{'n':>4}{'tok':>8}{'LLM':>6}{'SQL':>5}{'P50ms':>8}{'P95ms':>8}{'correct':>9}")
    for label, s in out["groups"].items():
        if not s.get("n"):
            continue
        print(f"{label:<26}{s['n']:>4}{s['tokens']['mean']:>8.0f}"
              f"{s['calls']['mean_llm']:>6.1f}{s['calls']['mean_sql']:>5.1f}"
              f"{s['latency_ms']['p50']:>8.0f}{s['latency_ms']['p95']:>8.0f}"
              f"{s['success_breakdown']['correct']:>9}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
