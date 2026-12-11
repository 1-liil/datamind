"""Build the P2 end-to-end case set: 6 single-table + 6 multi-table.

Every gold answer is produced by executing the reference SQL against the live
database - nothing is copied from a document. Cases are split so the effect of
the multi-table integration can be read separately from the single-table path.

Multi-table cases are chosen so they CANNOT be answered from one table: they
need the city -> customer -> order chain, or an aggregate across order_items.

Run:
    DATAMIND_MULTITABLE_DATASET_ID=<uuid> python -m evals.build_e2e_cases
"""

from __future__ import annotations

import argparse
import json
import os
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import psycopg

DATA_DIR = Path(__file__).resolve().parent / "data"
PG_DSN = "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/app"

# The flat sales dataset exposes ; the star schema exposes .
SINGLE_CASES = [
    ("E2E-S1", "single_table", "这个数据集一共有多少条订单记录？",
     "SELECT COUNT(*) AS cnt FROM {b}"),
    ("E2E-S2", "single_table", "2026 年 9 月的销售总额是多少？",
     "SELECT SUM(sales) AS total FROM {b} WHERE month = '2026-09'"),
    ("E2E-S3", "single_table", "按月份统计 2026 年的订单总额，按月份升序排列。",
     "SELECT month, SUM(sales) AS total FROM {b} GROUP BY month ORDER BY month"),
    ("E2E-S4", "single_table", "2026 年 10 月哪个地区的订单总额最高？",
     "SELECT region, SUM(sales) AS total FROM {b} WHERE month = '2026-10' "
     "GROUP BY region ORDER BY total DESC"),
    ("E2E-S5", "single_table", "2026 年 9 月到 10 月，各销售渠道的订单数分别是多少？",
     "SELECT channel, month, COUNT(*) AS cnt FROM {b} "
     "WHERE month IN ('2026-09','2026-10') GROUP BY channel, month ORDER BY channel, month"),
    ("E2E-S6", "single_table", "各商品类别的平均订单金额是多少？按类别列出。",
     "SELECT category, AVG(sales) AS avg_amount FROM {b} "
     "GROUP BY category ORDER BY category"),
]

MULTI_CASES = [
    ("E2E-M1", "multi_table", "2026 年 9 月和 10 月，各省份的订单总额分别是多少？按省份列出。",
     "SELECT c.province_name, o.month, SUM(o.order_total) AS total "
     "FROM {b} o JOIN {b}_customers cu ON cu.customer_id = o.customer_id "
     "JOIN {b}_cities c ON c.city_id = cu.city_id "
     "WHERE o.month IN ('2026-09','2026-10') "
     "GROUP BY c.province_name, o.month ORDER BY c.province_name, o.month"),
    ("E2E-M2", "multi_table", "哪个省份的订单总额最高？给出该省份和总额。",
     "SELECT c.province_name, SUM(o.order_total) AS total "
     "FROM {b} o JOIN {b}_customers cu ON cu.customer_id = o.customer_id "
     "JOIN {b}_cities c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY total DESC"),
    ("E2E-M3", "multi_table", "统计每个客户下了多少笔订单，列出订单数最多的前 5 个客户的订单数。",
     "SELECT o.customer_id, COUNT(*) AS orders FROM {b} o "
     "GROUP BY o.customer_id ORDER BY orders DESC LIMIT 5"),
    ("E2E-M4", "multi_table", "每个城市的客户数量是多少？按城市列出。",
     "SELECT c.city_name, COUNT(DISTINCT cu.customer_id) AS customers "
     "FROM {b}_cities c JOIN {b}_customers cu ON cu.city_id = c.city_id "
     "GROUP BY c.city_name ORDER BY c.city_name"),
    ("E2E-M5", "multi_table", "2026 年 10 月，各省份的订单明细金额合计是多少？",
     "SELECT c.province_name, SUM(i.line_total) AS total "
     "FROM {b}_order_items i JOIN {b} o ON o.order_id = i.order_id "
     "JOIN {b}_customers cu ON cu.customer_id = o.customer_id "
     "JOIN {b}_cities c ON c.city_id = cu.city_id "
     "WHERE o.month = '2026-10' GROUP BY c.province_name ORDER BY c.province_name"),
    ("E2E-M6", "multi_table", "各省份的订单数是多少？按订单数从多到少排列。",
     "SELECT c.province_name, COUNT(*) AS orders "
     "FROM {b} o JOIN {b}_customers cu ON cu.customer_id = o.customer_id "
     "JOIN {b}_cities c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY orders DESC"),
]


def _jsonable(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        o = {}
        for k, v in r.items():
            o[k] = str(v) if isinstance(v, Decimal) else v
        out.append(o)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--single-dataset-id",
                    default=os.environ.get("DATAMIND_SALES_DATASET_ID"))
    ap.add_argument("--multi-dataset-id",
                    default=os.environ.get("DATAMIND_MULTITABLE_DATASET_ID"))
    args = ap.parse_args()

    if not args.single_dataset_id or not args.multi_dataset_id:
        raise SystemExit("both dataset ids are required")

    cases: list[dict] = []
    gold: dict[str, dict] = {}

    with psycopg.connect(PG_DSN) as conn, conn.cursor() as cur:
        for group, dataset_id in (
            (SINGLE_CASES, args.single_dataset_id),
            (MULTI_CASES, args.multi_dataset_id),
        ):
            base = f"analytics.ds_{UUID(dataset_id).hex}"
            for case_id, kind, question, template in group:
                sql = template.format(b=base)
                cur.execute(sql)
                cols = [d.name for d in cur.description]
                rows = _jsonable([dict(zip(cols, r)) for r in cur.fetchall()])
                cases.append({
                    "case_id": case_id, "kind": kind,
                    "dataset": "single" if kind == "single_table" else "multi",
                    "dataset_id": dataset_id,
                    "question": question, "gold_sql": sql,
                })
                gold[case_id] = {"rows": rows, "row_count": len(rows)}
                print(f"  {case_id} {kind:<12} rows={len(rows)}")

    (DATA_DIR / "e2e_cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases), encoding="utf-8")
    (DATA_DIR / "e2e_gold.json").write_text(
        json.dumps(gold, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\ncases={len(cases)} gold={len(gold)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
