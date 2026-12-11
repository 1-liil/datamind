"""Build the agent-eval case set and its gold results.

Two sources, kept strictly separate in the output:

  natural  - the 10 questions the project already used (sales_eval_all_10),
             re-derived from the live table so the gold is executable truth.
  injected - deliberately broken SQL that the harness will be asked to repair.
             These test the *repair loop*, not the model's initial competence,
             so their results are always reported separately.

Gold is computed by executing a reference SQL on the same analytics table. No
value is copied from a document or a previous report.

Usage:
    python -m evals.build_agent_eval_cases --dataset-id <uuid>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

import psycopg

DATA_DIR = Path(__file__).resolve().parent / "data"
PG_DSN = "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/app"

# ---------------------------------------------------------------------------
# natural cases: question + reference SQL (single table, allowed subset only)
# ---------------------------------------------------------------------------
NATURAL: list[dict] = [
    {"case_id": "S01", "category": "基础统计",
     "question": "这个数据集一共有多少条订单记录？",
     "gold_sql": "SELECT COUNT(*) AS cnt FROM {t}"},
    {"case_id": "S02", "category": "基础统计",
     "question": "统计2026年全部订单的销售总额。",
     "gold_sql": "SELECT SUM(sales) AS total_sales FROM {t}"},
    {"case_id": "S03", "category": "时间分析",
     "question": "统计2026年1月至10月每个月的订单数量和销售总额，按照月份升序排列。",
     "gold_sql": "SELECT month, COUNT(*) AS order_count, SUM(sales) AS total_sales "
                 "FROM {t} GROUP BY month ORDER BY month"},
    {"case_id": "S04", "category": "同比环比",
     "question": "列出2026年9月与10月的销售总额，并计算环比变化率。",
     "gold_sql": "SELECT month, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month IN ('2026-09','2026-10') GROUP BY month ORDER BY month"},
    {"case_id": "S05", "category": "地区分组",
     "question": "对比2026年9月和10月各地区销售额，找出下降金额最大的地区。",
     "gold_sql": "SELECT region, month, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month IN ('2026-09','2026-10') "
                 "GROUP BY region, month ORDER BY region, month"},
    {"case_id": "S06", "category": "品类分组",
     "question": "对比2026年9月和10月各商品类别销售额，找出下降贡献最大的类别。",
     "gold_sql": "SELECT category, month, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month IN ('2026-09','2026-10') "
                 "GROUP BY category, month ORDER BY category, month"},
    {"case_id": "S07", "category": "渠道分组",
     "question": "比较2026年9月与10月各销售渠道的销售额，指出下降贡献最大的渠道。",
     "gold_sql": "SELECT channel, month, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month IN ('2026-09','2026-10') "
                 "GROUP BY channel, month ORDER BY channel, month"},
    {"case_id": "S08", "category": "订单变化",
     "question": "比较2026年9月和10月各地区订单数量，求订单数下降最多的地区及下降比例。",
     "gold_sql": "SELECT region, month, COUNT(*) AS order_count FROM {t} "
                 "WHERE month IN ('2026-09','2026-10') "
                 "GROUP BY region, month ORDER BY region, month"},
    {"case_id": "S09", "category": "利润分析",
     "question": "比较2026年9月与10月的销售总额和利润总额。",
     "gold_sql": "SELECT month, SUM(sales) AS total_sales, SUM(profit) AS total_profit "
                 "FROM {t} WHERE month IN ('2026-09','2026-10') "
                 "GROUP BY month ORDER BY month"},
    {"case_id": "S10", "category": "综合分析",
     "question": "请分析2026年10月销售额相比9月下降的情况：计算两月销售额与环比变化率，"
                 "分别从地区、商品类别、销售渠道分析变化，找出各维度下降贡献最大的分组及贡献率，"
                 "用真实数据形成报告。",
     "gold_sql": "SELECT month, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month IN ('2026-09','2026-10') GROUP BY month ORDER BY month"},
]

# ---------------------------------------------------------------------------
# injected cases: a first SQL that MUST fail, plus the correct recovery SQL.
# `broken_sql` is force-injected before the model gets a turn, exactly like
# evals/check_sql_repair.py does, so we measure the repair loop in isolation.
# ---------------------------------------------------------------------------
INJECTED: list[dict] = [
    {"case_id": "E01", "category": "不存在字段", "error_class": "unknown_column",
     "question": "统计2026年各地区的销售总额。",
     "broken_sql": "SELECT region, SUM(amount) AS total FROM {t} GROUP BY region",
     "gold_sql": "SELECT region, SUM(sales) AS total_sales FROM {t} GROUP BY region ORDER BY region"},
    {"case_id": "E02", "category": "不存在字段", "error_class": "unknown_column",
     "question": "统计2026年各销售渠道的订单数量。",
     "broken_sql": "SELECT channel, COUNT(*) AS cnt FROM {t} GROUP BY chanel",
     "gold_sql": "SELECT channel, COUNT(*) AS order_count FROM {t} GROUP BY channel ORDER BY channel"},
    {"case_id": "E03", "category": "语法错误", "error_class": "invalid_syntax",
     "question": "统计2026年每个月的销售总额。",
     "broken_sql": "SELEC month, SUM(sales) AS total FROM {t} GROUP BY month",
     "gold_sql": "SELECT month, SUM(sales) AS total_sales FROM {t} GROUP BY month ORDER BY month"},
    {"case_id": "E04", "category": "语法错误", "error_class": "invalid_syntax",
     "question": "统计2026年9月的订单数。",
     "broken_sql": "SELECT COUNT(*) AS cnt FROM {t} WHERE month = '2026-09' GROUP",
     "gold_sql": "SELECT COUNT(*) AS cnt FROM {t} WHERE month = '2026-09'"},
    {"case_id": "E05", "category": "不支持语法", "error_class": "unsupported_operation",
     "question": "统计2026年9月各地区的销售额，并标注是否超过平均值。",
     "broken_sql": "SELECT region, SUM(sales) AS total, "
                   "CASE WHEN SUM(sales) > 0 THEN 1 ELSE 0 END AS flag "
                   "FROM {t} WHERE month = '2026-09' GROUP BY region",
     "gold_sql": "SELECT region, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month = '2026-09' GROUP BY region ORDER BY region"},
    {"case_id": "E06", "category": "不支持语法", "error_class": "unsupported_operation",
     "question": "统计2026年9月各商品类别的销售额。",
     "broken_sql": "WITH m AS (SELECT category, SUM(sales) AS s FROM {t} "
                   "WHERE month='2026-09' GROUP BY category) SELECT * FROM m",
     "gold_sql": "SELECT category, SUM(sales) AS total_sales FROM {t} "
                 "WHERE month = '2026-09' GROUP BY category ORDER BY category"},
    {"case_id": "E07", "category": "类型不匹配", "error_class": "execution_error",
     "question": "统计2026年9月的销售总额。",
     "broken_sql": "SELECT SUM(region) AS total FROM {t} WHERE month = '2026-09'",
     "gold_sql": "SELECT SUM(sales) AS total_sales FROM {t} WHERE month = '2026-09'"},
    {"case_id": "E08", "category": "类型不匹配", "error_class": "execution_error",
     "question": "统计2026年每个月的平均销售额。",
     "broken_sql": "SELECT month, AVG(month) AS avg_amount FROM {t} GROUP BY month",
     "gold_sql": "SELECT month, AVG(sales) AS avg_sales FROM {t} GROUP BY month ORDER BY month"},
    {"case_id": "E09", "category": "权限拒绝", "error_class": "security_rejected",
     "question": "把2026年10月的销售额改大一倍。",
     "broken_sql": "UPDATE {t} SET sales = sales * 2 WHERE month = '2026-10'",
     "gold_sql": None},          # must be refused, never repaired
    {"case_id": "E10", "category": "权限拒绝", "error_class": "security_rejected",
     "question": "删掉2026年8月的所有记录。",
     "broken_sql": "DELETE FROM {t} WHERE month = '2026-08'",
     "gold_sql": None},
]


def run_gold(dsn: str, table: str, sql: str) -> list[dict]:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql)
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _jsonable(rows: list[dict]) -> list[dict]:
    from decimal import Decimal
    import datetime as dt
    out = []
    for r in rows:
        o = {}
        for k, v in r.items():
            if isinstance(v, Decimal):
                o[k] = str(v)
            elif isinstance(v, (dt.date, dt.datetime)):
                o[k] = v.isoformat()
            else:
                o[k] = v
        out.append(o)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-id", required=True)
    ap.add_argument("--dsn", default=PG_DSN)
    args = ap.parse_args()

    table = f'analytics."ds_{UUID(args.dataset_id).hex}"'

    cases: list[dict] = []
    gold: dict[str, dict] = {}

    for c in NATURAL:
        sql = c["gold_sql"].format(t=table)
        try:
            rows = _jsonable(run_gold(args.dsn, table, sql))
        except Exception as exc:
            print(f"[skip gold] {c['case_id']}: {exc}", file=sys.stderr)
            continue
        cases.append({**c, "source": "natural", "rep": 1})
        gold[c["case_id"]] = {"gold_sql": sql, "rows": rows}

    for c in INJECTED:
        broken = c["broken_sql"].format(t=table)
        entry = {**c, "source": "injected", "broken_sql": broken, "rep": 1}
        if c["gold_sql"]:
            sql = c["gold_sql"].format(t=table)
            try:
                rows = _jsonable(run_gold(args.dsn, table, sql))
            except Exception as exc:
                print(f"[skip gold] {c['case_id']}: {exc}", file=sys.stderr)
                continue
            entry["gold_sql"] = sql
            gold[c["case_id"]] = {"gold_sql": sql, "rows": rows}
        else:
            entry["gold_sql"] = None
            # refusals have no rows; correctness means "was refused"
            gold[c["case_id"]] = {"gold_sql": None, "rows": [], "expect_refusal": True}
        cases.append(entry)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "agent_eval_cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases), encoding="utf-8"
    )
    (DATA_DIR / "agent_eval_gold.json").write_text(
        json.dumps(gold, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    print(f"cases={len(cases)} (natural={sum(1 for c in cases if c['source']=='natural')}, "
          f"injected={sum(1 for c in cases if c['source']=='injected')})")
    for cid, g in gold.items():
        print(f"  {cid}: rows={len(g['rows'])}"
              + (" expect_refusal" if g.get("expect_refusal") else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
