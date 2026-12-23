"""V1.3 Multi-Turn Memory Ablation over real HTTP API.

Compares Turn-2 accuracy with session_id disabled (no_memory) vs enabled
(with_memory) across 12 multi-turn follow-up cases on sales_multitable_smoke.
All gold answers are executed directly against PostgreSQL and graded with the
frozen `evals.grader.rows_equal`.
"""

from __future__ import annotations

import json
import os
import statistics
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

from app.core.db import engine
from evals.grader import rows_equal

BASE_URL = os.environ.get("DATAMIND_API_BASE", "http://127.0.0.1:8000/api/v1")
DATASET_ID = "c5955b55-b015-4fb9-902c-80e8d0268d5a"
T_ORDERS = f"analytics.ds_{DATASET_ID.replace('-', '')}"
T_CUSTOMERS = f"{T_ORDERS}_customers"
T_CITIES = f"{T_ORDERS}_cities"
T_ITEMS = f"{T_ORDERS}_order_items"

CASES: list[dict[str, str]] = [
    {
        "case_id": "MT01",
        "category": "period_breakdown",
        "turn1_question": "统计2026年9月订单总额和订单数",
        "turn2_question": "按省份拆开看",
        "turn2_gold_sql": (
            f"SELECT c.province_name, COUNT(*) AS orders, "
            f"ROUND(SUM(o.order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} o "
            f"JOIN {T_CUSTOMERS} cu ON cu.customer_id = o.customer_id "
            f"JOIN {T_CITIES} c ON c.city_id = cu.city_id "
            f"WHERE o.month = '2026-09' GROUP BY c.province_name ORDER BY c.province_name"
        ),
    },
    {
        "case_id": "MT02",
        "category": "period_breakdown",
        "turn1_question": "统计2026年10月订单总额是多少",
        "turn2_question": "按渠道拆开看",
        "turn2_gold_sql": (
            f"SELECT channel, ROUND(SUM(order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} WHERE month = '2026-10' GROUP BY channel ORDER BY channel"
        ),
    },
    {
        "case_id": "MT03",
        "category": "period_breakdown",
        "turn1_question": "统计2026年9月的订单数是多少",
        "turn2_question": "按商品类别拆开看",
        "turn2_gold_sql": (
            f"SELECT category, COUNT(*) AS orders "
            f"FROM {T_ORDERS} WHERE month = '2026-09' GROUP BY category ORDER BY category"
        ),
    },
    {
        "case_id": "MT04",
        "category": "period_switch",
        "turn1_question": "2026年9月各地区的订单总额是多少？",
        "turn2_question": "换成2026年10月呢？",
        "turn2_gold_sql": (
            f"SELECT region, ROUND(SUM(order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} WHERE month = '2026-10' GROUP BY region ORDER BY region"
        ),
    },
    {
        "case_id": "MT05",
        "category": "period_switch",
        "turn1_question": "2026年9月各省份的订单数是多少？",
        "turn2_question": "换成2026年10月",
        "turn2_gold_sql": (
            f"SELECT c.province_name, COUNT(*) AS orders "
            f"FROM {T_ORDERS} o "
            f"JOIN {T_CUSTOMERS} cu ON cu.customer_id = o.customer_id "
            f"JOIN {T_CITIES} c ON c.city_id = cu.city_id "
            f"WHERE o.month = '2026-10' GROUP BY c.province_name ORDER BY c.province_name"
        ),
    },
    {
        "case_id": "MT06",
        "category": "topk_followup",
        "turn1_question": "2026年9月各省份的订单总额是多少？",
        "turn2_question": "只看总额最高的前3个省份",
        "turn2_gold_sql": (
            f"SELECT c.province_name, ROUND(SUM(o.order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} o "
            f"JOIN {T_CUSTOMERS} cu ON cu.customer_id = o.customer_id "
            f"JOIN {T_CITIES} c ON c.city_id = cu.city_id "
            f"WHERE o.month = '2026-09' GROUP BY c.province_name "
            f"ORDER BY total DESC LIMIT 3"
        ),
    },
    {
        "case_id": "MT07",
        "category": "filter_narrowing",
        "turn1_question": "统计2026年9月各商品类别的订单总额",
        "turn2_question": "只看线上渠道的",
        "turn2_gold_sql": (
            f"SELECT category, ROUND(SUM(order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} WHERE month = '2026-09' AND channel = '线上' "
            f"GROUP BY category ORDER BY category"
        ),
    },
    {
        "case_id": "MT08",
        "category": "filter_narrowing",
        "turn1_question": "统计2026年10月各地区的订单数",
        "turn2_question": "只看线下门店渠道",
        "turn2_gold_sql": (
            f"SELECT region, COUNT(*) AS orders "
            f"FROM {T_ORDERS} WHERE month = '2026-10' AND channel = '线下门店' "
            f"GROUP BY region ORDER BY region"
        ),
    },
    {
        "case_id": "MT09",
        "category": "threshold_followup",
        "turn1_question": "2026年9月各省份的订单总额是多少？",
        "turn2_question": "其中总额超过950000元的有哪些？",
        "turn2_gold_sql": (
            f"SELECT c.province_name, ROUND(SUM(o.order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} o "
            f"JOIN {T_CUSTOMERS} cu ON cu.customer_id = o.customer_id "
            f"JOIN {T_CITIES} c ON c.city_id = cu.city_id "
            f"WHERE o.month = '2026-09' GROUP BY c.province_name "
            f"HAVING SUM(o.order_total) > 950000 ORDER BY c.province_name"
        ),
    },
    {
        "case_id": "MT10",
        "category": "metric_change",
        "turn1_question": "2026年10月各商品类别的订单总额是多少？",
        "turn2_question": "改成看平均订单金额",
        "turn2_gold_sql": (
            f"SELECT category, ROUND(AVG(order_total)::numeric, 2) AS avg_amount "
            f"FROM {T_ORDERS} WHERE month = '2026-10' GROUP BY category ORDER BY category"
        ),
    },
    {
        "case_id": "MT11",
        "category": "drilldown_city",
        "turn1_question": "2026年9月华东地区的订单总额是多少？",
        "turn2_question": "按城市拆开看",
        "turn2_gold_sql": (
            f"SELECT c.city_name, ROUND(SUM(o.order_total)::numeric, 2) AS total "
            f"FROM {T_ORDERS} o "
            f"JOIN {T_CUSTOMERS} cu ON cu.customer_id = o.customer_id "
            f"JOIN {T_CITIES} c ON c.city_id = cu.city_id "
            f"WHERE o.month = '2026-09' AND o.region = '华东' "
            f"GROUP BY c.city_name ORDER BY c.city_name"
        ),
    },
    {
        "case_id": "MT12",
        "category": "filter_narrowing",
        "turn1_question": "2026年10月各城市的订单数是多少？",
        "turn2_question": "只看华北地区的城市",
        "turn2_gold_sql": (
            f"SELECT c.city_name, COUNT(*) AS orders "
            f"FROM {T_ORDERS} o "
            f"JOIN {T_CUSTOMERS} cu ON cu.customer_id = o.customer_id "
            f"JOIN {T_CITIES} c ON c.city_id = cu.city_id "
            f"WHERE o.month = '2026-10' AND o.region = '华北' "
            f"GROUP BY c.city_name ORDER BY c.city_name"
        ),
    },
]


