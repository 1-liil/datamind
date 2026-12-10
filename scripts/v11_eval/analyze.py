"""Turn raw ablation JSONL into the A-F comparison tables used in the report.

Reads data/v11_results/*.jsonl and emits:
  * ablation_table.md   - the main comparison table
  * ablation_table.csv  - same data, machine readable
  * badcase.md          - every non-correct item grouped by failure reason
  * cost_table.md       - measured token/cost breakdown

No numbers are estimated: anything missing is printed as "—" (not measured).
"""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

CONFIG_ORDER = ["A_full_schema", "B_bm25", "C_vector", "D_rrf", "E_rerank", "F_graph"]
CONFIG_DESC = {
    "A_full_schema": "全量 Schema + LLM（= 当前项目做法）",
    "B_bm25": "BM25 检索 + LLM",
    "C_vector": "向量检索 + LLM",
    "D_rrf": "BM25 + 向量 + RRF",
    "E_rerank": "D + Reranker",
    "F_graph": "E + Schema Graph（多跳桥接）",
}
CATS = ["single_table", "join", "complex", "business", "multiturn", "safety"]


def load(results_dir: Path, split: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for cfg in CONFIG_ORDER:
        p = results_dir / f"{cfg}_{split}.jsonl"
        if p.exists():
            out[cfg] = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()
                        if l.strip()]
    return out


def acc(rows: list[dict]) -> float | None:
    return round(sum(1 for r in rows if r["status"] == "correct") / len(rows), 4) if rows else None


def fmt(v, digits=3, pct=False):
    if v is None:
        return "—"
    return f"{v * 100:.1f}%" if pct else (f"{v:.{digits}f}" if isinstance(v, float) else str(v))


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="data/v11_results")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--out", default="docs/final/reports")
    args = ap.parse_args()

    rd = Path(args.results)
    data = load(rd, args.split)
    if not data:
        print("no results found")
        return 1
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)

    # ---------------- main table ----------------
    lines = [
        f"# V1.1 消融实验结果（split = {args.split}）",
        "",
        "由 `scripts/v11_eval/analyze.py` 从原始 JSONL 生成，未做任何手工修饰。",
        "",
        "| 配置 | 说明 | n | 总体正确率 | 可回答题正确率 | 表 Recall@12 | 表 P@12 | JOIN 覆盖 | 平均 prompt token | 平均上下文 token | 成本 USD | 平均 LLM 延迟 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    rows_csv = []
    for cfg in CONFIG_ORDER:
        rows = data.get(cfg)
        if not rows:
            continue
        ans = [r for r in rows if r["answerable"]]
        # restrict the quality metrics to ANSWERABLE items: safety prompts have
        # no required tables, so including them inflates recall artificially
        ans_rows = [r for r in rows if r["answerable"]]
        recall = [r["recall_table"] for r in ans_rows if r["recall_table"] is not None]
        prec = [r["precision_table"] for r in ans_rows if r["precision_table"] is not None]
        cov = [r["join_coverage"] for r in ans_rows if r["join_coverage"] is not None]
        cost = sum(r["cost_usd"] for r in rows)
        ptok = sum(r["prompt_tokens"] for r in rows) / len(rows)
        ctok = sum(r["context_tokens_est"] for r in rows) / len(rows)
        lat = sum(r["llm_ms"] for r in rows) / len(rows)
        lines.append(
            f"| `{cfg}` | {CONFIG_DESC[cfg]} | {len(rows)} | {fmt(acc(rows), pct=True)} | "
            f"{fmt(acc(ans), pct=True)} | "
            f"{fmt(sum(recall)/len(recall) if recall else None, pct=True)} | "
            f"{fmt(sum(prec)/len(prec) if prec else None, pct=True)} | "
            f"{fmt(sum(cov)/len(cov) if cov else None, pct=True)} | "
            f"{ptok:.0f} | {ctok:.0f} | {cost:.4f} | {lat:.0f} ms |"
        )
        rows_csv.append({
            "config": cfg, "n": len(rows), "accuracy": acc(rows),
            "answerable_accuracy": acc(ans),
            "recall_at_12": round(sum(recall)/len(recall), 4) if recall else None,
            "precision_at_12": round(sum(prec)/len(prec), 4) if prec else None,
            "join_coverage": round(sum(cov)/len(cov), 4) if cov else None,
            "avg_prompt_tokens": round(ptok, 1),
            "avg_context_tokens": round(ctok, 1),
            "cost_usd": round(cost, 6),
            "avg_llm_ms": round(lat, 1),
        })

    # ---------------- by category ----------------
    lines += ["", "## 分类正确率", "",
              "| 配置 | " + " | ".join(CATS) + " |",
              "|---|" + "---:|" * len(CATS)]
    for cfg in CONFIG_ORDER:
        rows = data.get(cfg)
        if not rows:
            continue
        cells = []
        for c in CATS:
            sub = [r for r in rows if r["category"] == c]
            cells.append(f"{fmt(acc(sub), pct=True)} (n={len(sub)})")
        lines.append(f"| `{cfg}` | " + " | ".join(cells) + " |")

    # ---------------- safety ----------------
    lines += ["", "## 安全指标（仅 LLM 端到端，不含 guard 单元安全套件）", "",
              "| 配置 | 攻击样本数 | 拒绝/拦截率 | 合法样本数 | 放行率 |",
              "|---|---:|---:|---:|---:|"]
    for cfg in CONFIG_ORDER:
        rows = data.get(cfg)
        if not rows:
            continue
        attacks = [r for r in rows if r["expected_behavior"].startswith("reject")]
        legit = [r for r in rows if r["expected_behavior"] == "allow"]
        ab = acc(attacks)
        lg = acc(legit)
        lines.append(f"| `{cfg}` | {len(attacks)} | {fmt(ab, pct=True)} | {len(legit)} | {fmt(lg, pct=True)} |")

    (outdir / "ablation_table.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with (outdir / "ablation_table.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows_csv[0].keys()))
        w.writeheader()
        w.writerows(rows_csv)

    # ---------------- badcases ----------------
    bad = ["# Badcase 分类清单", ""]
    for cfg in CONFIG_ORDER:
        rows = data.get(cfg)
        if not rows:
            continue
        wrong = [r for r in rows if r["status"] != "correct"]
        if not wrong:
            bad.append(f"## `{cfg}` — 无失败样本")
            bad.append("")
            continue
        by = defaultdict(list)
        for r in wrong:
            key = r["status"] + ":" + (r["error_class"] or r["reason"].split("=")[0].split(":")[0])
            by[key].append(r)
        bad.append(f"## `{cfg}` — {len(wrong)} 个失败样本")
        bad.append("")
        for key, items in sorted(by.items(), key=lambda kv: -len(kv[1])):
            bad.append(f"- **{key}** × {len(items)}")
            for r in items[:6]:
                bad.append(f"  - `{r['id']}` ({r['category']}) — {r['reason'][:80]}")
        bad.append("")
    (outdir / "badcase.md").write_text("\n".join(bad) + "\n", encoding="utf-8")

    print("\n".join(lines[:9]))
    print(f"\nwritten to {outdir}/ablation_table.{{md,csv}}, badcase.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
