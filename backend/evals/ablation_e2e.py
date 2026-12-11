"""P2: end-to-end ablation over the real HTTP API.

Configurations (minimal per-module comparison, not a full cartesian product):

  full      retrieval=full,    repair=on,  evidence=on   (current default)
  bm25      retrieval=bm25,    repair=on,  evidence=on   (does routing help?)
  norepair  retrieval=full,    repair=off, evidence=on   (does repair help?)
  noeviden  retrieval=full,    repair=on,  evidence=off  (does the gate help?)

Accuracy is judged against gold rows produced by executing reference SQL, never
against "the SQL ran". A refused or failed run counts as wrong, not excluded.

Run:
    python -m evals.ablation_e2e --configs full bm25 --limit 4
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.db import engine
from app.main import app
from app.models import AgentRun

DATA_DIR = Path(__file__).resolve().parent / "data"
OUT_DIR = Path("../data/agent_eval")
API = "/api/v1"

CONFIGS: dict[str, dict[str, Any]] = {
    "full":     {"strategy": "full", "repair": True,  "evidence": True},
    "bm25":     {"strategy": "bm25", "repair": True,  "evidence": True},
    "norepair": {"strategy": "full", "repair": False, "evidence": True},
    "noeviden": {"strategy": "full", "repair": True,  "evidence": False},
}


def _cell(v):
    if v is None:
        return None
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    return str(v).strip().lower()


def _row_multiset(rows: list[dict], cols: list[str]) -> list[tuple]:
    out = []
    for r in rows:
        vals = [_cell(r.get(c)) for c in cols]
        out.append(tuple((v is None, "" if v is None else str(v)) for v in vals))
    return sorted(out)


def rows_equal(actual: list[dict], gold: list[dict]) -> bool:
    """Compare results by VALUE and shape, not by the model's column aliases.

    Two failure modes had to be avoided here:
      * comparing tuple(values) in insertion order scored a correct 12-row JOIN
        wrong, because jsonable_encoder does not preserve gold column order;
      * comparing by gold column NAME then scored `COUNT(*) AS count` against a
        gold of `AS cnt` wrong, even though the answer is identical.
    So: the same number of rows, the same number of columns, and the multiset of
    rows matching after a positional alignment that is searched over column
    permutations for small widths. Alias differences pass; a different number
    or a different grouping still fails.
    """
    if not actual or not gold:
        return not actual and not gold
    if len(actual) != len(gold):
        return False

    acols = list(actual[0].keys())
    gcols = list(gold[0].keys())
    if len(acols) != len(gcols):
        return False
    if any(set(r.keys()) != set(acols) for r in actual):
        return False
    if any(set(r.keys()) != set(gcols) for r in gold):
        return False

    # If the names line up, align by name (most precise).
    if set(gcols).issubset(set(acols)):
        return _row_multiset(actual, gcols) == _row_multiset(gold, gcols)

    # Otherwise the model renamed columns. Align positionally: build the actual
    # value tuple in the actual column order, and try every column permutation
    # of the gold side. Renaming is not an error; a different number or a
    # different grouping still is.
    import itertools
    if len(gcols) > 4:
        return False

    def tupled(rows: list[dict], cols: list[str], by_name: bool) -> list[tuple]:
        out = []
        for r in rows:
            vals = [_cell(r.get(c)) for c in cols] if by_name \
                else [_cell(v) for v in r.values()]
            out.append(tuple((v is None, "" if v is None else str(v)) for v in vals))
        return sorted(out)

    gold_set = tupled(gold, gcols, by_name=True)
    actual_set = tupled(actual, acols, by_name=False)
    for perm in itertools.permutations(range(len(gcols))):
        reordered = sorted(tuple(sorted_row[i] for i in perm) for sorted_row in actual_set)
        if reordered == gold_set:
            return True
    return False


def login(client: TestClient) -> str:
    r = client.post(f"{API}/login/access-token", data={
        "username": os.environ["FIRST_SUPERUSER"],
        "password": os.environ["FIRST_SUPERUSER_PASSWORD"],
    })
    r.raise_for_status()
    return r.json()["access_token"]


def run_one(client: TestClient, headers: dict, case: dict, cfg: dict,
            gold: dict) -> dict:
    started = time.perf_counter()
    r = client.post(
        f"{API}/datasets/{case['dataset_id']}/agent/ask",
        json={
            "question": case["question"],
            "retrieval_strategy": cfg["strategy"],
            "enable_repair": cfg["repair"],
            "enable_evidence": cfg["evidence"],
        },
        headers=headers,
    )
    elapsed = round((time.perf_counter() - started) * 1000, 1)

    rec: dict[str, Any] = {
        "case_id": case["case_id"], "kind": case["kind"],
        "dataset": case["dataset"], "question": case["question"],
        "http_status": r.status_code, "elapsed_ms": elapsed,
    }
    if r.status_code != 200:
        rec.update(status="http_error", correct=False, tokens=0)
        return rec

    body = r.json()
    rec["status"] = body.get("status")
    rec["agent_error"] = body.get("error")

    with Session(engine) as s:
        run = s.exec(select(AgentRun).order_by(AgentRun.created_at.desc())).first()
        if run is not None:
            rec["tokens"] = run.total_tokens or 0
            rec["steps"] = len(run.traces or [])
            rec["truncated"] = False
            hist = run.query_history or []
            rec["sql_attempts"] = sum(
                1 for t in (run.traces or []) if t.get("action") == "execute_sql"
            )
            last_rows = []
            for item in reversed(hist):
                last_rows = item.get("rows") or []
                if last_rows:
                    break
            rec["rows_returned"] = len(last_rows)
            # keep the actual rows so grading can be re-run offline
            rec["rows"] = [
                {k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items()}
                for r in last_rows[:200]
            ]
            rec["correct"] = bool(body.get("status") == "success"
                                 and last_rows
                                 and rows_equal(last_rows, gold["rows"]))
        else:
            rec["tokens"] = 0
            rec["correct"] = False
    return rec


def summarize(records: list[dict]) -> dict:
    n = len(records)
    if not n:
        return {}
    toks = [r.get("tokens") or 0 for r in records]
    ms = [r.get("elapsed_ms") or 0 for r in records]

    def pct(p: float) -> float:
        v = sorted(ms)
        return round(v[min(len(v) - 1, int(p * (len(v) - 1)))], 1)

    by_kind = {}
    for kind in ("single_table", "multi_table"):
        sub = [r for r in records if r["kind"] == kind]
        if sub:
            by_kind[kind] = {
                "n": len(sub),
                "correct": sum(1 for r in sub if r["correct"]),
                "accuracy": round(sum(1 for r in sub if r["correct"]) / len(sub), 3),
            }

    return {
        "n": n,
        "accuracy": round(sum(1 for r in records if r["correct"]) / n, 3),
        "by_kind": by_kind,
        "status_counts": {
            s: sum(1 for r in records if r.get("status") == s)
            for s in {r.get("status") for r in records}
        },
        "mean_tokens": round(statistics.mean(toks), 0),
        "mean_steps": round(statistics.mean([r.get("steps") or 0 for r in records]), 2),
        "mean_sql_attempts": round(
            statistics.mean([r.get("sql_attempts") or 0 for r in records]), 2),
        "p50_ms": pct(0.50), "p95_ms": pct(0.95),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--configs", nargs="+", default=["full"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=str(OUT_DIR / "exp_e2e.jsonl"))
    args = ap.parse_args()

    cases = [json.loads(l) for l in
             (DATA_DIR / "e2e_cases.jsonl").read_text(encoding="utf-8").splitlines()
             if l.strip()]
    gold = json.loads((DATA_DIR / "e2e_gold.json").read_text(encoding="utf-8"))
    if args.limit:
        cases = cases[: args.limit]

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {login(client)}"}

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    all_records: list[dict] = []

    with out.open("w", encoding="utf-8") as fh:
        for name in args.configs:
            cfg = CONFIGS[name]
            print(f"\n=== {name} ({cfg}) ===")
            recs = []
            for i, case in enumerate(cases, 1):
                rec = run_one(client, headers, case, cfg, gold[case["case_id"]])
                rec["config"] = name
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
                recs.append(rec)
                mark = "OK " if rec["correct"] else "ERR"
                print(f"  [{i}/{len(cases)}] {case['case_id']} {mark} "
                      f"{rec.get('status')} {rec.get('tokens')}tok")
            summary = summarize(recs)
            print(f"  -> acc={summary['accuracy']:.1%} "
                  f"tokens={summary['mean_tokens']:.0f} p50={summary['p50_ms']}ms")
            all_records.extend(recs)

    summary_path = out.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(
        {c: summarize([r for r in all_records if r["config"] == c])
         for c in args.configs}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nwrote {out} and {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
