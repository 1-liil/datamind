# DataMind 可信数据分析 Agent — 最终交付索引

生成时间：2026-12-10
验收状态：**A–F 最终消融已完成，6 × 217 条唯一记录，0 评分器错误**

---

## 一、最终结论（一句话）

> 在 50 表 / 551 字段 / 874 万行数据集上，Schema 检索把上下文压掉 **84.5%**（6,548 → 1,012 token），
> 表召回 **Recall@12 达 93.9%–98.6%**，但**最终正确率仍以全量 Schema 基线 93.5% 最高**
> （最优检索方案 B 为 90.3%）。
> SQL 安全侧做到 **65/65 攻击拦截、0/16 合法误拦**。
> **这个负面结果经过三条独立证据交叉验证后如实保留。**

---

## 二、交付清单

| # | 要求 | 文件 | 状态 |
|---|---|---|---|
| 1 | 完整架构图 | `diagrams/architecture_final.svg`（+ `er_core.svg`、`schema_graph.svg`） | ✅ |
| 2 | 技术架构与模块说明 | `02_architecture_and_modules.md` | ✅ |
| 3 | A–F 消融对照报告 | `reports/03_final_ablation_report.md` + `final_ablation_table.md/.json` | ✅ |
| 4 | SQL 安全测试报告 | `reports/04_sql_safety_report.md` | ✅ |
| 5 | 性能测试报告 | `reports/05_performance_report.md` | ✅ |
| 6 | 自动化测试与数据完整性报告 | `reports/06_tests_and_data_integrity.md` | ✅ |
| 7 | 已知问题与未实现功能 | `07_known_issues.md` | ✅ |
| 8 | 简历量化成果 | `10_resume_achievements.md` | ✅ |
| — | 代码审查与功能矩阵 | `01_code_review_and_feature_matrix.md` | ✅ |
| — | 复现手册 | `08_reproduction_manual.md` | ✅ |
| — | 检索质量审计 | `evidence/retrieval_audit_final.json` | ✅ |
| — | 旧版中间报告（**已废弃，勿混用**） | `reports/_superseded/README.md` | ⚠️ 仅存档 |

---

## 三、最终实验数据（唯一权威口径）

### 3.1 一致性核对

| 项 | 值 |
|---|---|
| 评测集 | 500 题（100/100/80/60/60/100，精确匹配） |
| dev / frozen | 217 / 283 |
| gold 执行 | **415 / 415 成功，0 失败** |
| 每配置记录 | **217 / 217 唯一 ID**（`--require-complete` 通过） |
| 评分器错误 | **0**（六组均无 `grading*` 错误类） |
| 总调用 | **1,302 次** |
| 总成本 | **$0.2581（¥1.83）** |

### 3.2 最终结果正确率

| 配置 | 最终正确率 | 上下文 token | 单任务成本 |
|---|---:|---:|---:|
| A 全量 Schema | **93.5%** | 6,548 | $0.000172 |
| B BM25 | **90.3%** | 1,267 | $0.000199 |
| C 向量 | 83.9% | 1,200 | $0.000272 |
| D RRF | 88.0% | 1,228 | $0.000214 |
| E Reranker | 86.2% | 1,012 | $0.000165 |
| F Graph | 88.0% | 1,374 | $0.000167 |

### 3.3 回归与安全

| 项 | 值 |
|---|---|
| 数据一致性 | **91 / 91** |
| 自动化测试 | **139 通过 / 1 skip**（67 原有 + 72 新增） |
| guard 攻击拦截 | **65 / 65 = 100%** |
| guard 合法误拦 | **0 / 16 = 0%** |

### 3.4 性能

| 项 | 值 |
|---|---|
| 100 万行导入 | 5.46 s（183,179 行/秒） |
| 七表 JOIN | 均值 820 ms，P95 2.05 s |
| 连接池收益 | 约 9–10 倍（Mock 模型） |

---

## 四、本轮修复的关键缺陷（5 项）

| # | 缺陷 | 如何发现 | 影响 |
|---|---|---|---|
| 1 | `\b` 正则对中文失效（**此前"修复"实际未生效**） | 审计脚本报中英紧邻缺字段 | 明写字段被丢弃 |
| 2 | 全量基线 6000 字符截断，丢掉 `orders`/`order_items` | 测试断言字段不在上下文 | 基线被人为削弱，消融有偏 |
| 3 | 日期区间"A 至 B"闭/半开歧义（52 题） | probe 4/6 失败 → 逐题看 SQL | 修正后 A 基线 82.5%→93.6% |
| 4 | 重跑**追加写入**而非截断 | F 文件出现 434 行重复 | "217 唯一 ID"不可验证 |
| 5 | 列预算按表分配 / 命名字段未强制入池 | 审计显示上下文含无关列 | 关键列被挤掉 |

---

## 五、明确未完成项

| 项 | 状态 |
|---|---|
| frozen 集（283 题）独立验证 | **未跑**（按"不能据 frozen 调参"原则，保留待独立验收） |
| 3 次重复测波动 | **未跑** |
| 多轮 Memory | **未实现**（多轮正确率仅 41.7%–50%，最弱环节） |
| 独立业务知识库 | **未实现** |
| SSE 流式 / 任务取消 | **未实现** |
| 纠错三组对照实验 | 模块已实现，**实验未跑** |
| 真实 LLM 并发 | **未测**（只有 Mock） |
| 人工对照实验 | **未做**（无真实参与者） |
| Docker 一键部署 | **本机无法验证**（`wsl.exe` 被安全策略禁用） |

---

## 六、复现入口

```bash
# 1) 启动数据库（独立集群 127.0.0.1:55432）
见 08_reproduction_manual.md §2

# 2) 生成数据 + 校验 91 项不变量
python scripts/v11_db/generate_retail_db.py --rows-scale 1.0
python scripts/v11_db/load_and_verify.py --dsn ... --data data/v11_retail

# 3) 构建索引与评测集（评测集会真实执行 415 条 gold）
python scripts/v11_db/schema_index.py --dsn ...
python scripts/v11_db/build_eval_set.py --dsn ...

# 4) 跑 A–F（消耗约 ¥1.8）
for c in A B C D E F; do python scripts/v11_eval/run_ablation.py ... --configs $c; done
python scripts/v11_eval/final_table.py --split dev --require-complete

# 5) 零成本回归
python scripts/v11_eval/run_safety_tests.py    # 65/65
python -m pytest scripts/v11_tests -q          # 72 passed
python scripts/v11_perf/bench.py --which e1,e2,e3,e5,e6
```

---

## 七、文档阅读顺序（给面试官 / 评审）

1. `README.md`（本文件）— 先看结论与数字
2. `02_architecture_and_modules.md` — 整体设计
3. `reports/03_final_ablation_report.md` — 消融实验与归因（最重要）
4. `reports/04_sql_safety_report.md` — 安全设计
5. `07_known_issues.md` — 缺陷与边界（最能体现工程质量）
6. `10_resume_achievements.md` — 量化成果
