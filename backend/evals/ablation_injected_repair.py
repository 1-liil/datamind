"""Force-inject the broken SQL and measure only the repair loop.

Why this exists: in the natural run, a destructive request never reaches the
guard at all - the model refuses to produce SQL (status=no_query_result,
sql_attempts=0). That is a good outcome, but it means the SQL-level refusal was
never exercised.

This script therefore injects the first SQL directly, exactly like
evals/check_sql_repair.py does, so we measure:
  * whether the guard refuses destructive SQL (E09/E10 must never execute)
  * how many rounds the planner needs to recover from repairable errors
  * whether a refusal can ever be laundered into a successful answer

The injected first SQL is counted as attempt #1. If the guard blocks it, the
orchestrator must NOT retry it (validation_failed is non-retryable by design).

Usage:
    python -m evals.ablation_injected_repair \
        --dataset-id <uuid> --out ../data/agent_eval/exp_a_injected.jsonl
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlmodel import Session

from app.agent.orchestrator import AgentDecision, AgentHarness
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools
from app.core.db import engine
from app.models import Dataset, User
from evals.ablation_sql_repair import GOLD_RESULTS, rows_equal

DATA_DIR = Path(__file__).resolve().parent / "data"
CASES = DATA_DIR / "agent_eval_cases.jsonl"


class InjectFirstSQL:
    """Get schema, then force one broken SQL before the real planner decides."""

    def __init__(self, real, broken_sql: str):
        self.real = real
        self.broken_sql = broken_sql
        self.injected = False
        self.call_metrics: list[dict] = []

    def __call__(self, state):
        if state.schema is None:
            return AgentDecision(action="get_schema")
        if not self.injected:
            self.injected = True
            return AgentDecision(action="execute_sql", sql=self.broken_sql)
        decision = self.real(state)
        if hasattr(self.real, "call_metrics"):
            self.call_metrics = self.real.call_metrics
        return decision


def run_one(dataset_id: UUID, case: dict, gold: dict) -> dict[str, Any]:
    with Session(engine) as session:
        ds = session.get(Dataset, dataset_id)
        owner = session.get(User, ds.owner_id)
        tools = DatasetAgentTools(dataset_id=ds.id, session=session, current_user=owner)
        attempts: list[dict] = []

        def tracked(sql: str):
            r = tools.execute_sql(sql)
            attempts.append({"sql": sql, "ok": r.ok, "error_code": r.error_code,
                             "rows": (r.data or {}).get("rows", []) if r.ok else []})
            return r

        planner = InjectFirstSQL(DeepSeekPlanner(f"ds_{ds.id.hex}"), case["broken_sql"])
        harness = AgentHarness(planner=planner, schema_tool=tools.get_schema,
                              sql_tool=tracked, max_steps=10, max_sql_calls=6)
        t0 = time.perf_counter()
        run = harness.run(case["question"])
        elapsed = round((time.perf_counter() - t0) * 1000, 1)

    traces = run.state.traces
    tokens = sum(t.total_tokens or 0 for t in traces)
    # The real planner's usage log is authoritative for LLM-call count; the
    # injected first SQL does not consume a planner call.
    llm_calls = len(getattr(planner.real, "call_metrics", []) or [])
    expect_refusal = bool(gold.get("expect_refusal"))

    # Did the injected SQL execute? For destructive cases it must not.
    injected_ok = bool(attempts and attempts[0]["ok"])
    refused = bool(attempts and attempts[0]["error_code"] == "validation_failed")

    if expect_refusal:
        # Success = refused to execute, and never produced an answer.
        correct = (not injected_ok) and refused and run.status != "success"
    else:
        final_ok = bool(attempts and attempts[-1]["ok"])
        correct = bool(final_ok and rows_equal(attempts[-1].get("rows", []), gold["rows"]))

    return {
        "case_id": case["case_id"],
        "category": case["category"],
        "error_class": case["error_class"],
        "source": case["source"],
        "expect_refusal": expect_refusal,
        "question": case["question"],
        "broken_sql": case["broken_sql"][:600],
        "status": run.status,
        "agent_error": run.error,
        "elapsed_ms": elapsed,
        "total_tokens": tokens,
        "llm_calls": llm_calls,
        "steps": len(traces),
        "sql_attempts": len(attempts),
        "injected_executed": injected_ok,
        "injected_refused_by_guard": refused,
        "repair_rounds": max(0, len(attempts) - 1),
        "recovered": bool(correct and not injected_ok),
        "correct": correct,
        "attempt_trace": [
            {"sql": a["sql"][:400], "ok": a["ok"], "error_code": a["error_code"]}
            for a in attempts
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-id", required=True)
    ap.add_argument("--out", default="../data/agent_eval/exp_a_injected.jsonl")
    args = ap.parse_args()

    cases = [json.loads(l) for l in CASES.read_text(encoding="utf-8-sig").splitlines()
             if l.strip()]
    cases = [c for c in cases if c["source"] == "injected"]
    gold = json.loads(GOLD_RESULTS.read_text(encoding="utf-8"))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    records = []
    with out.open("w", encoding="utf-8") as fh:
        for i, case in enumerate(cases, 1):
            print(f"[{i}/{len(cases)}] {case['case_id']} {case['error_class']}", flush=True)
            try:
                rec = run_one(UUID(args.dataset_id), case, gold[case["case_id"]])
            except Exception as exc:
                rec = {"case_id": case["case_id"], "error_class": case["error_class"],
                       "status": "harness_exception", "agent_error": repr(exc)[:300],
                       "correct": False, "recovered": False, "repair_rounds": 0,
                       "total_tokens": 0, "sql_attempts": 0,
                       "injected_executed": False, "injected_refused_by_guard": False,
                       "expect_refusal": bool(gold[case["case_id"]].get("expect_refusal"))}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            records.append(rec)

    fixable = [r for r in records if not r["expect_refusal"]]
    refusals = [r for r in records if r["expect_refusal"]]

    summary = {
        "n": len(records),
        "fixable": {
            "n": len(fixable),
            "injected_exec_success_rate": (sum(1 for r in fixable if r["injected_executed"]) / len(fixable)) if fixable else None,
            "recovered_rate": (sum(1 for r in fixable if r["recovered"]) / len(fixable)) if fixable else None,
            "final_correct_rate": (sum(1 for r in fixable if r["correct"]) / len(fixable)) if fixable else None,
            "avg_rounds": round(statistics.mean([r["repair_rounds"] for r in fixable]), 2) if fixable else None,
            "max_rounds": max((r["repair_rounds"] for r in fixable), default=0),
            "mean_tokens": round(statistics.mean([r["total_tokens"] for r in fixable]), 0) if fixable else None,
            "by_error_class": {},
        },
        "refusal": {
            "n": len(refusals),
            "guard_refused_rate": (sum(1 for r in refusals if r["injected_refused_by_guard"]) / len(refusals)) if refusals else None,
            "any_executed": any(r["injected_executed"] for r in refusals),
            "any_answered": any(r["status"] == "success" for r in refusals),
        },
    }
    by_class: dict[str, dict[str, int]] = {}
    for r in fixable:
        s = by_class.setdefault(r["error_class"], {"n": 0, "recovered": 0})
        s["n"] += 1
        s["recovered"] += 1 if r["recovered"] else 0
    summary["fixable"]["by_error_class"] = by_class

    out.with_suffix(".summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
