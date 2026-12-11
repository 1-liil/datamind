"""Experiment B: does the evidence gate make the report's numbers correct?

The gate is `report_validator.validate_and_render_sales_report` (plus the
country variant). Phase-1 audit established what it actually is: it does NOT
inspect LLM prose. It either (a) refuses to finish until reconciled evidence
exists, or (b) renders the numeric report itself from SQL results.

So the honest comparison is not "verify vs not verify" but:

  B0  gate disabled  -> the LLM's own prose is the answer
  B1  gate enabled   -> the same SQL history, report rendered from evidence

Both arms see the SAME SQL history, so any difference is caused by the gate
alone, not by different retrieval or sampling.

Scoring is deterministic: extract every number that carries a unit (元 / % ) from
the answer and check it against values computed from the SQL results. We also
check the necessary-fact coverage (do the required figures appear at all?), so
that "answer nothing" cannot score well.

Usage:
    python -m evals.ablation_report_evidence --dataset-id <uuid>
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlmodel import Session


from app.agent.orchestrator import AgentHarness
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools
from app.core.db import engine
from app.models import Dataset, User

DATA_DIR = Path(__file__).resolve().parent / "data"
OUT_DIR = Path("../docs/final/agent_eval")

# Reports often quote amounts without any unit ("由 5,675,256.10 下降至 ..."),
# so the unit suffix cannot be required. Numbers with >= 3 integer digits, or
# with a decimal point, are treated as amount candidates; that excludes ordinary
# counts like "8 条记录" while keeping 1,399,100.91 and 16.2.
MONEY = re.compile(r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)(?![\d%])")
PCT = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")


def numbers(text: str) -> tuple[list[Decimal], list[Decimal]]:
    """Return (money values, percent values) found in the text."""
    def dec(raw: str) -> Decimal | None:
        try:
            return Decimal(raw.replace(",", ""))
        except Exception:
            return None
    pct_spans = {m.start() for m in PCT.finditer(text)}
    pctv = [d for m in PCT.findall(text) if (d := dec(m)) is not None]

    money: list[Decimal] = []
    for m in MONEY.finditer(text):
        raw = m.group(1)
        # "74.42 万元" means 744,200; scale by the unit that follows the number
        window = text[m.end(): m.end() + 4]
        scale = Decimal(10000) if "万" in window else (
            Decimal(100000000) if "亿" in window else Decimal(1))
        # skip the numeric part of a percentage
        if any(abs(m.start() - sp) <= 12 for sp in pct_spans):
            continue
        d = dec(raw)
        if d is None:
            continue
        digits = raw.replace(",", "").lstrip("-").split(".")[0]
        if len(digits) < 3 and "." not in raw:
            continue          # counts, not amounts
        # a bare 4-digit year is a date, never an amount
        if "." not in raw and "," not in raw and len(digits) == 4 and 1900 <= abs(d) <= 2100:
            continue
        if scale != 1 and abs(d) >= 1000:
            continue          # already in yuan; a 万元 unit would not accompany it
        money.append(d * scale)
    return money, pctv


def close(a: Decimal, b: Decimal, tol: Decimal = Decimal("0.05")) -> bool:
    return abs(a - b) <= tol


# ---------------------------------------------------------------------------
# run one arm
# ---------------------------------------------------------------------------
def run_arm(*, dataset_id: UUID, question: str, disable_gate: bool) -> dict[str, Any]:
    with Session(engine) as session:
        ds = session.get(Dataset, dataset_id)
        owner = session.get(User, ds.owner_id)
        tools = DatasetAgentTools(dataset_id=ds.id, session=session, current_user=owner)

        planner = DeepSeekPlanner(f"ds_{ds.id.hex}")
        harness = AgentHarness(planner=planner, schema_tool=tools.get_schema,
                              sql_tool=tools.execute_sql, max_steps=10, max_sql_calls=6)

        # The orchestrator binds the gate by name at import time, so the patch
        # must target the orchestrator module, not report_validator.
        from app.agent import orchestrator as orch
        from app.agent.report_validator import ReportDecision

        original = orch.validate_and_render_sales_report
        if disable_gate:
            def bypass(question, query_history):
                return ReportDecision(applicable=False, ok=True)
            orch.validate_and_render_sales_report = bypass
        try:
            run = harness.run(question)
        finally:
            if disable_gate:
                orch.validate_and_render_sales_report = original

    return {
        "status": run.status,
        "answer": run.answer or "",
        "error": run.error,
        "tokens": sum(t.total_tokens or 0 for t in run.state.traces),
        "steps": len(run.state.traces),
        "query_history": run.state.query_history,
    }


# ---------------------------------------------------------------------------
# deterministic scoring against SQL-derived facts
# ---------------------------------------------------------------------------
def build_facts(query_history: list[dict]) -> dict[str, Any]:
    """Compute every figure a correct report may legitimately contain.

    A two-month report quotes more than three totals: it also quotes each
    dimension group's two monthly values, its delta, its growth rate and its
    contribution. Scoring only the three totals marked every *correct* group
    figure as "unsupported" (that bug made B1 look worse than B0). So we build
    the full allow-list from the same reconciled evidence the gate uses, and a
    number is supported if it matches ANY of these.
    """
    monthly: dict[str, Decimal] = {}
    dimension_rows: dict[str, dict[str, dict[str, Decimal]]] = {}
    dims = ("region", "category", "channel")

    for item in query_history:
        rows = item.get("rows") or []
        sql = (item.get("sql") or "").lower()
        if "sum" not in sql:
            continue
        for row in rows:
            m = row.get("month")
            if not isinstance(m, str) or not re.fullmatch(r"\d{4}-\d{2}", m):
                continue
            present = [d for d in dims if d in row]
            for key in ("total_sales", "sales", "total"):
                if key in row and row[key] is not None:
                    try:
                        val = Decimal(str(row[key]))
                    except Exception:
                        continue
                    if not present:
                        monthly.setdefault(m, val)
                    elif len(present) == 1:
                        label = str(row[present[0]])
                        dimension_rows.setdefault(present[0], {}) \
                            .setdefault(label, {})[m] = val

    # A correct report need not run a separate "total" query: the monthly
    # totals can be reconstructed by summing any dimension's groups. Without
    # this, questions phrased as "compare months BY region" produced no facts
    # and every answer scored 0 coverage (a scorer bug, not a finding).
    if len(monthly) != 2:
        for dim, groups in dimension_rows.items():
            per_month: dict[str, Decimal] = {}
            for label, vals in groups.items():
                for m, v in vals.items():
                    per_month[m] = per_month.get(m, Decimal(0)) + v
            if len(per_month) == 2:
                monthly = per_month
                break

    if len(monthly) != 2:
        return {}
    months = sorted(monthly)
    a, b = monthly[months[0]], monthly[months[1]]
    change = b - a
    pct = (change / a * 100) if a else None
    net_decline = (a - b) if a > b else None

    allowed: list[Decimal] = [a, b, abs(change), a - b]
    if pct is not None:
        allowed.append(abs(pct))

    for dim, groups in dimension_rows.items():
        for label, vals in groups.items():
            if months[0] not in vals or months[1] not in vals:
                continue
            prev, curr = vals[months[0]], vals[months[1]]
            delta = curr - prev
            allowed.extend([prev, curr, abs(delta)])
            if prev:
                allowed.append(abs(delta / prev * 100))
            if net_decline:
                allowed.append(abs(-delta / net_decline * 100))

    return {
        "months": months,
        "prev": a, "curr": b,
        "change": change,
        "change_abs": abs(change),
        "pct": pct,
        "allowed_values": allowed,
        "n_groups": sum(len(g) for g in dimension_rows.values()),
    }


def score(answer: str, facts: dict[str, Any], has_evidence: bool) -> dict[str, Any]:
    """Score one report. All checks are deterministic."""
    money, pcts = numbers(answer)
    allowed = facts.get("allowed_values", []) if facts else []

    def supported(v: Decimal) -> bool:
        # 0.06 relative tolerance so "16.2%" matches 16.31%; an absolute floor
        # lets small rounded amounts through without hiding a 6000 error.
        # Magnitude is compared, because a report may write "-879,223.15" for a
        # decline while the allow-list records the size of that decline.
        v = abs(v)
        for a in (abs(x) for x in allowed):
            if a == 0:
                if abs(v) <= Decimal("1"):
                    return True
                continue
            if abs(v - a) / abs(a) <= Decimal("0.006"):
                return True
            if abs(v - a) <= Decimal("1"):
                return True
        return False

    # "万元" figures are quoted in units of 10k, so also accept v*10000
    def supported_money(v: Decimal) -> bool:
        return supported(v) or supported(v * 10000)

    ok_money = [v for v in money if supported_money(v)]
    ok_pct = [v for v in pcts if supported(v)]

    # necessary facts: the two monthly totals and the change must all appear
    if facts:
        need = [facts["prev"], facts["curr"], facts["change_abs"]]
        covered = sum(1 for n in need if any(supported(v) or supported(v * 10000)
                                            for v in money))
        required = 3
    else:
        covered, required = 0, 0
    coverage = (covered / required) if required else 0.0

    unsupported = (len(money) - len(ok_money)) + (len(pcts) - len(ok_pct))
    total_claims = len(money) + len(pcts)

    return {
        "n_numbers": total_claims,
        "necessary_fact_coverage": round(min(1.0, coverage), 3),
        "unsupported_number_count": unsupported,
        "unsupported_rate": round(unsupported / total_claims, 3) if total_claims else 0.0,
        "answer_present": bool(answer.strip()),
        "answer_len": len(answer),
        "report_correct": bool(facts) and coverage >= 1.0 and unsupported <= 2,
        # an empty answer is explicitly not a success
        "complete": bool(answer.strip()) and coverage >= 0.5,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-id", required=True)
    ap.add_argument("--out", default=str(OUT_DIR / "exp_b_report_gate.jsonl"))
    args = ap.parse_args()

    cases = [json.loads(l) for l in
             (DATA_DIR / "agent_eval_cases.jsonl").read_text(encoding="utf-8-sig").splitlines()
             if l.strip()]
    # the gate only fires for the two-month multi-dimension question
    targets = [c for c in cases if c["case_id"] in {"S05", "S06", "S07", "S10"}]

    records = []
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for case in targets:
            for arm, disable in (("B0_no_gate", True), ("B1_gate", False)):
                print(f"[{case['case_id']}] {arm}", flush=True)
                try:
                    r = run_arm(dataset_id=UUID(args.dataset_id),
                                question=case["question"], disable_gate=disable)
                except Exception as exc:
                    r = {"status": "harness_exception", "answer": "",
                         "error": repr(exc)[:200], "tokens": 0, "steps": 0,
                         "query_history": []}
                facts = build_facts(r["query_history"])
                rec = {
                    "case_id": case["case_id"], "arm": arm,
                    "question": case["question"],
                    "status": r["status"], "error": r["error"],
                    "tokens": r["tokens"], "steps": r["steps"],
                    "facts": {k: ([str(x) for x in v] if isinstance(v, list) else str(v))
                              for k, v in facts.items()} if facts else None,
                    # keep the evidence so the report can be re-scored offline
                    "query_history": [
                        {"sql": (q.get("sql") or "")[:600],
                         "row_count": q.get("row_count"),
                         "rows": (q.get("rows") or [])[:100]}
                        for q in r["query_history"]
                    ],
                    "score": score(r["answer"], facts, bool(facts)),
                    "answer": r["answer"][:2000],
                }
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
                records.append(rec)

    out2 = out.with_suffix(".summary.json")
    summary: dict[str, Any] = {}
    for arm in ("B0_no_gate", "B1_gate"):
        rs = [r for r in records if r["arm"] == arm]
        if not rs:
            continue
        summary[arm] = {
            "n": len(rs),
            "report_correct_rate": round(statistics.mean([r["score"]["report_correct"] for r in rs]), 3),
            "necessary_fact_coverage": round(statistics.mean([r["score"]["necessary_fact_coverage"] for r in rs]), 3),
            "unsupported_rate": round(statistics.mean([r["score"]["unsupported_rate"] for r in rs]), 3),
            "answer_complete_rate": round(statistics.mean([r["score"]["complete"] for r in rs]), 3),
            "mean_tokens": round(statistics.mean([r["tokens"] for r in rs]), 0),
        }
    out2.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