def _normalize_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {k: (float(v) if isinstance(v, Decimal) else v) for k, v in r.items()}
        for r in rows
    ]


def compute_gold() -> dict[str, list[dict[str, Any]]]:
    gold: dict[str, list[dict[str, Any]]] = {}
    with engine.connect() as conn:
        for case in CASES:
            res = conn.execute(text(case["turn2_gold_sql"]))
            cols = list(res.keys())
            rows = [dict(zip(cols, r)) for r in res.fetchall()]
            assert rows, f"Gold SQL returned 0 rows for {case['case_id']}"
            gold[case["case_id"]] = _normalize_rows(rows)
    return gold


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


def ask(
    client: httpx.Client,
    headers: dict[str, str],
    question: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question}
    if session_id is not None:
        payload["session_id"] = session_id
    t0 = time.perf_counter()
    r = client.post(
        f"{BASE_URL}/datasets/{DATASET_ID}/agent/ask",
        json=payload,
        headers=headers,
        timeout=90,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    r.raise_for_status()
    body = r.json()
    body["_client_elapsed_ms"] = elapsed_ms
    return body


def extract_final_rows(body: dict[str, Any]) -> list[dict[str, Any]]:
    hist = body.get("query_history") or []
    for item in reversed(hist):
        rows = item.get("rows") or []
        if rows:
            return _normalize_rows(rows)
    qr = body.get("query_result") or {}
    return _normalize_rows(qr.get("rows") or [])


def main() -> None:
    gold = compute_gold()
    token = login()
    headers = {"Authorization": f"Bearer {token}"}

    out_dir = Path("../docs/final/v13_eval")
    out_dir.mkdir(parents=True, exist_ok=True)

    results: dict[str, list[dict[str, Any]]] = {"no_memory": [], "with_memory": []}

    with httpx.Client() as client:
        for case in CASES:
            cid = case["case_id"]
            # --- Mode A: no_memory (Turn 2 has no session_id) ---
            t2_no = ask(client, headers, case["turn2_question"], session_id=None)
            rows_no = extract_final_rows(t2_no)
            ok_no = bool(
                t2_no.get("status") == "success"
                and rows_no
                and rows_equal(rows_no, gold[cid])
            )
            results["no_memory"].append(
                {
                    "case_id": cid,
                    "category": case["category"],
                    "status": t2_no.get("status"),
                    "error": t2_no.get("error"),
                    "correct": ok_no,
                    "elapsed_ms": t2_no.get("elapsed_ms"),
                    "tokens": (t2_no.get("budget") or {}).get("total_tokens", 0),
                    "memory_turns": t2_no.get("memory_turns", 0),
                }
            )

            # --- Mode B: with_memory (Turn 1 -> Turn 2 with same session_id) ---
            sid = str(uuid.uuid4())
            t1 = ask(client, headers, case["turn1_question"], session_id=sid)
            t2_mem = ask(client, headers, case["turn2_question"], session_id=sid)
            rows_mem = extract_final_rows(t2_mem)
            ok_mem = bool(
                t2_mem.get("status") == "success"
                and rows_mem
                and rows_equal(rows_mem, gold[cid])
            )
            results["with_memory"].append(
                {
                    "case_id": cid,
                    "category": case["category"],
                    "turn1_status": t1.get("status"),
                    "status": t2_mem.get("status"),
                    "error": t2_mem.get("error"),
                    "correct": ok_mem,
                    "elapsed_ms": t2_mem.get("elapsed_ms"),
                    "tokens": (t2_mem.get("budget") or {}).get("total_tokens", 0),
                    "memory_turns": t2_mem.get("memory_turns", 0),
                }
            )
            print(
                f"{cid} ({case['category']}): "
                f"no_memory={'PASS' if ok_no else 'FAIL'} ({t2_no.get('status')}/{t2_no.get('error')}) | "
                f"with_memory={'PASS' if ok_mem else 'FAIL'} ({t2_mem.get('status')}/{t2_mem.get('error')}, mem={t2_mem.get('memory_turns')})",
                flush=True,
            )

    def _summarize(recs: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(recs)
        passed = sum(1 for r in recs if r["correct"])
        run_ok = sum(1 for r in recs if r["status"] == "success")
        toks = [r["tokens"] for r in recs if r["tokens"]]
        ms = [r["elapsed_ms"] for r in recs if r["elapsed_ms"]]
        return {
            "n": n,
            "correct": passed,
            "accuracy": round(passed / n, 4),
            "run_success_rate": round(run_ok / n, 4),
            "avg_tokens": round(statistics.mean(toks), 1) if toks else 0,
            "p50_ms": round(statistics.median(ms), 1) if ms else 0,
        }

    summary = {
        "dataset_id": DATASET_ID,
        "cases": len(CASES),
        "no_memory": _summarize(results["no_memory"]),
        "with_memory": _summarize(results["with_memory"]),
        "records": results,
    }
    out_path = out_dir / "multiturn_ablation_v13.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== MULTI-TURN SUMMARY ===")
    print(json.dumps({"no_memory": summary["no_memory"], "with_memory": summary["with_memory"]}, indent=2))
    print(f"Saved -> {out_path.resolve()}")


if __name__ == "__main__":
    main()
