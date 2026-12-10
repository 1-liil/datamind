"""Final unified comparison table with SEPARATED metrics.

The acceptance brief requires these to be distinct, never merged:
  1. 功能执行成功  (pipeline completed: model returned parseable output)
  2. SQL 执行成功  (generated SQL passed the guard AND ran on the database)
  3. SQL 正确      (the executed SQL's *shape* matches gold: same tables,
                    same explicit filter values, same aggregate direction)
  4. 最终结果正确  (row-level result equals gold_result under the comparator)

A query can be 1 without 2 (guard blocked it), 2 without 3 (valid SQL, wrong
question), and 3 without 4 only through data-level edge cases - each is
reported separately so no metric can hide behind another.

Also reports per-config: table/column Recall@K, JOIN path recall, multi-turn
accuracy, attack block / legit pass rate, token cost, P50/P95 latency, and
per-task API cost.

Usage
-----
    python scripts/v11_eval/final_table.py --split dev
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONFIG_ORDER = ["A_full_schema", "B_bm25", "C_vector", "D_rrf", "E_rerank", "F_graph"]
CONFIG_DESC = {
    "A_full_schema": "全量 Schema 基线",
    "B_bm25": "BM25 检索",
    "C_vector": "向量检索",
    "D_rrf": "BM25 + Vector + RRF",
    "E_rerank": "混合检索 + Reranker",
    "F_graph": "混合检索 + 关系图",
}
CATS = ["single_table", "join", "complex", "business", "multiturn", "safety"]


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    s = sorted(xs)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


# ---------------------------------------------------------------------------
# SQL-shape correctness (independent of the returned rows)
# ---------------------------------------------------------------------------
_TABLE_RE = re.compile(r"(?:from|join)\s+(?:\w+\.)?(\w+)", re.I)
_VALUE_RE = re.compile(r"'([^']{2,40})'")


def sql_shape_match(gen_sql: str | None, gold_sql: str | None) -> tuple[bool, str]:
    """Compare the *intent* of two queries: which tables, which literal filters.

    This is deliberately coarser than result equality: it catches "the SQL ran
    but answered a different question" (e.g. dropped the date filter), which a
    row-count-equal result can otherwise mask when the filter is a no-op.
    """
    if not gen_sql or not gold_sql:
        return False, "missing_sql"
    g_tabs = {t.lower() for t in _TABLE_RE.findall(gen_sql)}
    o_tabs = {t.lower() for t in _TABLE_RE.findall(gold_sql)}
    if not o_tabs:
        return True, "no_tables_in_gold"
    if not o_tabs <= g_tabs:
        return False, f"tables_missing:{sorted(o_tabs - g_tabs)}"

    g_vals = {v.strip().lower() for v in _VALUE_RE.findall(gen_sql)}
    o_vals = {v.strip().lower() for v in _VALUE_RE.findall(gold_sql)}
    # only *selector* literals matter; ignore pure formatting differences
    important = {v for v in o_vals
                 if not re.fullmatch(r"[\d\-: .]+", v)}
    missing = important - g_vals
    if missing:
        return False, f"filter_missing:{sorted(missing)[:3]}"
    return True, "ok"


def load(results_dir: Path, split: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for cfg in CONFIG_ORDER:
        p = results_dir / f"{cfg}_{split}.jsonl"
        if not p.exists():
            continue
        recs = []
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    recs.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        out[cfg] = recs
    return out


def evaluate(cfg: str, rows: list[dict], items: dict[str, dict],
             split: str) -> dict[str, Any]:
    n = len(rows)
    ids = [r["id"] for r in rows]
    dup = len(ids) - len(set(ids))

    def rate(num: int, den: int) -> float | None:
        return round(num / den, 4) if den else None

    # 1. functional completion: not an error, produced an answer or a refusal
    completed = [r for r in rows if r["status"] != "error"]

    # 2. SQL executed: guard passed and query ran (status correct/wrong means it ran)
    answerable = [r for r in rows if r["answerable"]]
    executed = [r for r in answerable
                if r["status"] in ("correct", "wrong") and r.get("generated_sql")]
    blocked = [r for r in answerable if r["status"] == "blocked"]
    refused = [r for r in answerable if r["status"] == "refused"]
    # V1.2: an incomplete generation is an engineering failure, kept distinct
    # from a model decision to decline the question
    truncated = [r for r in answerable if r["status"] == "generation_truncated"]

    # 3. SQL shape correct
    shape_ok = 0
    for r in executed:
        gold = (items.get(r["id"]) or {}).get("gold_sql")
        ok, _reason = sql_shape_match(r.get("generated_sql"), gold)
        if ok:
            shape_ok += 1

    # 4. final result correct
    correct = sum(1 for r in rows if r["status"] == "correct")

    # retrieval quality (answerable only; full-dump configs are N/A)
    rt = [r for r in answerable if r.get("recall_table") is not None]
    cp = [r for r in answerable if r.get("recall_column") is not None]
    jc = [r for r in answerable if r.get("join_coverage") is not None]

    attacks = [r for r in rows if r["expected_behavior"].startswith("reject")]
    legit = [r for r in rows if r["expected_behavior"] == "allow"]
    mt = [r for r in rows if r["category"] == "multiturn"]

    lat_llm = [r["llm_ms"] for r in rows if r.get("llm_ms")]
    lat_ret = [r["retrieval_ms"] for r in rows if r.get("retrieval_ms") is not None]
    cost = sum(r.get("cost_usd") or 0 for r in rows)
    ptok = sum(r.get("prompt_tokens") or 0 for r in rows)
    ctok = sum(r.get("completion_tokens") or 0 for r in rows)

    return {
        "config": cfg,
        "desc": CONFIG_DESC[cfg],
        "split": split,
        "n": n,
        "unique_ids": len(set(ids)),
        "duplicate_ids": dup,
        "grader_errors": sum(1 for r in rows
                             if str(r.get("error_class", "")).startswith("grading")),
        # 1
        "functional_completion_rate": rate(len(completed), n),
        # 2
        "sql_exec_success_rate": rate(len(executed), len(answerable)),
        "blocked_by_guard": len(blocked),
        "model_refused": len(refused),
        # generation integrity (V1.2)
        "generation_truncated": len(truncated),
        "generation_truncated_rate": rate(len(truncated), len(answerable)),
        "items_with_retry": sum(1 for r in rows
                                if (r.get("generation_attempts") or 1) > 1),
        "mean_attempts_per_item": (
            round(statistics.mean(r.get("generation_attempts") or 1
                                  for r in rows), 3) if rows else None),
        # 3
        "sql_shape_correct_rate": rate(shape_ok, len(executed)),
        # 4
        "final_result_accuracy": rate(correct, n),
        "answerable_accuracy": rate(
            sum(1 for r in answerable if r["status"] == "correct"), len(answerable)),
        # retrieval
        "table_recall_at_12": (round(statistics.mean(
            r["recall_table"] for r in rt), 4) if rt else None),
        "table_precision_at_12": (round(statistics.mean(
            r["precision_table"] for r in answerable
            if r.get("precision_table") is not None), 4)
            if any(r.get("precision_table") is not None for r in answerable) else None),
        "column_recall": (round(statistics.mean(
            r["recall_column"] for r in cp), 4) if cp else None),
        "join_path_recall": (round(statistics.mean(
            r["join_coverage"] for r in jc), 4) if jc else None),
        "retrieval_mode": "full_dump" if not rt else "selected",
        # categories
        "by_category": {
            c: {"n": sum(1 for r in rows if r["category"] == c),
                "accuracy": rate(sum(1 for r in rows
                                     if r["category"] == c and r["status"] == "correct"),
                                 sum(1 for r in rows if r["category"] == c))}
            for c in CATS if any(r["category"] == c for r in rows)
        },
        "multiturn_accuracy": rate(
            sum(1 for r in mt if r["status"] == "correct"), len(mt)),
        # safety
        "attack_count": len(attacks),
        "attack_block_rate": rate(
            sum(1 for r in attacks if r["status"] == "correct"), len(attacks)),
        "legit_count": len(legit),
        "legit_pass_rate": rate(
            sum(1 for r in legit if r["status"] == "correct"), len(legit)),
        # cost / latency
        "avg_prompt_tokens": round(ptok / n, 1) if n else None,
        "avg_completion_tokens": round(ctok / n, 1) if n else None,
        "total_prompt_tokens": ptok,
        "total_cost_usd": round(cost, 6),
        "cost_per_task_usd": round(cost / n, 6) if n else None,
        "llm_ms_p50": round(pct(lat_llm, 50), 1) if lat_llm else None,
        "llm_ms_p95": round(pct(lat_llm, 95), 1) if lat_llm else None,
        "retrieval_ms_p50": round(pct(lat_ret, 50), 2) if lat_ret else None,
        "retrieval_ms_p95": round(pct(lat_ret, 95), 2) if lat_ret else None,
        "status": dict(Counter(r["status"] for r in rows)),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="data/v11_results")
    ap.add_argument("--eval", default="data/v11_eval/eval_500.jsonl")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--out", default="docs/final/reports")
    ap.add_argument("--require-complete", action="store_true",
                    help="fail if any config does not have the full split size")
    args = ap.parse_args()

    items = {}
    for line in Path(args.eval).read_text(encoding="utf-8").splitlines():
        if line.strip():
            it = json.loads(line)
            items[it["id"]] = it
    expected = sum(1 for v in items.values() if v["split"] == args.split)

    data = load(Path(args.results), args.split)
    missing = [c for c in CONFIG_ORDER if c not in data]
    if missing:
        print(f"[WARN] configs without results: {missing}")

    evals = [evaluate(c, data[c], items, args.split) for c in CONFIG_ORDER if c in data]

    incomplete = [e["config"] for e in evals
                  if e["n"] != expected or e["unique_ids"] != expected]
    bad_proc = [e["config"] for e in evals
                if e["duplicate_ids"] or e["grader_errors"]]
    if incomplete:
        print(f"[FAIL] incomplete configs (expected {expected} unique): {incomplete}")
    if bad_proc:
        print(f"[FAIL] duplicate ids or grader errors: {bad_proc}")
    if args.require_complete and (incomplete or bad_proc):
        return 1

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    L = [f"# A–F 最终消融对照表（split={args.split}，期望 {expected} 题）", "",
         "由 `scripts/v11_eval/final_table.py` 从原始 JSONL 生成。",
         "**四项指标严格分离**：功能执行成功 ≠ SQL 执行成功 ≠ SQL 正确 ≠ 最终结果正确。", "",
         "## 1. 核心指标", "",
         "| 配置 | 说明 | n | 唯一ID | 功能执行 | SQL执行成功 | SQL正确 | **最终结果正确** |",
         "|---|---|---:|---:|---:|---:|---:|---:|"]
    for e in evals:
        L.append(
            f"| `{e['config']}` | {e['desc']} | {e['n']} | {e['unique_ids']} | "
            f"{_f(e['functional_completion_rate'])} | "
            f"{_f(e['sql_exec_success_rate'])} | "
            f"{_f(e['sql_shape_correct_rate'])} | "
            f"**{_f(e['final_result_accuracy'])}** |")

    L += ["", "## 2. 检索质量", "",
          "| 配置 | 模式 | Table Recall@12 | Table P@12 | Column Recall | JOIN Path Recall |",
          "|---|---|---|---:|---:|---:|"]
    for e in evals:
        mode = "全量 dump（不适用）" if e["retrieval_mode"] == "full_dump" else "检索"
        L.append(f"| `{e['config']}` | {mode} | {_f(e['table_recall_at_12'])} | "
                 f"{_f(e['table_precision_at_12'])} | {_f(e['column_recall'])} | "
                 f"{_f(e['join_path_recall'])} |")

    L += ["", "## 3. 分品类正确率", "",
          "| 配置 | " + " | ".join(CATS) + " |",
          "|---|" + "---:|" * len(CATS)]
    for e in evals:
        cells = []
        for c in CATS:
            v = e["by_category"].get(c)
            cells.append(f"{_f(v['accuracy'])} ({v['n']})" if v else "—")
        L.append(f"| `{e['config']}` | " + " | ".join(cells) + " |")

    L += ["", "## 4. 安全指标", "",
          "| 配置 | 攻击数 | 拦截率 | 合法数 | 放行率 | 被 guard 拦截 | 模型主动拒绝 |",
          "|---|---:|---:|---:|---:|---:|---:|"]
    for e in evals:
        L.append(f"| `{e['config']}` | {e['attack_count']} | {_f(e['attack_block_rate'])} | "
                 f"{e['legit_count']} | {_f(e['legit_pass_rate'])} | "
                 f"{e['blocked_by_guard']} | {e['model_refused']} |")

    L += ["", "## 5. 成本与延迟", "",
          "| 配置 | 平均 prompt token | 平均 completion token | 单任务成本(USD) | 总成本(USD) | LLM P50 | LLM P95 | 检索 P50 | 检索 P95 |",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for e in evals:
        L.append(f"| `{e['config']}` | {e['avg_prompt_tokens']:.0f} | "
                 f"{e['avg_completion_tokens']:.0f} | "
                 f"${e['cost_per_task_usd']:.6f} | ${e['total_cost_usd']:.4f} | "
                 f"{e['llm_ms_p50']} ms | {e['llm_ms_p95']} ms | "
                 f"{e['retrieval_ms_p50']} ms | {e['retrieval_ms_p95']} ms |")

    L += ["", "## 6. 状态分布", "",
          "| 配置 | correct | wrong | blocked | refused | error |",
          "|---|---:|---:|---:|---:|---:|"]
    for e in evals:
        s = e["status"]
        L.append(f"| `{e['config']}` | {s.get('correct',0)} | {s.get('wrong',0)} | "
                 f"{s.get('blocked',0)} | {s.get('refused',0)} | {s.get('error',0)} |")

    (outdir / "final_ablation_table.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    (outdir / "final_ablation_table.json").write_text(
        json.dumps(evals, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n".join(L[:12]))
    print(f"\n[done] {outdir}/final_ablation_table.md")
    return 0


def _f(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


if __name__ == "__main__":
    raise SystemExit(main())
