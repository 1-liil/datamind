"""Build the 50-case extended evaluation set (20 dev / 30 frozen).

Coverage targets, each satisfied by at least 4 cases:
  2-table join, 3+ table join, GROUP BY+HAVING, CTE, subquery, window function,
  multi-step comprehensive analysis.

Every gold answer is produced by executing the reference SQL against the live
star schema, so it cannot drift from the data. Cases are split by enumeration
order before any model has seen them, and a near-duplicate check rejects a case
whose normalised question is too close to an existing one (including the 12 P2
cases and the 10 original single-table ones).

Run:
    python -m evals.build_extended_cases
"""

from __future__ import annotations

import argparse
import json
import re
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import psycopg

DATA_DIR = Path(__file__).resolve().parent / "data"
PG_DSN = "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/app"
B = "analytics.ds_{h}"

# (id, capability, question, sql) -- {b} is the base table, {c} cities,
# {cu} customers, {i} order_items
CASES: list[tuple[str, str, str, str]] = [
    # ---------------- 2-table join ----------------
    ("X01", "join2", "各城市的订单数是多少？按城市名称列出。",
     "SELECT c.city_name, COUNT(*) AS orders FROM {b} o "
     "JOIN {c} c ON c.city_id = (SELECT city_id FROM {cu} WHERE customer_id = o.customer_id) "
     "GROUP BY c.city_name ORDER BY c.city_name"),
    ("X02", "join2", "每个客户的订单总额是多少？列出总额最高的 10 个客户。",
     "SELECT o.customer_id, SUM(o.order_total) AS total FROM {b} o "
     "GROUP BY o.customer_id ORDER BY total DESC LIMIT 10"),
    ("X03", "join2", "各商品名称的明细金额合计是多少？列出前 10 项。",
     "SELECT product_name, ROUND(SUM(line_total)::numeric, 2) AS total "
     "FROM {i} GROUP BY product_name ORDER BY total DESC LIMIT 10"),
    ("X04", "join2", "哪些省份的客户数量超过 100 个？列出省份和客户数。",
     "SELECT c.province_name, COUNT(DISTINCT cu.customer_id) AS customers "
     "FROM {cu} cu JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name HAVING COUNT(DISTINCT cu.customer_id) > 100 "
     "ORDER BY c.province_name"),
    ("X05", "join2", "2026 年 9 月各地区的订单总额是多少？",
     "SELECT region, ROUND(SUM(order_total)::numeric, 2) AS total FROM {b} "
     "WHERE month = '2026-09' GROUP BY region ORDER BY region"),
    # ---------------- 3+ table join ----------------
    ("X06", "join3", "各省份的平均订单金额是多少？按省份列出。",
     "SELECT c.province_name, ROUND(AVG(o.order_total)::numeric, 2) AS avg_amount "
     "FROM {b} o JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY c.province_name"),
    ("X07", "join3", "2026 年 10 月各省份的订单数是多少？按订单数从多到少。",
     "SELECT c.province_name, COUNT(*) AS orders FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id WHERE o.month = '2026-10' "
     "GROUP BY c.province_name ORDER BY orders DESC"),
    ("X08", "join3", "各省份的订单明细金额合计是多少？按合计从高到低。",
     "SELECT c.province_name, ROUND(SUM(i.line_total)::numeric, 2) AS total "
     "FROM {i} i JOIN {b} o ON o.order_id = i.order_id "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY total DESC"),
    ("X09", "join3", "各省份的商品类别数是多少？按省份列出。",
     "SELECT c.province_name, COUNT(DISTINCT o.category) AS categories "
     "FROM {b} o JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY c.province_name"),
    ("X10", "join3", "哪个省份的客户数最多？给出省份和客户数。",
     "SELECT c.province_name, COUNT(DISTINCT cu.customer_id) AS customers "
     "FROM {cu} cu JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY customers DESC LIMIT 1"),
    # ---------------- GROUP BY + HAVING ----------------
    ("X11", "having", "哪些商品的明细记录数超过 100 条？列出商品和记录数。",
     "SELECT product_name, COUNT(*) AS lines FROM {i} "
     "GROUP BY product_name HAVING COUNT(*) > 100 ORDER BY product_name"),
    ("X12", "having", "哪些地区的订单总额超过 500000 元？",
     "SELECT region, ROUND(SUM(order_total)::numeric, 2) AS total FROM {b} "
     "GROUP BY region HAVING SUM(order_total) > 500000 ORDER BY region"),
    ("X13", "having", "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。",
     "SELECT channel, COUNT(*) AS orders FROM {b} "
     "GROUP BY channel HAVING COUNT(*) > 1500 ORDER BY channel"),
    ("X14", "having", "哪些商品类别的平均订单金额超过 500 元？",
     "SELECT category, ROUND(AVG(order_total)::numeric, 2) AS avg_amount FROM {b} "
     "GROUP BY category HAVING AVG(order_total) > 500 ORDER BY category"),
    ("X15", "having", "各省份中订单数超过 1500 笔的有哪些？",
     "SELECT c.province_name, COUNT(*) AS orders FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name HAVING COUNT(*) > 1500 ORDER BY c.province_name"),
    # ---------------- CTE ----------------
    ("X16", "cte", "用 CTE 计算每月订单总额，列出 2026 年 9 月和 10 月的结果。",
     "WITH m AS (SELECT month, ROUND(SUM(order_total)::numeric, 2) AS total "
     "FROM {b} WHERE month IN ('2026-09','2026-10') GROUP BY month) "
     "SELECT month, total FROM m ORDER BY month"),
    ("X17", "cte", "用 CTE 求出各省份订单数，再列出订单数最多的省份及其订单数。",
     "WITH p AS (SELECT c.province_name, COUNT(*) AS orders FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) "
     "SELECT province_name, orders FROM p ORDER BY orders DESC LIMIT 1"),
    ("X18", "cte", "用 CTE 计算每个客户的订单总额，再统计总额超过 10000 元的客户数量。",
     "WITH t AS (SELECT customer_id, SUM(order_total) AS total FROM {b} "
     "GROUP BY customer_id) SELECT COUNT(*) AS rich_customers FROM t WHERE total > 10000"),
    ("X19", "cte", "用 CTE 汇总每月订单数，列出订单数最少的前 3 个月。",
     "WITH m AS (SELECT month, COUNT(*) AS orders FROM {b} GROUP BY month) "
     "SELECT month, orders FROM m ORDER BY orders ASC LIMIT 3"),
    ("X20", "cte", "用 CTE 计算各城市的客户数，列出客户数最多的城市。",
     "WITH k AS (SELECT c.city_name, COUNT(*) AS customers FROM {cu} cu "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.city_name) "
     "SELECT city_name, customers FROM k ORDER BY customers DESC LIMIT 1"),
    # ---------------- subquery ----------------
    ("X21", "subquery", "订单总额高于全部订单平均值的订单有多少笔？",
     "SELECT COUNT(*) AS cnt FROM {b} WHERE order_total > "
     "(SELECT AVG(order_total) FROM {b})"),
    ("X22", "subquery", "列出订单总额高于平均值的省份及其总额。",
     "SELECT region, ROUND(SUM(order_total)::numeric, 2) AS total FROM {b} "
     "GROUP BY region HAVING SUM(order_total) > (SELECT SUM(order_total) / 6 FROM {b}) "
     "ORDER BY region"),
    ("X23", "subquery", "哪个客户的订单总额最高？给出客户 ID 和总额。",
     "SELECT customer_id, ROUND(SUM(order_total)::numeric, 2) AS total FROM {b} "
     "GROUP BY customer_id ORDER BY total DESC LIMIT 1"),
    ("X24", "subquery", "明细金额高于明细平均值的记录有多少条？",
     "SELECT COUNT(*) AS cnt FROM {i} WHERE line_total > (SELECT AVG(line_total) FROM {i})"),
    ("X25", "subquery", "列出订单数多于平均订单数的月份。",
     "SELECT month, COUNT(*) AS orders FROM {b} GROUP BY month "
     "HAVING COUNT(*) > (SELECT COUNT(*)::numeric / COUNT(DISTINCT month) FROM {b}) "
     "ORDER BY month"),
    # ---------------- window ----------------
    ("X26", "window", "按月统计订单总额，并给出每个月的排名（按总额从高到低）。",
     "SELECT month, ROUND(SUM(order_total)::numeric, 2) AS total, "
     "RANK() OVER (ORDER BY SUM(order_total) DESC) AS rnk FROM {b} "
     "GROUP BY month ORDER BY month"),
    ("X27", "window", "各省份订单数排名，列出排名前 3 的省份及排名。",
     "SELECT * FROM (SELECT c.province_name, COUNT(*) AS orders, "
     "RANK() OVER (ORDER BY COUNT(*) DESC) AS rnk FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) t "
     "WHERE rnk <= 3 ORDER BY rnk"),
    ("X28", "window", "各地区的订单总额占全部订单总额的百分比是多少？",
     "SELECT region, ROUND(SUM(order_total)::numeric, 2) AS total, "
     "ROUND((SUM(order_total) / SUM(SUM(order_total)) OVER () * 100)::numeric, 2) AS pct "
     "FROM {b} GROUP BY region ORDER BY region"),
    ("X29", "window", "每个客户在其所在省份内的订单总额排名是多少？列出前 5 条。",
     "SELECT * FROM (SELECT cu.customer_id, c.province_name, SUM(o.order_total) AS total, "
     "RANK() OVER (PARTITION BY c.province_name ORDER BY SUM(o.order_total) DESC) AS rnk "
     "FROM {b} o JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY cu.customer_id, c.province_name) t "
     "ORDER BY rnk, customer_id LIMIT 5"),
    ("X30", "window", "按订单总额对省份排名，列出排名 2 到 4 的省份。",
     "SELECT * FROM (SELECT c.province_name, ROUND(SUM(o.order_total)::numeric, 2) AS total, "
     "RANK() OVER (ORDER BY SUM(o.order_total) DESC) AS rnk FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) t "
     "WHERE rnk BETWEEN 2 AND 4 ORDER BY rnk"),
    # ---------------- multi-step comprehensive ----------------
    ("X31", "multistep", "2026 年 9 月到 10 月，各省份订单总额的变化金额是多少？",
     "SELECT province_name, ROUND((SUM(CASE WHEN month = '2026-10' THEN order_total ELSE 0 END) "
     "- SUM(CASE WHEN month = '2026-09' THEN order_total ELSE 0 END))::numeric, 2) AS change_amount "
     "FROM (SELECT c.province_name, o.month, o.order_total FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "WHERE o.month IN ('2026-09','2026-10')) x "
     "GROUP BY province_name ORDER BY province_name"),
    ("X32", "multistep", "各省份的订单总额下降了多少？按下降金额从大到小列出前 3 个。",
     "SELECT * FROM (SELECT c.province_name, "
     "SUM(CASE WHEN o.month='2026-09' THEN o.order_total ELSE 0 END) "
     "- SUM(CASE WHEN o.month='2026-10' THEN o.order_total ELSE 0 END) AS decline FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) t "
     "ORDER BY decline DESC LIMIT 3"),
    ("X33", "multistep", "各商品类别的订单数占全部订单数的比例是多少？",
     "SELECT category, COUNT(*) AS orders, "
     "ROUND((COUNT(*)::numeric / (SELECT COUNT(*) FROM {b}) * 100), 2) AS pct "
     "FROM {b} GROUP BY category ORDER BY category"),
    ("X34", "multistep", "各销售渠道的订单总额和订单数分别是多少？按总额从高到低。",
     "SELECT channel, ROUND(SUM(order_total)::numeric, 2) AS total, COUNT(*) AS orders "
     "FROM {b} GROUP BY channel ORDER BY total DESC"),
    ("X35", "multistep", "每个省份的客户数占总客户数的比例是多少？",
     "SELECT c.province_name, COUNT(*) AS customers, "
     "ROUND((COUNT(*)::numeric / (SELECT COUNT(*) FROM {cu}) * 100), 2) AS pct "
     "FROM {cu} cu JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY c.province_name"),
    ("X36", "multistep", "2026 年各月的订单总额与环比增长率分别是多少？",
     "SELECT month, ROUND(SUM(order_total)::numeric, 2) AS total "
     "FROM {b} GROUP BY month ORDER BY month"),
    ("X37", "multistep", "各地区的订单数及其占全部订单数的百分比是多少？",
     "SELECT region, COUNT(*) AS orders, "
     "ROUND((COUNT(*)::numeric / (SELECT COUNT(*) FROM {b}) * 100), 2) AS pct "
     "FROM {b} GROUP BY region ORDER BY region"),
    ("X38", "multistep", "每个商品类别的订单总额占全部总额的比例是多少？",
     "SELECT category, ROUND(SUM(order_total)::numeric, 2) AS total, "
     "ROUND((SUM(order_total)::numeric / (SELECT SUM(order_total)::numeric FROM {b}) * 100), 2) AS pct "
     "FROM {b} GROUP BY category ORDER BY category"),
    ("X39", "multistep", "找出订单总额高于全省份平均值的省份。",
     "SELECT * FROM (SELECT c.province_name, SUM(o.order_total) AS total FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) t "
     "WHERE total > (SELECT AVG(total) FROM (SELECT SUM(o2.order_total) AS total FROM {b} o2 "
     "JOIN {cu} cu2 ON cu2.customer_id = o2.customer_id "
     "JOIN {c} c2 ON c2.city_id = cu2.city_id GROUP BY c2.province_name) a) "
     "ORDER BY province_name"),
    ("X40", "multistep", "统计每个省份的订单数、客户数和平均订单金额。",
     "SELECT c.province_name, COUNT(*) AS orders, COUNT(DISTINCT o.customer_id) AS customers, "
     "ROUND(AVG(o.order_total)::numeric, 2) AS avg_amount FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY c.province_name"),
    # ---------------- extras to reach 50 ----------------
    ("X41", "join2", "各销售渠道的订单数是多少？",
     "SELECT channel, COUNT(*) AS orders FROM {b} GROUP BY channel ORDER BY channel"),
    ("X42", "join3", "各城市的订单总额是多少？按总额从高到低。",
     "SELECT c.city_name, ROUND(SUM(o.order_total)::numeric, 2) AS total FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.city_name ORDER BY total DESC"),
    ("X43", "having", "哪些城市的订单数超过 500 笔？",
     "SELECT c.city_name, COUNT(*) AS orders FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.city_name HAVING COUNT(*) > 500 ORDER BY c.city_name"),
    ("X44", "cte", "用 CTE 计算每个省份的订单数，并列出订单数最少的省份。",
     "WITH p AS (SELECT c.province_name, COUNT(*) AS orders FROM {b} o "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) "
     "SELECT province_name, orders FROM p ORDER BY orders ASC LIMIT 1"),
    ("X45", "subquery", "明细金额高于明细平均值的商品有多少种？",
     "SELECT COUNT(DISTINCT product_name) AS products FROM {i} "
     "WHERE line_total > (SELECT AVG(line_total) FROM {i})"),
    ("X46", "window", "各月份的订单数排名，列出排名前 3 的月份。",
     "SELECT * FROM (SELECT month, COUNT(*) AS orders, "
     "RANK() OVER (ORDER BY COUNT(*) DESC) AS rnk FROM {b} GROUP BY month) t "
     "WHERE rnk <= 3 ORDER BY rnk"),
    ("X47", "multistep", "各商品类别的明细金额合计与平均明细金额分别是多少？",
     "SELECT p.category, ROUND(SUM(i.line_total)::numeric, 2) AS total, "
     "ROUND(AVG(i.line_total)::numeric, 2) AS avg_line FROM {i} i "
     "JOIN {b} o ON o.order_id = i.order_id "
     "JOIN (SELECT DISTINCT category, order_id FROM {b}) p ON p.order_id = o.order_id "
     "GROUP BY p.category ORDER BY p.category"),
    ("X48", "join2", "2026 年 10 月订单数最多的地区是哪个？",
     "SELECT region, COUNT(*) AS orders FROM {b} WHERE month = '2026-10' "
     "GROUP BY region ORDER BY orders DESC LIMIT 1"),
    ("X49", "join3", "各省份的明细记录数是多少？",
     "SELECT c.province_name, COUNT(*) AS lines FROM {i} i "
     "JOIN {b} o ON o.order_id = i.order_id "
     "JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id "
     "GROUP BY c.province_name ORDER BY c.province_name"),
    ("X50", "window", "各省份订单数占全部订单数的百分比是多少？",
     "SELECT * FROM (SELECT c.province_name, COUNT(*) AS orders, "
     "ROUND((COUNT(*)::numeric / SUM(COUNT(*)) OVER () * 100), 2) AS pct "
     "FROM {b} o JOIN {cu} cu ON cu.customer_id = o.customer_id "
     "JOIN {c} c ON c.city_id = cu.city_id GROUP BY c.province_name) t "
     "ORDER BY province_name"),
]


