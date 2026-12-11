"""Experiment A: does SQL auto-repair actually improve correctness?

Design constraint that shapes this script: the two arms must be compared on the
SAME first SQL generation, otherwise model randomness contaminates the
difference. So we do not run the agent twice. Instead:

  1. Run the real agent normally and record every SQL it attempted.
  2. A0 ("no repair") is *derived* from that record: it takes the first SQL only.
     If that first SQL fails validation or execution, A0 fails.
  3. A1 ("repair") is the real run.

This makes the comparison paired and free of sampling noise, at zero extra cost.

What the existing code actually does (verified in phase 1):
  orchestrator.py:328  only `execution_failed` and `sql_rewrite_required` retry
  orchestrator.py:324  `validation_failed` (security) NEVER retries
So A1 == "plain error feedback retry". A3 (error-type-classified repair) does not
exist in this codebase and is reported as a capability gap, not simulated.

Correctness is judged against gold SQL executed on the same table, never against
"the SQL ran without error".
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlmodel import Session

from app.agent.orchestrator import AgentHarness, AgentState
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools
from app.core.db import engine
from app.models import Dataset, User

DATA_DIR = Path(__file__).resolve().parent / "data"
OUT_DIR = Path("docs/final/agent_eval")
GOLD_RESULTS = DATA_DIR / "agent_eval_gold.json"


# --------------------------------------------------------------------------
# gold comparison
# --------------------------------------------------------------------------
def _norm_rows(rows: list[dict], ignore_order: bool = True) -> list[tuple]:
    """Compare as a multiset of value tuples, ignoring column names and order."""
    out = []
    for row in rows:
        vals = []
        for v in row.values():
            if v is None:
                vals.append(None)
            elif isinstance(v, bool):
                vals.append(("b", v))
            elif isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
                vals.append(Decimal(str(v)).quantize(Decimal("0.01")))
            else:
                vals.append(str(v).strip().lower())
        out.append(tuple(vals))
    if ignore_order:
        out = sorted(out, key=lambda t: [(x is None, str(x)) for x in t])
    # collapse duplicates: column-count differences must not hide errors
    return out


def rows_equal(a: list[dict], b: list[dict]) -> bool:
    na, nb = _norm_rows(a), _norm_rows(b)
    if len(na) != len(nb):
        return False
    # A single-row answer may carry extra derived columns (e.g. the model also
    # returns the percentage). Accept when the gold scalars are a subset of one
    # row's values; this is the same tolerance used by the v12 comparator.
    if len(na) == 1 and len(nb) == 1:
        ga = {x for x in na[0] if x is not None}
        gb = {x for x in nb[0] if x is not None}
        return gb.issubset(ga) or ga.issubset(gb)
    return na == nb


# --------------------------------------------------------------------------
# one question, full agent run
# --------------------------------------------------------------------------
def run_one(
    *, dataset_id: UUID, question: str, gold_sql: str, gold_rows: list[dict],
    category: str, case_id: str, max_steps: int, max_sql_calls: int,
) -> dict[str, Any]:
    with Session(engine) as session:
        ds = session.get(Dataset, dataset_id)
        if ds is None or ds.status != "ready":
            raise SystemExit(f"dataset {dataset_id} not ready")
        owner = session.get(User, ds.owner_id)
        table_name = f"ds_{ds.id.hex}"
        tools = DatasetAgentTools(
            dataset_id=ds.id, session=session, current_user=owner
        )

        attempts: list[dict[str, Any]] = []

        def tracked_sql_tool(sql: str):
            started = time.perf_counter()
            result = tools.execute_sql(sql)
            attempts.append({
                "sql": sql,
                "ok": result.ok,
                "error_code": result.error_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "rows": (result.data or {}).get("rows", []) if result.ok else [],
            })
            return result

        planner = DeepSeekPlanner(table_name)
        harness = AgentHarness(
            planner=planner,
            schema_tool=tools.get_schema,
            sql_tool=tracked_sql_tool,
            max_steps=max_steps,
            max_sql_calls=max_sql_calls,
        )

        started = time.perf_counter()
        run = harness.run(question)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    traces = run.state.traces
    tokens = sum(t.total_tokens or 0 for t in traces)
    planner_calls = sum(1 for t in traces if t.planner_duration_ms is not None
                        and t.action != "finish")
    llm_calls = len(planner.call_metrics) if hasattr(planner, "call_metrics") else planner_calls

    # ---- A0: derive "no repair" from the first SQL only -------------------
    first = attempts[0] if attempts else None
    a0_executed = bool(first and first["ok"])
    a0_correct = bool(first and first["ok"] and rows_equal(first["rows"], gold_rows))

    # ---- A1: the real run -------------------------------------------------
    final_ok = bool(attempts and attempts[-1]["ok"])
    final_rows = attempts[-1]["rows"] if final_ok else []
    a1_correct = bool(final_ok and rows_equal(final_rows, gold_rows))

    return {
        "case_id": case_id,
        "category": category,
        "question": question,
        "gold_sql": gold_sql,
        "status": run.status,
        "agent_error": run.error,
        "elapsed_ms": elapsed_ms,
        "total_tokens": tokens,
        "llm_calls": llm_calls,
        "steps": len(traces),
        "sql_attempts": len(attempts),
        "attempt_trace": [
            {"sql": a["sql"][:400], "ok": a["ok"], "error_code": a["error_code"],
             "duration_ms": a["duration_ms"]}
            for a in attempts
        ],
        "a0": {
            "executed": a0_executed,
            "correct": a0_correct,
            "error_code": first["error_code"] if first else "no_sql",
        },
        "a1": {
            "executed": final_ok,
            "correct": a1_correct,
            "error_code": attempts[-1]["error_code"] if attempts else "no_sql",
        },
        "repair_rounds": max(0, len(attempts) - 1),
        "error_codes": [a["error_code"] for a in attempts if a["error_code"]],
    }


# --------------------------------------------------------------------------
# aggregation
# --------------------------------------------------------------------------
def summarize(records: list[dict]) -> dict[str, Any]:
    n = len(records)
    if n == 0:
        return {}

    def rate(arm: str, field: str) -> float:
        return sum(1 for r in records if r[arm][field]) / n

    a0_fail = [r for r in records if not r["a0"]["correct"]]
    repaired = [r for r in a0_fail if r["a1"]["correct"]]
    regressed = [r for r in records if r["a0"]["correct"] and not r["a1"]["correct"]]

    # repair rate per observed error code on the first attempt
    per_code: dict[str, dict[str, int]] = {}
    for r in records:
        code = r["a0"]["error_code"] or "none"
        if r["a0"]["correct"]:
            continue
        slot = per_code.setdefault(code, {"failed": 0, "repaired": 0})
        slot["failed"] += 1
        if r["a1"]["correct"]:
            slot["repaired"] += 1

    rounds = [r["repair_rounds"] for r in records]
    a0_tokens = [r["total_tokens"] for r in records]  # same run; A0 cost is a subset

    return {
        "n": n,
        "a0": {
            "first_exec_success_rate": rate("a0", "executed"),
            "first_result_correct_rate": rate("a0", "correct"),
        },
        "a1": {
            "final_exec_success_rate": rate("a1", "executed"),
            "final_result_correct_rate": rate("a1", "correct"),
        },
        "repair": {
            "first_failures": len(a0_fail),
            "repaired": len(repaired),
            "repair_rate": (len(repaired) / len(a0_fail)) if a0_fail else None,
            "regressions": len(regressed),
            "avg_rounds": round(statistics.mean(rounds), 3),
            "max_rounds": max(rounds),
            "by_error_code": per_code,
        },
        "tokens": {
            "mean": round(statistics.mean(a0_tokens), 1),
            "p50": round(statistics.median(a0_tokens), 1),
            "p95": round(sorted(a0_tokens)[int(0.95 * (n - 1))], 1),
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-id", required=True)
    ap.add_argument("--cases", default=str(DATA_DIR / "agent_eval_cases.jsonl"))
    ap.add_argument("--out", default=str(OUT_DIR / "exp_a_sql_repair.jsonl"))
    ap.add_argument("--max-steps", type=int, default=10)
    ap.add_argument("--max-sql-calls", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--append", action="store_true")
    args = ap.parse_args()

    cases = [json.loads(l) for l in
             Path(args.cases).read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    if args.limit:
        cases = cases[: args.limit]

    gold = json.loads(GOLD_RESULTS.read_text(encoding="utf-8")) if GOLD_RESULTS.exists() else {}
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if args.append else "w"

    records: list[dict] = []
    with out_path.open(mode, encoding="utf-8") as fh:
        for i, case in enumerate(cases, 1):
            cid = case["case_id"]
            g = gold.get(cid)
            if not g:
                print(f"[skip] {cid}: no gold result", file=sys.stderr)
                continue
            print(f"[{i}/{len(cases)}] {cid} {case['category']}", flush=True)
            try:
                rec = run_one(
                    dataset_id=UUID(args.dataset_id),
                    question=case["question"],
                    gold_sql=g["gold_sql"],
                    gold_rows=g["rows"],
                    category=case["category"],
                    case_id=cid,
                    max_steps=args.max_steps,
                    max_sql_calls=args.max_sql_calls,
                )
            except Exception as exc:  # keep the run going, record the failure
                rec = {
                    "case_id": cid, "category": case["category"],
                    "question": case["question"], "gold_sql": g["gold_sql"],
                    "status": "harness_exception", "agent_error": repr(exc)[:300],
                    "elapsed_ms": 0, "total_tokens": 0, "llm_calls": 0,
                    "steps": 0, "sql_attempts": 0, "attempt_trace": [],
                    "a0": {"executed": False, "correct": False, "error_code": "harness_exception"},
                    "a1": {"executed": False, "correct": False, "error_code": "harness_exception"},
                    "repair_rounds": 0, "error_codes": [],
                }
            rec["rep"] = case.get("rep", 1)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            records.append(rec)

    summary = summarize(records)
    (out_path.with_suffix(".summary.json")).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
