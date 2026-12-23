"""V1.3 Post-Fix Evidence Gate Verification over real HTTP API.

Re-evaluates the 50 frozen extended cases (read-only) with `full` (post-fix
evidence gate) vs `noeviden` (evidence gate disabled), writing results to
`docs/final/v13_eval/postfix_evidence_v13.json` without modifying any frozen
V1.2 artifacts.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from evals.grader import rows_equal

BASE_URL = os.environ.get("DATAMIND_API_BASE", "http://127.0.0.1:8000/api/v1")
FREEZE_DIR = Path("../docs/final/eval_freeze")
OUT_DIR = Path("../docs/final/v13_eval")


def login() -> str:
    r = httpx.post(
        f"{BASE_URL}/login/access-token",
        data={
            "username": os.environ.get("FIRST_SUPERUSER", "admin@example.com"),
            "password": os.environ.get("EVAL_USER_PASSWORD", "changethis"),
        },
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items()}
        for r in rows
    ]


def _extract_rows(body: dict[str, Any]) -> list[dict[str, Any]]:
    hist = body.get("query_history") or []
    for item in reversed(hist):
        rows = item.get("rows") or []
        if rows:
            return _normalize_rows(rows)
    qr = body.get("query_result") or {}
    return _normalize_rows(qr.get("rows") or [])


def run_case(
    headers: dict[str, str],
    case: dict[str, Any],
    gold_rows: list[dict[str, Any]],
    *,
    enable_evidence: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    with httpx.Client() as client:
        r = client.post(
            f"{BASE_URL}/datasets/{case['dataset_id']}/agent/ask",
            json={
                "question": case["question"],
                "retrieval_strategy": "full",
                "enable_repair": True,
                "enable_evidence": enable_evidence,
            },
            headers=headers,
            timeout=90,
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if r.status_code != 200:
        return {
            "case_id": case["case_id"],
            "capability": case["capability"],
            "split": case["split"],
            "status": f"http_{r.status_code}",
            "error": f"http_{r.status_code}",
            "sql_correct": False,
            "correct": False,
            "elapsed_ms": elapsed_ms,
            "tokens": 0,
        }
    body = r.json()
    rows = _extract_rows(body)
    sql_ok = bool(rows and rows_equal(rows, gold_rows))
    final_ok = bool(body.get("status") == "success" and sql_ok)
    return {
        "case_id": case["case_id"],
        "capability": case["capability"],
        "split": case["split"],
        "status": body.get("status"),
        "error": body.get("error"),
        "sql_correct": sql_ok,
        "correct": final_ok,
        "elapsed_ms": body.get("elapsed_ms", elapsed_ms),
        "tokens": (body.get("budget") or {}).get("total_tokens", 0),
        "cost_usd": (body.get("budget") or {}).get("estimated_cost_usd", 0.0),
    }


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    passed = sum(1 for r in records if r["correct"])
    sql_ok = sum(1 for r in records if r["sql_correct"])
    run_ok = sum(1 for r in records if r["status"] == "success")
    unverified = sum(1 for r in records if r.get("error") == "unverified_numbers")
    toks = [r["tokens"] for r in records if r["tokens"]]
    ms = sorted(r["elapsed_ms"] for r in records if r["elapsed_ms"])
    cost = sum(r.get("cost_usd", 0.0) for r in records)

    by_cap: dict[str, dict[str, Any]] = {}
    for cap in sorted({r["capability"] for r in records}):
        sub = [r for r in records if r["capability"] == cap]
        by_cap[cap] = {
            "n": len(sub),
            "correct": sum(1 for r in sub if r["correct"]),
            "accuracy": round(sum(1 for r in sub if r["correct"]) / len(sub), 4),
        }

    return {
        "n": n,
        "correct": passed,
        "accuracy": round(passed / n, 4),
        "sql_accuracy": round(sql_ok / n, 4),
        "run_success_rate": round(run_ok / n, 4),
        "unverified_numbers_count": unverified,
        "avg_tokens": round(statistics.mean(toks), 1) if toks else 0,
        "p50_ms": round(ms[len(ms) // 2], 1) if ms else 0,
        "p95_ms": round(ms[min(len(ms) - 1, int(0.95 * (len(ms) - 1)))], 1) if ms else 0,
        "estimated_cost_usd": round(cost, 4),
        "by_capability": by_cap,
    }


def main() -> None:
    cases = [
        json.loads(line)
        for line in (FREEZE_DIR / "extended_cases.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    gold_raw = json.loads((FREEZE_DIR / "extended_gold.json").read_text(encoding="utf-8"))
    gold = {cid: entry["rows"] for cid, entry in gold_raw.items()}

    token = login()
    headers = {"Authorization": f"Bearer {token}"}

    all_records: dict[str, list[dict[str, Any]]] = {}
    for cfg_name, enable_ev in [("full_postfix", True), ("noeviden", False)]:
        print(f"\n=== Running {cfg_name} (n={len(cases)}) ===", flush=True)
        recs: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = {
                pool.submit(run_case, headers, c, gold[c["case_id"]], enable_evidence=enable_ev): c["case_id"]
                for c in cases
            }
            done = 0
            for fut in as_completed(futs):
                rec = fut.result()
                recs.append(rec)
                done += 1
                if done % 10 == 0 or done == len(cases):
                    acc = sum(1 for r in recs if r["correct"]) / len(recs) * 100
                    unv = sum(1 for r in recs if r.get("error") == "unverified_numbers")
                    print(
                        f"  [{cfg_name}] {done}/{len(cases)} | acc={acc:.1f}% | unverified={unv}",
                        flush=True,
                    )
        recs.sort(key=lambda r: r["case_id"])
        all_records[cfg_name] = recs

    summary = {
        "note": "Post-fix V1.3 verification over the 50 frozen extended cases (1 round each). Original V1.2 frozen files untouched.",
        "v12_frozen_baseline_3round_mean": {
            "full_pre_fix_accuracy": 0.507,
            "full_pre_fix_run_success_rate": 0.707,
            "full_pre_fix_unverified_per_50": 13.7,
            "noeviden_accuracy": 0.693,
            "noeviden_run_success_rate": 0.973,
        },
        "full_postfix": summarize(all_records["full_postfix"]),
        "noeviden": summarize(all_records["noeviden"]),
        "records": all_records,
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUT_DIR / "postfix_evidence_v13.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== POST-FIX EVIDENCE SUMMARY ===")
    print(
        json.dumps(
            {
                "full_postfix": summary["full_postfix"],
                "noeviden": summary["noeviden"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"Saved -> {out_path.resolve()}")


if __name__ == "__main__":
    main()
