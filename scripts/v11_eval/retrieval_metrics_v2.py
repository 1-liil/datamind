"""Experiment C: retrieval-quality metrics at several K, plus MRR.

The V1.2 ablations reported Recall@12 / Precision@12 / Column Recall /
JOIN-path Recall. This adds what was missing: MRR, and the table/column metrics
broken out at K = 3, 5, 10, 20.

Boundary that must be stated with any number from this script:
the retrieval module lives in scripts/v11_db and is NOT used by the online
agent (which receives the whole single-table schema). These metrics describe
the retrieval component in isolation, not end-to-end agent accuracy.

Equivalence tolerance: the reference SQL fixes ONE valid query path, but a
different table set can be equally correct (e.g. a denormalised column vs a
join). Such cases are marked `equivalent_tables` in the case file and are
accepted for recall purposes, so we do not mechanically punish a valid path.

Usage:
    python scripts/v11_eval/retrieval_metrics_v2.py \
        --index data/v11_retail/schema_index.json \
        --eval data/v11_eval/eval_500.jsonl --split frozen \
        --out docs/final/agent_eval/exp_c_retrieval.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "v11_db"))

from retrieval import (  # noqa: E402
    ABLATIONS,
    SchemaIndex,
    SchemaRetriever,
    retrieve,
)

K_TABLE = [3, 5, 10, 20]
K_COLUMN = [5, 10, 20, 50]


def first_relevant_rank(retrieved: list[str], relevant: set[str]) -> int | None:
    for i, name in enumerate(retrieved, 1):
        if name in relevant:
            return i
    return None


def recall_at(retrieved: list[str], relevant: set[str], k: int) -> float:
    if not relevant:
        return 1.0
    return len(set(retrieved[:k]) & relevant) / len(relevant)


def precision_at(retrieved: list[str], relevant: set[str], k: int) -> float:
    top = retrieved[:k]
    if not top:
        return 0.0
    return len(set(top) & relevant) / len(top)


def column_recall_at(columns: dict[str, list[str]], required: dict[str, set[str]],
                     k: int) -> float:
    """Fraction of required columns present anywhere in the first k per table.

    A required column counts as recalled if its table is present and the column
    appears in that table's first k columns.
    """
    need = 0
    hit = 0
    for table, cols in required.items():
        for col in cols:
            need += 1
            got = columns.get(table, [])[:k]
            if col in got:
                hit += 1
    return (hit / need) if need else 1.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", default="data/v11_retail/schema_index.json")
    ap.add_argument("--eval", default="data/v11_eval/eval_500.jsonl")
    ap.add_argument("--split", default="frozen")
    ap.add_argument("--out", default="docs/final/agent_eval/exp_c_retrieval.json")
    args = ap.parse_args()

    index = SchemaIndex.load(args.index)
    retriever = SchemaRetriever(index)

    items = []
    for line in Path(args.eval).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        it = json.loads(line)
        if it.get("split") != args.split:
            continue
        if not it.get("required_tables"):
            continue
        items.append(it)

    results: dict[str, dict] = {}
    per_category: dict[str, dict[str, dict]] = defaultdict(dict)

    for cfg in ABLATIONS:
        rows = []
        for it in items:
            required = set(it["required_tables"])
            equivalent = set(it.get("equivalent_tables") or [])
            acceptable = required | equivalent

            res = retrieve(index, retriever, it["question"], cfg)

            req_cols: dict[str, set[str]] = {}
            for table in required:
                cols = (it.get("required_columns") or {})
                req_cols[table] = set(cols.get(table, []) if isinstance(cols, dict) else cols)

            row = {
                "id": it["id"],
                "category": it["category"],
                "tables_ranked": res.tables,
                "context_tokens": res.context_tokens,
                "retrieval_ms": res.retrieval_ms,
                "dump_mode": res.dump_mode,
                "mrr": (1.0 / first_relevant_rank(res.tables, acceptable)
                        if first_relevant_rank(res.tables, acceptable) else 0.0),
                "full_recall": 1.0 if required <= set(res.tables) else 0.0,
            }
            for k in K_TABLE:
                row[f"table_recall@{k}"] = recall_at(res.tables, acceptable, k)
                row[f"table_precision@{k}"] = precision_at(res.tables, acceptable, k)
            for k in K_COLUMN:
                row[f"column_recall@{k}"] = column_recall_at(res.columns, req_cols, k)
            row["n_tables"] = len(res.tables)
            row["n_columns"] = sum(len(v) for v in res.columns.values())
            rows.append(row)

        def mean(key: str) -> float:
            vals = [r[key] for r in rows]
            return round(statistics.mean(vals), 4) if vals else 0.0

        summary = {
            "n": len(rows),
            "dump_mode": rows[0]["dump_mode"] if rows else None,
            "mrr": mean("mrr"),
            "full_schema_recall": mean("full_recall"),
            "mean_tables": round(mean("n_tables"), 2),
            "mean_columns": round(mean("n_columns"), 2),
            "mean_context_tokens": round(mean("context_tokens"), 1),
            "mean_retrieval_ms": round(mean("retrieval_ms"), 2),
        }
        for k in K_TABLE:
            summary[f"table_recall@{k}"] = mean(f"table_recall@{k}")
            summary[f"table_precision@{k}"] = mean(f"table_precision@{k}")
        for k in K_COLUMN:
            summary[f"column_recall@{k}"] = mean(f"column_recall@{k}")
        results[cfg.name] = {"summary": summary, "rows": rows}

        by_cat: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            by_cat[r["category"]].append(r)
        per_category[cfg.name] = {
            c: {"n": len(rs),
                "mrr": round(statistics.mean([x["mrr"] for x in rs]), 4),
                "table_recall@10": round(statistics.mean([x["table_recall@10"] for x in rs]), 4),
                "column_recall@20": round(statistics.mean([x["column_recall@20"] for x in rs]), 4)}
            for c, rs in by_cat.items()
        }

    # compression vs the full-dump baseline
    baseline_tokens = results[ABLATIONS[0].name]["summary"]["mean_context_tokens"]
    for name, data in results.items():
        tok = data["summary"]["mean_context_tokens"]
        data["summary"]["compression_vs_full"] = (
            round(1 - tok / baseline_tokens, 4) if baseline_tokens else None
        )

    payload = {
        "split": args.split,
        "n_items": len(items),
        "k_table": K_TABLE,
        "k_column": K_COLUMN,
        "configs": results,
        "per_category": per_category,
        "note": (
            "Retrieval component metrics only. The online agent does not use this "
            "module (it receives the full single-table schema), so these numbers "
            "must not be presented as end-to-end agent accuracy."
        ),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"{'config':<14}{'MRR':>7}{'R@3':>7}{'R@5':>7}{'R@10':>7}{'R@20':>7}"
          f"{'C@20':>7}{'tok':>8}{'cmp%':>7}")
    for name, data in results.items():
        s = data["summary"]
        print(f"{name:<14}{s['mrr']:>7.3f}{s['table_recall@3']:>7.3f}"
              f"{s['table_recall@5']:>7.3f}{s['table_recall@10']:>7.3f}"
              f"{s['table_recall@20']:>7.3f}{s['column_recall@20']:>7.3f}"
              f"{s['mean_context_tokens']:>8.0f}{(s['compression_vs_full'] or 0)*100:>6.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