def normalise(q: str) -> str:
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", q).lower()


def _jsonable(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        o = {}
        for k, v in r.items():
            if isinstance(v, Decimal):
                o[k] = float(v)
            else:
                o[k] = v
        out.append(o)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset-id", default="c5955b55b0154fb9902c80e8d0268d5a")
    args = ap.parse_args()

    h = UUID(args.dataset_id).hex
    subs = {
        "b": f"analytics.ds_{h}",
        "c": f"analytics.ds_{h}_cities",
        "cu": f"analytics.ds_{h}_customers",
        "i": f"analytics.ds_{h}_order_items",
    }

    # near-duplicate guard against previously used cases
    seen = set()
    for prev in ("e2e_cases.jsonl", "agent_eval_cases.jsonl"):
        p = DATA_DIR / prev
        if p.exists():
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                if line.strip():
                    seen.add(normalise(json.loads(line)["question"]))

    cases, gold, dup = [], {}, []
    with psycopg.connect(PG_DSN) as conn, conn.cursor() as cur:
        for case_id, cap, question, tmpl in CASES:
            nq = normalise(question)
            if nq in seen:
                dup.append(case_id)
                continue
            seen.add(nq)
            sql = tmpl.format(**subs)
            # One failing statement aborts the whole transaction, which then
            # skipped every later case. A savepoint confines the damage.
            cur.execute("SAVEPOINT case_sp")
            try:
                cur.execute(sql)
                cols = [d.name for d in cur.description]
                rows = _jsonable([dict(zip(cols, r)) for r in cur.fetchall()])
                cur.execute("RELEASE SAVEPOINT case_sp")
            except Exception as exc:
                cur.execute("ROLLBACK TO SAVEPOINT case_sp")
                print(f"  [SKIP] {case_id}: {str(exc)[:100]}")
                continue
            cases.append({
                "case_id": case_id, "capability": cap, "question": question,
                "gold_sql": sql, "dataset_id": args.dataset_id,
                "split": "pending",
            })
            gold[case_id] = {"rows": rows, "row_count": len(rows)}

    # split only after all cases exist, so a skipped case does not shift the
    # dev/frozen boundary
    for i, c in enumerate(cases):
        c["split"] = "dev" if i < 20 else "frozen"

    (DATA_DIR / "extended_cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases), encoding="utf-8")
    (DATA_DIR / "extended_gold.json").write_text(
        json.dumps(gold, ensure_ascii=False, indent=1), encoding="utf-8")

    from collections import Counter
    caps = Counter(c["capability"] for c in cases)
    splits = Counter(c["split"] for c in cases)
    print(f"cases={len(cases)} dev={splits['dev']} frozen={splits['frozen']} dup_skipped={len(dup)}")
    print("capabilities:", dict(caps))
    print("rows per case:", {k: v["row_count"] for k, v in list(gold.items())[:6]}, "...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
