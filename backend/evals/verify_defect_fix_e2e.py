"""End-to-end check of the P0-1/P0-2 fix through the real HTTP endpoint.

For each case it runs the agent TWICE on the same question: once with the
evidence gate on (`full`) and once with it off (`noeviden`). The gate-off run is
the reference for "what the model actually answered", so the pair shows exactly
what the gate changed.

This is a DEFECT VERIFICATION on questions already known to have been blocked
in the frozen 600-run evaluation. It is not a new generalisation measurement.

Run:
    python -m evals.verify_defect_fix_e2e --rounds 1
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.db import engine
from app.main import app
from app.models import AgentRun
from evals.grader import rows_equal

API = "/api/v1"
OUT = Path("../data/agent_eval/defect_fix_e2e.json")

# Questions that were BLOCKED by the gate before the fix (from agent_run).
CASES = [
    ("X13", "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。"),
    ("X12", "哪些地区的订单总额超过 500000 元？"),
    ("X34", "各销售渠道的订单总额和订单数分别是多少？按总额从高到低。"),
    ("X47", "各商品类别的明细金额合计与平均明细金额分别是多少？"),
    ("X40", "统计每个省份的订单数、客户数和平均订单金额。"),
    ("X29", "每个客户在其所在省份内的订单总额排名是多少？列出前 5 条。"),
]


def login(client: TestClient) -> str:
    r = client.post(f"{API}/login/access-token", data={
        "username": os.environ["FIRST_SUPERUSER"],
        "password": os.environ["FIRST_SUPERUSER_PASSWORD"],
    })
    r.raise_for_status()
    return r.json()["access_token"]


def ask(client, headers, ds, question, evidence: bool) -> dict:
    t0 = time.perf_counter()
    r = client.post(
        f"{API}/datasets/{ds}/agent/ask",
        json={
            "question": question,
            "retrieval_strategy": "full",
            "enable_repair": True,
            "enable_evidence": evidence,
        },
        headers=headers,
        timeout=180,
    )
    body = r.json() if r.status_code == 200 else {}
    rec = {
        "http": r.status_code,
        "status": body.get("status"),
        "error": body.get("error_code"),
        "answer": (body.get("answer") or "")[:800],
        "verification": body.get("verification"),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "rows": [],
        "question": question,
    }
    if r.status_code == 200:
        with Session(engine) as s:
            run = s.exec(select(AgentRun).order_by(AgentRun.created_at.desc())).first()
            if run is not None:
                hist = run.query_history or []
                if hist:
                    rec["rows"] = hist[-1].get("rows") or []
    return rec


def _gold() -> dict[str, dict]:
    path = Path(__file__).resolve().parent / "data" / "extended_cases.jsonl"
    gold_path = Path(__file__).resolve().parent / "data" / "extended_gold.json"
    cases = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            c = json.loads(line)
            cases[c["case_id"]] = c
    if gold_path.exists():
        g = json.loads(gold_path.read_text(encoding="utf-8"))
        for cid, case in cases.items():
            if cid in g:
                case["gold_rows"] = g[cid].get("rows") if isinstance(g[cid], dict) else g[cid]
    return cases


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    ds = os.environ.get("DATAMIND_MULTITABLE_DATASET_ID") or \
        "c5955b55-b015-4fb9-902c-80e8d0268d5a"

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {login(client)}"}
    cases = _gold()

    out = {"dataset_id": ds, "cases": []}
    for cid, question in CASES:
        gold_rows = cases.get(cid, {}).get("gold_rows")
        gated = ask(client, headers, ds, question, evidence=True)
        open_ = ask(client, headers, ds, question, evidence=False)

        def _score(rec):
            if not gold_rows or not rec["rows"]:
                return None
            return rows_equal(rec["rows"], gold_rows)

        rec = {
            "case_id": cid, "question": question,
            "gated": gated, "ungated": open_,
            "gate_blocked": gated.get("status") != "success",
            "rows_correct_gated": _score(gated),
            "rows_correct_ungated": _score(open_),
        }
        out["cases"].append(rec)
        flag = "BLOCKED" if rec["gate_blocked"] else "passed "
        print(f"  {cid:<5} {flag} gated={gated['status']:<8} "
              f"rows_ok={rec['rows_correct_gated']} "
              f"(ungated rows_ok={rec['rows_correct_ungated']})")

    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    blocked = sum(1 for c in out["cases"] if c["gate_blocked"])
    print(f"\nblocked {blocked}/{len(out['cases'])} "
          f"(before the fix all {len(out['cases'])} were blocked)")
    print(f"written: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
