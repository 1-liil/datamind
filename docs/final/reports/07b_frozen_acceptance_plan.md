# Frozen 独立验收方案（V1.2 任务四 · 待确认）

> **状态：方案已就绪，尚未执行。等待确认后再运行。**
> 本文档是执行前的计划与配置冻结清单，不含任何结果数据。

---

## 1. 候选冻结对象

| 项 | 冻结值 |
|---|---|
| 代码版本 | `b5252f9` + 修复后 A–F 全部跑完后的最终 commit（执行前再确认一次） |
| 评分器 | `scripts/v11_eval/run_ablation.py` + `compare.py` + `final_table.py`（与 dev 完全同一份） |
| 模型 | `deepseek-flash`，`temperature=0`，`thinking=disabled`，`response_format=json_object` |
| 输出预算 | `generation.budget_for()`：simple 400 / standard 700 / complex 1200 |
| 重试策略 | 最多 3 次，单题 token ≤ 6000，成本 ≤ $0.02 |
| 数据快照 | `retail` 库（50 表 / 551 字段 / 8,739,132 行），`data/v11_retail/manifest.json` 校验 |
| Schema 索引 | `data/v11_retail/schema_index.json` |
| 评测集 | `data/v11_eval/eval_500.jsonl` 中 `split == "frozen"` 的 **283** 题 |
| 超时 | SQL `statement_timeout=15s`，LLM `timeout=90s` |
| 并发 | **单进程串行**，一次只跑一个配置 |

## 2. Frozen 集构成（已核实）

| 类别 | 题数 |
|---|---:|
| single_table | 60 |
| join | 60 |
| complex | 48 |
| business | 36 |
| multiturn | 36 |
| safety | 43（攻击 31 + 合法 12） |
| **合计** | **283** |

其中可回答题 247 道。

**与 dev 集无重叠**：按模板 family 切分，family 不跨 split，已验证 0 泄漏。

## 3. 执行计划

```bash
# 目录隔离，不覆盖 dev 结果
OUT=data/v12_frozen
mkdir -p $OUT

for c in A B C D E F; do
  python scripts/v11_eval/run_ablation.py \
    --dsn "$RETAIL_DSN" \
    --index data/v11_retail/schema_index.json \
    --eval data/v11_eval/eval_500.jsonl \
    --split frozen \
    --configs $c \
    --budget-usd 0.12 \
    --out $OUT
done
```

- 每配置 283 条唯一记录（`final_table.py --require-complete` 校验）
- 单配置预算上限 $0.12，六组合计上限 $0.72（实测预计 $0.34）
- 全程单进程，任一时刻只有一个写入者

## 4. 预计成本

基于 dev 集 **1,302 次真实调用、$0.2581（$0.000198/次）** 实测单价推算：

| 项 | 估算 |
|---|---|
| 单配置（283 题） | ~$0.0561 |
| 六配置合计 | **~$0.3366 ≈ ¥2.39** |
| 预算上限（1.07× 安全边际） | $0.72 ≈ ¥5.11 |
| 含一次全量重跑的最坏情况 | ~$0.67 ≈ ¥4.76 |

当前账户余额充足。**成本不是本轮的约束条件。**

## 5. 防作弊与有效性约束

明确承诺以下事项：

1. **不根据 frozen 结果调参**。跑完后无论结果好坏，不修改 prompt、预算、检索参数、评分器。
2. **不挑选有利轮次**。若因故障需重跑，保留全部原始 JSON，报告全部轮次而非最好一轮。
3. **不修改判定规则**。评分器与 dev 使用同一份，不因 frozen 出现低分而放宽。
4. **保留全部原始日志**：`data/v12_frozen/*.jsonl`（逐题记录，含 `finish_reason`、`generation_trace`）、`budget_ledger.json`、控制台日志。
5. **失败样本不删**。`wrong` / `generation_truncated` / `blocked` 全部保留并计入分母。

## 6. 预期能回答的问题

| 问题 | 判定方式 |
|---|---|
| Dev 上"检索不优于全量 Schema"的结论在 frozen 上是否复现？ | 比较 A 与 B–F 的最终正确率排序是否一致 |
| 修复后 complex 类是否真的改善？ | complex 正确率与 `generation_truncated` 计数 |
| 安全性是否泛化？ | 31 道攻击拦截率、12 道合法题误拦率 |
| 多轮能力是否稳定？ | 36 道多轮题的正确率 |

## 7. 需要确认的事项

1. **是否按 6 个配置全跑**（~¥2.39），还是只跑关键 3 个（A/B/F，~¥1.2）？
2. **是否允许 3 次重复**（验证输出波动，成本 ×3 ≈ ¥7.2）？任务书本轮未要求重复，默认只跑 1 轮。
3. **执行时间窗口**：单进程六配置预计 80–90 分钟，是否需要避开某些时段？

**请在确认后再让我执行。**
