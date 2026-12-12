"""Aggregate the 3-round extended ablation into the numbers the report needs.

Per-round results, mean, range, and a paired difference confidence interval.

Pairing matters: the same question is asked in every config and every round, so
comparing configs must pair on (case_id, round), not on the marginal means. A
naive CI over all runs would treat 50 questions x 3 rounds as 150 independent
samples, which overstates precision - the repeated rounds are not new questions.

Run:
    python -m evals.summarize_extended
"""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

ARCHIVE = Path("../data/agent_eval/_archive")
OUT = Path("../docs/final/eval_freeze")
CONFIGS = ["full", "bm25", "norepair", "noeviden"]
ROUNDS = [1, 2, 3]


def load(cfg: str, rnd: int) -> list[dict]:
    p = ARCHIVE / f"ext_{cfg}_r{rnd}.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def t_crit(df: int) -> float:
    """Two-sided 95% t critical values for small df (df 1..30)."""
    table = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57, 6: 2.45, 7: 2.36,
             8: 2.31, 9: 2.26, 10: 2.23, 15: 2.13, 20: 2.09, 25: 2.06, 30: 2.04}
    if df in table:
        return table[df]
    return 1.96


def paired_ci(diffs: list[float]) -> dict:
    """95% CI of the mean paired difference."""
    n = len(diffs)
    if n < 2:
        return {"n": n, "mean": diffs[0] if diffs else None, "ci_low": None,
                "ci_high": None, "note": "insufficient pairs"}
    m = statistics.mean(diffs)
    sd = statistics.stdev(diffs)
    se = sd / math.sqrt(n)
    t = t_crit(n - 1)
    return {
        "n": n,
        "mean": round(m, 4),
        "sd": round(sd, 4),
        "ci_low": round(m - t * se, 4),
        "ci_high": round(m + t * se, 4),
        "significant": (m - t * se) > 0 or (m + t * se) < 0,
    }


def main() -> int:
    data: dict[str, dict[int, list[dict]]] = {}
    for cfg in CONFIGS:
        data[cfg] = {r: load(cfg, r) for r in ROUNDS}

    # ---- per-round + mean + range -------------------------------------
    per_config: dict[str, dict] = {}
    for cfg in CONFIGS:
        rounds = []
        for r in ROUNDS:
            rows = data[cfg][r]
            if not rows:
                continue
            n = len(rows)
            acc = sum(1 for x in rows if x["correct"]) / n
            by_cap = defaultdict(list)
            for x in rows:
                by_cap[x.get("capability")].append(x["correct"])
            rounds.append({
                "round": r, "n": n, "accuracy": round(acc, 4),
                "sql_success_rate": round(
                    sum(1 for x in rows if (x.get("rows_returned") or 0) > 0) / n, 4),
                "mean_tokens": round(statistics.mean(
                    [x.get("tokens") or 0 for x in rows]), 0),
                "p50_ms": round(statistics.median([x.get("elapsed_ms") or 0 for x in rows]), 1),
                "p95_ms": round(sorted([x.get("elapsed_ms") or 0 for x in rows])[
                    int(0.95 * (n - 1))], 1),
                "mean_sql_attempts": round(statistics.mean(
                    [x.get("sql_attempts") or 0 for x in rows]), 2),
                "mean_llm_calls": round(statistics.mean(
                    [x.get("llm_calls") or 0 for x in rows]), 2),
                "cost_usd_est": round(sum(x.get("tokens") or 0 for x in rows) / 1e6 * 0.28, 4),
                "by_capability": {k: round(sum(v) / len(v), 3) for k, v in by_cap.items()},
                "status_counts": {
                    s: sum(1 for x in rows if x.get("status") == s)
                    for s in {x.get("status") for x in rows}
                },
            })
        if not rounds:
            continue
        accs = [r["accuracy"] for r in rounds]
        per_config[cfg] = {
            "rounds": rounds,
            "accuracy_mean": round(statistics.mean(accs), 4),
            "accuracy_range": [round(min(accs), 4), round(max(accs), 4)],
            "accuracy_spread_pp": round((max(accs) - min(accs)) * 100, 1),
            "mean_tokens": round(statistics.mean([r["mean_tokens"] for r in rounds]), 0),
            "p50_ms": round(statistics.mean([r["p50_ms"] for r in rounds]), 1),
            "p95_ms": round(statistics.mean([r["p95_ms"] for r in rounds]), 1),
            "total_cost_usd_est": round(sum(r["cost_usd_est"] for r in rounds), 4),
        }

    # ---- paired comparisons -------------------------------------------
    paired: dict[str, dict] = {}
    for other in CONFIGS:
        if other == "full" or "full" not in per_config:
            continue
        diffs = []
        for r in ROUNDS:
            a = {x["case_id"]: x["correct"] for x in data["full"][r]}
            b = {x["case_id"]: x["correct"] for x in data[other][r]}
            for cid in set(a) & set(b):
                diffs.append(float(a[cid]) - float(b[cid]))
        paired[f"full_vs_{other}"] = paired_ci(diffs)

    # ---- error taxonomy for the gate -----------------------------------
    gate = {"unverified_numbers": 0, "sql_call_limit": 0, "other": 0}
    for r in ROUNDS:
        for x in data["full"][r]:
            if x.get("status") == "failed":
                err = str(x.get("agent_error") or "")
                if "unverified" in err:
                    gate["unverified_numbers"] += 1
                elif "sql_call_limit" in err:
                    gate["sql_call_limit"] += 1
                else:
                    gate["other"] += 1

    payload = {
        "configs": per_config,
        "paired_vs_full": paired,
        "full_failure_taxonomy": gate,
        "notes": [
            "Accuracy is judged by evals/grader.py against gold rows executed "
            "on the live schema.",
            "Paired CI pairs on (case_id, round); repeated rounds are NOT "
            "independent questions.",
            "Cost is estimated from token counts at list price, not billed.",
        ],
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "EXTENDED_RESULTS.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'config':<10}{'r1':>7}{'r2':>7}{'r3':>7}{'mean':>8}{'range':>13}{'tok':>7}")
    for cfg, d in per_config.items():
        rs = {r["round"]: r["accuracy"] for r in d["rounds"]}
        rng = f"{d['accuracy_range'][0]*100:.0f}-{d['accuracy_range'][1]*100:.0f}%"
        print(f"{cfg:<10}{rs.get(1,0)*100:>6.0f}%{rs.get(2,0)*100:>6.0f}%"
              f"{rs.get(3,0)*100:>6.0f}%{d['accuracy_mean']*100:>7.1f}%{rng:>13}"
              f"{d['mean_tokens']:>7.0f}")
    print("\npaired differences (full - other):")
    for k, v in paired.items():
        if v["mean"] is None:
            print(f"  {k}: {v.get('note')}")
            continue
        print(f"  {k:<24} {v['mean']*100:+.1f}pp "
              f"[{v['ci_low']*100:+.1f}, {v['ci_high']*100:+.1f}] "
              f"{'significant' if v['significant'] else 'not significant'}")
    print("\nfull failure taxonomy:", gate)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
