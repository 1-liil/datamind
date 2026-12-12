"""Six separate metrics, Dev and Frozen reported separately (P0-3).

The point of this script is that "accuracy" was being reported as ONE number
while at least four different things were being measured. They are separated
here, and each keeps its own denominator:

  1. sql_tool_success   - the SQL step itself returned rows without an error
  2. sql_result_correct - those rows match gold (gradeable SQL quality)
  3. task_completion    - the run ended in status=success
  4. evidence_pass      - runs where the gate had no unsupported numbers
  5. task_correct       - the final state is 'success' AND rows match gold
  6. gate_false_block   - runs blocked by the gate although their rows were
                          correct (the harm the gate does)

Confidence intervals are paired on (case_id, round): the three rounds of the
same question are NOT independent samples, so they are averaged per question
first and the CI is computed across questions.

Run:
    python -m evals.summarize_metrics --archive ../data/agent_eval/_archive
"""

from __future__ import annotations

import argparse
import json
import math
import statistics as st
from collections import defaultdict
from pathlib import Path

from evals.grader import rows_equal

DATA_DIR = Path(__file__).resolve().parent / "data"

CONFIGS = ("full", "bm25", "norepair", "noeviden")


def _gold() -> dict[str, list[dict]]:
    g = json.loads((DATA_DIR / "extended_gold.json").read_text(encoding="utf-8"))
    return {k: (v.get("rows") if isinstance(v, dict) else v) for k, v in g.items()}


def load(archive: Path, tag: str) -> dict[str, list[dict]]:
    """Load raw records and RE-DERIVE row correctness.

    The stored `correct` field is False whenever the run's status was not
    "success", so a run blocked by the evidence gate is recorded as wrong even
    when its SQL result was perfect. That conflates "the answer was wrong" with
    "we refused to emit it". Row correctness is therefore recomputed here from
    the stored rows against gold, without touching the original files.
    """
    gold = _gold()
    out: dict[str, list[dict]] = {}
    for cfg in CONFIGS:
        recs: list[dict] = []
        for i in range(1, 10):
            f = archive / f"{tag}_{cfg}_r{i}.jsonl"
            if not f.exists():
                continue
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                rec["round"] = i
                rows = rec.get("rows") or []
                g = gold.get(rec["case_id"])
                rec["rows_correct"] = bool(rows and g and rows_equal(rows, g))
                recs.append(rec)
        if recs:
            out[cfg] = recs
    return out


def _per_case(recs: list[dict], fn) -> dict[str, float]:
    """Average a per-run predicate across rounds, per case."""
    acc: dict[str, list[float]] = defaultdict(list)
    for r in recs:
        acc[r["case_id"]].append(1.0 if fn(r) else 0.0)
    return {k: sum(v) / len(v) for k, v in acc.items()}


def _ci(vals: list[float]) -> tuple[float, float, float]:
    n = len(vals)
    if n < 2:
        return (vals[0] if vals else 0.0, 0.0, 0.0)
    m = sum(vals) / n
    sd = st.stdev(vals)
    half = 1.96 * sd / math.sqrt(n)
    return m, m - half, m + half


def metrics_for(recs: list[dict]) -> dict[str, float]:
    n = len(recs)

    def sql_ran(r):
        return (r.get("rows_returned") or 0) > 0

    def rows_ok(r):
        return bool(r.get("rows_correct"))

    def completed(r):
        return r.get("status") == "success"

    def gate_blocked(r):
        return r.get("agent_error") == "unverified_numbers"

    def evidence_pass(r):
        return completed(r) or not gate_blocked(r)

    return {
        "n_runs": n,
        "sql_tool_success": sum(sql_ran(r) for r in recs) / n,
        "sql_result_correct": sum(rows_ok(r) for r in recs) / n,
        "task_completion": sum(completed(r) for r in recs) / n,
        "evidence_pass": sum(evidence_pass(r) for r in recs) / n,
        "task_correct": sum(completed(r) and rows_ok(r) for r in recs) / n,
        "gate_false_block": sum(gate_blocked(r) and rows_ok(r) for r in recs) / n,
        "gate_any_block": sum(gate_blocked(r) for r in recs) / n,
    }


KEYS = ("sql_tool_success", "sql_result_correct", "task_completion",
        "evidence_pass", "task_correct", "gate_false_block")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", default="../data/agent_eval/_archive")
    ap.add_argument("--tag", default="ext")
    ap.add_argument("--out", default="../data/agent_eval/metrics_split.json")
    args = ap.parse_args()

    data = load(Path(args.archive), args.tag)
    report: dict = {}

    for split in ("dev", "frozen", "all"):
        print(f"\n=== {split.upper()} ===")
        hdr = f"{'config':<9}" + "".join(f"{k[:11]:>13}" for k in KEYS)
        print(hdr)
        report[split] = {}
        for cfg, recs in data.items():
            sub = [r for r in recs if split == "all" or r.get("split") == split]
            if not sub:
                continue
            m = metrics_for(sub)
            report[split][cfg] = {k: round(m[k], 4) for k in KEYS} | {"n_runs": m["n_runs"]}
            print(f"{cfg:<9}" + "".join(f"{m[k]*100:>12.1f}%" for k in KEYS))

    # paired CI, per question, across rounds
    print("\n=== paired differences (per-question mean over rounds) ===")
    full = data.get("full", [])
    report["paired_vs_full"] = {}
    for cfg in CONFIGS[1:]:
        other = data.get(cfg, [])
        if not full or not other:
            continue
        a = _per_case(full, lambda r: bool(r.get("correct")) and r.get("status") == "success")
        b = _per_case(other, lambda r: bool(r.get("correct")) and r.get("status") == "success")
        common = sorted(set(a) & set(b))
        diffs = [a[c] - b[c] for c in common]
        m, lo, hi = _ci(diffs)
        sig = lo > 0 or hi < 0
        report["paired_vs_full"][cfg] = {
            "n_cases": len(diffs), "mean": round(m, 4),
            "ci_low": round(lo, 4), "ci_high": round(hi, 4),
            "significant": sig,
        }
        print(f"  full - {cfg:<9} {m*100:+6.1f}pp "
              f"[{lo*100:+6.1f}, {hi*100:+6.1f}]  n={len(diffs)}  "
              f"{'significant' if sig else 'not significant'}")

    # window-function scope, stated explicitly
    print("\n=== window capability scope ===")
    report["window_scope"] = {}
    for cfg, recs in data.items():
        w = [r for r in recs if r.get("capability") == "window"]
        if not w:
            continue
        ids = sorted({r["case_id"] for r in w})
        splits = sorted({r.get("split") for r in w})
        rounds = sorted({r["round"] for r in w})
        acc = sum(1 for r in w if r.get("correct")) / len(w)
        report["window_scope"][cfg] = {
            "n_runs": len(w), "n_cases": len(ids), "cases": ids,
            "splits": splits, "rounds": rounds, "accuracy": round(acc, 4),
        }
        print(f"  {cfg:<9} {len(ids)} cases {splits} x {len(rounds)} rounds "
              f"= {len(w)} runs, acc={acc*100:.1f}%  ids={ids}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
