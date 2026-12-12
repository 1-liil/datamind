"""Run the extended ablation: 4 configs x 3 rounds over the frozen case set.

Every run goes through the real HTTP endpoint. Results are appended to a
per-round file under `_archive/`, and the script REFUSES to overwrite an
existing file, so a bad run cannot silently destroy a good one.

Run:
    python -m evals.run_extended --configs full --rounds 1     # smoke
    python -m evals.run_extended --configs full bm25 norepair noeviden --rounds 3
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
from evals.grader import rows_equal

DATA_DIR = Path(__file__).resolve().parent / "data"
ARCHIVE = Path("../data/agent_eval/_archive")
API = "/api/v1"

CONFIGS: dict[str, dict[str, Any]] = {
    "full":     {"strategy": "full", "repair": True,  "evidence": True},
    "bm25":     {"strategy": "bm25", "repair": True,  "evidence": True},
    "norepair": {"strategy": "full", "repair": False, "evidence": True},
    "noeviden": {"strategy": "full", "repair": True,  "evidence": False},
}


def login(client: TestClient) -> str:
    r = client.post(f"{API}/login/access-token", data={
        "username": os.environ["FIRST_SUPERUSER"],
        "password": os.environ["FIRST_SUPERUSER_PASSWORD"],
    })
    r.raise_for_status()
    return r.json()["access_token"]


def run_one(client, headers, case, cfg, gold) -> dict:
    started = time.perf_counter()
    r = client.post(
        f"{API}/datasets/{case['dataset_id']}/agent/ask",
        json={"question": case["question"], **{
            "retrieval_strategy": cfg["strategy"],
            "enable_repair": cfg["repair"],
            "enable_evidence": cfg["evidence"],
        }},
        headers=headers,
    )
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    rec: dict[str, Any] = {
        "case_id": case["case_id"], "capability": case.get("capability"),
        "split": case.get("split"), "question": case["question"],
        "http_status": r.status_code, "elapsed_ms": elapsed,
    }
    if r.status_code != 200:
        rec.update(status="http_error", correct=False, tokens=0,
                   sql_attempts=0, steps=0, rows=[])
        return rec

    body = r.json()
    rec["status"] = body.get("status")
    rec["agent_error"] = body.get("error")

    with Session(engine) as s:
        run = s.exec(select(AgentRun).order_by(AgentRun.created_at.desc())).first()
        if run is None:
            rec.update(correct=False, tokens=0, sql_attempts=0, steps=0, rows=[])
            return rec
        rec["tokens"] = run.total_tokens or 0
        rec["prompt_tokens"] = run.prompt_tokens or 0
        rec["completion_tokens"] = run.completion_tokens or 0
        rec["steps"] = len(run.traces or [])
        rec["sql_attempts"] = sum(
            1 for t in (run.traces or []) if t.get("action") == "execute_sql")
        rec["llm_calls"] = sum(
            1 for t in (run.traces or []) if t.get("planner_duration_ms") is not None)
        hist = run.query_history or []
        rows = []
        for item in reversed(hist):
            rows = item.get("rows") or []
            if rows:
                break
        rec["rows_returned"] = len(rows)
        rec["rows"] = [
            {k: (float(v) if isinstance(v, Decimal) else v) for k, v in r0.items()}
            for r0 in rows[:200]
        ]
        rec["correct"] = bool(body.get("status") == "success" and rows
                              and rows_equal(rec["rows"], gold[case["case_id"]]["rows"]))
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

    by_cap: dict[str, dict] = {}
    for cap in {r.get("capability") for r in records}:
        sub = [r for r in records if r.get("capability") == cap]
        by_cap[cap] = {"n": len(sub),
                       "accuracy": round(sum(1 for r in sub if r["correct"]) / len(sub), 3)}

    return {
        "n": n,
        "accuracy": round(sum(1 for r in records if r["correct"]) / n, 3),
        "by_capability": by_cap,
        "sql_success_rate": round(
            sum(1 for r in records if (r.get("rows_returned") or 0) > 0) / n, 3),
        "status_counts": {s: sum(1 for r in records if r.get("status") == s)
                          for s in {r.get("status") for r in records}},
        "mean_tokens": round(statistics.mean(toks), 0),
        "mean_prompt_tokens": round(statistics.mean(
            [r.get("prompt_tokens") or 0 for r in records]), 0),
        "mean_completion_tokens": round(statistics.mean(
            [r.get("completion_tokens") or 0 for r in records]), 0),
        "mean_steps": round(statistics.mean([r.get("steps") or 0 for r in records]), 2),
        "mean_llm_calls": round(statistics.mean(
            [r.get("llm_calls") or 0 for r in records]), 2),
        "mean_sql_attempts": round(statistics.mean(
            [r.get("sql_attempts") or 0 for r in records]), 2),
        "p50_ms": pct(0.50), "p95_ms": pct(0.95),
        "cost_usd_est": round(sum(toks) / 1e6 * 0.28, 4),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--configs", nargs="+", default=["full"])
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--splits", nargs="+", default=["dev", "frozen"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--tag", default="ext")
    args = ap.parse_args()

    cases = [json.loads(l) for l in
             (DATA_DIR / "extended_cases.jsonl").read_text(encoding="utf-8").splitlines()
             if l.strip()]
    cases = [c for c in cases if c["split"] in args.splits]
    if args.limit:
        cases = cases[: args.limit]
    gold = json.loads((DATA_DIR / "extended_gold.json").read_text(encoding="utf-8"))

    ARCHIVE.mkdir(parents=True, exist_ok=True)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {login(client)}"}

    for rnd in range(1, args.rounds + 1):
        for name in args.configs:
            out = ARCHIVE / f"{args.tag}_{name}_r{rnd}.jsonl"
            if out.exists():
                print(f"REFUSING to overwrite {out}")
                return 3
            cfg = CONFIGS[name]
            print(f"\n=== {name} round {rnd} ({len(cases)} cases) ===")
            recs = []
            with out.open("w", encoding="utf-8") as fh:
                for i, case in enumerate(cases, 1):
                    rec = run_one(client, headers, case, cfg, gold)
                    rec.update(config=name, round=rnd)
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fh.flush()
                    recs.append(rec)
                    if i % 10 == 0 or i == len(cases):
                        acc = sum(1 for r in recs if r["correct"]) / len(recs)
                        print(f"  [{i}/{len(cases)}] running acc={acc:.1%}")
            s = summarize(recs)
            (out.with_suffix(".summary.json")).write_text(
                json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  -> acc={s['accuracy']:.1%} tok={s['mean_tokens']:.0f} "
                  f"p50={s['p50_ms']}ms p95={s['p95_ms']}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
