"""Retrieval quality audit: does the context actually CONTAIN what the
question demands?

"SQL executed successfully" is not evidence of correctness. This script checks
the retrieved schema context for the *ingredients* each question needs:

  * explicitly named columns (order_date, orders.order_date, ...)
  * the filter conditions the question states (date ranges, status values)
  * the tables that must be joined together

It runs purely on retrieval (no LLM, no cost) across the six ablation configs
and the eight scenario families required by the acceptance brief.

Usage
-----
    python scripts/v11_eval/audit_retrieval.py
    python scripts/v11_eval/audit_retrieval.py --out data/v11_audit/retrieval.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "v11_db"))

from retrieval import (ABLATIONS, SchemaIndex, SchemaRetriever,  # noqa: E402
                       _contains_identifier, retrieve)

INDEX = ROOT / "data" / "v11_retail" / "schema_index.json"

# ---------------------------------------------------------------------------
# Scenario probes. Each states what the context MUST contain to be usable.
# `must_columns`  : column names that must appear in the rendered context
# `must_tables`   : tables that must appear
# `must_joins`    : column pairs that must both be present (proxy for joinability)
# ---------------------------------------------------------------------------
SCENARIOS: list[dict[str, Any]] = [
    {
        "family": "single_table",
        "name": "单表聚合 + 状态过滤",
        "question": "统计 retail.orders 中状态为 completed 的订单数量",
        "must_tables": ["orders"],
        "must_columns": ["status"],
        "must_values": ["completed"],
    },
    {
        "family": "multi_join",
        "name": "多表 JOIN（客户-订单-明细-商品）",
        "question": "统计每个客户的订单总额和购买件数，需要关联订单、客户、订单明细",
        "must_tables": ["orders", "customers", "order_items"],
        "must_columns": ["order_total", "customer_name", "quantity"],
        "must_joins": [("orders", "customer_id"), ("order_items", "order_id")],
    },
    {
        "family": "complex_agg",
        "name": "复杂聚合（毛利率）",
        "question": "计算 2025 年每个一级类目的毛利率，毛利率=(delivery 金额-成本)/金额，用 line_total 和 unit_cost",
        "must_tables": ["order_items", "products", "categories"],
        "must_columns": ["line_total", "unit_cost", "category_name"],
    },
    {
        "family": "cte",
        "name": "CTE 多步（月度环比）",
        "question": "用 CTE 先按月汇总 order_total，再算环比变化率",
        "must_tables": ["orders"],
        "must_columns": ["order_total", "order_date"],
    },
    {
        "family": "time_filter",
        "name": "时间字段筛选",
        "question": "筛选 order_date 在 2025-01-01 到 2025-07-01 之间的订单",
        "must_tables": ["orders"],
        "must_columns": ["order_date"],
        "must_values": [],
    },
    {
        "family": "explicit_column",
        "name": "用户明确指定字段（表限定）",
        "question": "按 orders.order_date 分组，统计 order_items.line_total 的合计",
        "must_tables": ["orders", "order_items"],
        "must_columns": ["order_date", "line_total"],
    },
    {
        "family": "cjk_adjacent",
        "name": "中文字段名相邻（无空格）",
        "question": "用order_date过滤并统计order_total合计",
        "must_tables": ["orders"],
        "must_columns": ["order_date", "order_total"],
    },
    {
        "family": "multiturn",
        "name": "多轮（第二轮引用第一轮的筛选条件）",
        "question": "2025 年每个渠道的订单数，再看其中 completed 状态的占比",
        "must_tables": ["orders"],
        "must_columns": ["channel", "status"],
        "must_values": ["completed"],
    },
    {
        "family": "negative_trap",
        "name": "反向陷阱（order_date_backup 不得被当作 order_date）",
        "question": "按 order_date_backup 字段统计",
        "must_tables": [],
        "must_columns": [],
        "must_not_columns": ["order_date"],
    },
]


def _tables_in_context(text: str) -> set[str]:
    return set(re.findall(r"^TABLE (\w+) ", text, re.M))


def _columns_in_context(text: str, index: SchemaIndex) -> set[str]:
    refs: set[str] = set()
    cur = None
    for line in text.splitlines():
        m = re.match(r"^TABLE (\w+) ", line)
        if m:
            cur = m.group(1)
            continue
        m2 = re.match(r"^  (\w+) ", line)
        if m2 and cur:
            refs.add(f"{cur}.{m2.group(1)}")
            refs.add(m2.group(1))
    return refs


def audit(index: SchemaIndex, retriever: SchemaRetriever) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for cfg in ABLATIONS:
        for sc in SCENARIOS:
            res = retrieve(index, retriever, sc["question"], cfg)
            text = res.context_text
            tables = _tables_in_context(text)
            cols = _columns_in_context(text, index)

            missing_tables = [t for t in sc.get("must_tables", []) if t not in tables]
            missing_cols = [c for c in sc.get("must_columns", [])
                            if not _contains_identifier(text.lower(), c.lower())]
            missing_vals = [v for v in sc.get("must_values", [])
                            if v.lower() not in text.lower()]
            bad_cols = [c for c in sc.get("must_not_columns", [])
                        if c in cols]
            missing_joins = []
            for tbl, col in sc.get("must_joins", []):
                if tbl not in tables or f"{tbl}.{col}" not in cols:
                    missing_joins.append(f"{tbl}.{col}")

            ok = not (missing_tables or missing_cols or missing_vals
                      or bad_cols or missing_joins)
            rows.append({
                "config": cfg.name,
                "family": sc["family"],
                "scenario": sc["name"],
                "ok": ok,
                "context_tokens": res.context_tokens,
                "tables_selected": len(res.tables),
                "missing_tables": missing_tables,
                "missing_columns": missing_cols,
                "missing_values": missing_vals,
                "leaked_columns": bad_cols,
                "dump_mode": res.dump_mode,
                "missing_joins": missing_joins,
            })

    by_cfg: dict[str, dict[str, Any]] = {}
    for cfg in ABLATIONS:
        rs = [r for r in rows if r["config"] == cfg.name]
        by_cfg[cfg.name] = {
            "scenarios": len(rs),
            "passed": sum(1 for r in rs if r["ok"]),
            "pass_rate": round(sum(1 for r in rs if r["ok"]) / len(rs), 4),
            "mean_context_tokens": round(
                sum(r["context_tokens"] for r in rs) / len(rs), 1),
            "failures": [
                {"scenario": r["scenario"],
                 "missing_tables": r["missing_tables"],
                 "missing_columns": r["missing_columns"],
                 "missing_values": r["missing_values"],
                 "missing_joins": r["missing_joins"],
                 "leaked": r["leaked_columns"]}
                for r in rs if not r["ok"]
            ],
        }
    return {"detail": rows, "by_config": by_cfg}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default=str(INDEX))
    ap.add_argument("--out", default="data/v11_audit/retrieval.json")
    args = ap.parse_args()
    index = SchemaIndex.load(args.index)
    rt = SchemaRetriever(index)
    rep = audit(index, rt)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"{'config':<14}{'passed':>8}{'rate':>9}{'ctx_tok':>10}")
    for name, v in rep["by_config"].items():
        print(f"{name:<14}{v['passed']:>4}/{v['scenarios']:<3}"
              f"{v['pass_rate']:>9.1%}{v['mean_context_tokens']:>10.0f}")
        for f in v["failures"]:
            bits = []
            if f["missing_tables"]:
                bits.append(f"缺表{f['missing_tables']}")
            if f["missing_columns"]:
                bits.append(f"缺列{f['missing_columns']}")
            if f["missing_values"]:
                bits.append(f"缺值{f['missing_values']}")
            if f["missing_joins"]:
                bits.append(f"缺JOIN{f['missing_joins']}")
            if f["leaked"]:
                bits.append(f"误命中{f['leaked']}")
            if f.get("dump") == "full":
                bits.append("(全量dump，必然包含所有列，非检索能力)")
            print(f"    × {f['scenario']}: " + "; ".join(bits))
    print(f"\n[done] -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
