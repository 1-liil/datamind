# DataMind V1.2 技术档案（项目冻结版）

| 项 | 值 |
|---|---|
| 版本 | **V1.2 最终交付（项目已冻结）** |
| Git HEAD | `b889154` |
| 冻结日期 | 2026-12-10 |
| 用途 | 简历撰写、项目演示、技术面试 |
| 状态 | 不再新增功能、不再调参、不修改已验收业务代码 |

---

## 一、项目定位

面向企业结构化业务数据的**可信 Text-to-SQL 分析 Agent**，重点解决五个问题：

1. 复杂 Schema 下的表/字段检索与多表关联推理
2. 自然语言问数 → SQL 生成的可靠性
3. SQL 的**安全执行**（不能只靠模型自觉）
4. 结果的**可信性**（能执行 ≠ 结果正确）
5. 效果的**量化评测**（可复现、可审计、不自我欺骗）

技术栈保持不变：**Python + FastAPI + PostgreSQL + SQLAlchemy/SQLModel + React + SQLGlot + LLM API**。
未引入 LangChain / LangGraph / Milvus / Kafka / 微服务拆分。

---

## 二、技术架构

![架构图](diagrams/architecture_final.svg)

### 2.1 分层视图

```
┌─────────────────────────────────────────────────────────────┐
│  评测与验收层                                                 │
│  run_ablation / compare / generation / final_table / audit    │
├─────────────────────────────────────────────────────────────┤
│  安全执行层                                                   │
│  multi_sql_guard（SQLGlot AST 全量校验）  db_pool（独占连接）  │
├─────────────────────────────────────────────────────────────┤
│  检索层                                                       │
│  schema_index（三级索引）+ retrieval（BM25/向量/RRF/Rerank/图）│
├─────────────────────────────────────────────────────────────┤
│  数据层                                                       │
│  generate_retail_db（确定性生成）  load_and_verify（91 不变量） │
├─────────────────────────────────────────────────────────────┤
│  基础设施                                                     │
│  PostgreSQL 16.16（隔离集群）  FastAPI 应用（原有单表内核）     │
└─────────────────────────────────────────────────────────────┘
```

### 2.2 生成管线（V1.2 核心修复）

![生成管线](diagrams/pipeline_v12.svg)

关键设计：**输出不完整时绝不进入执行与评分**。五个环节依次把关：

1. 检索注入（含时间约束强制注入时间列）
2. 按类别分级输出预算（400 / 700 / 1200）
3. 生成并记录 `finish_reason`
4. 完整性门禁（括号 / 字符串 / 重复谓词 / 别名计数）
5. 有限重试（≤3 次 / ≤6000 token / ≤$0.02），超限记 `generation_truncated`

---

## 三、核心模块清单

| 模块 | 文件 | 行数 | 职责 |
|---|---|---:|---|
| 数据生成 | `scripts/v11_db/generate_retail_db.py` | 1,892 | 50 表确定性生成，固定种子，FK 拓扑序 DDL |
| 数据校验 | `scripts/v11_db/load_and_verify.py` | 231 | COPY 导入 + 91 项不变量（外键/会计/非空） |
| Schema 索引 | `scripts/v11_db/schema_index.py` | 441 | 表/字段/关系三级索引 + 业务词典 |
| 检索 | `scripts/v11_db/retrieval.py` | 705 | BM25、哈希向量、RRF、Reranker、Schema Graph |
| SQL 安全 | `scripts/v11_db/multi_sql_guard.py` | 421 | AST 全量校验，15 类拒绝码 |
| 评测集构建 | `scripts/v11_db/build_eval_set.py` | 1,105 | 500 题模板化生成 + gold 实际执行校验 |
| 评测执行器 | `scripts/v11_eval/run_ablation.py` | 734 | A–F 六配置，网络/生成双层重试 |
| 结果比对 | `scripts/v11_eval/compare.py` | 302 | 无序多重集、浮点容差、NULL、时间表示等价 |
| 输出治理 | `scripts/v11_eval/generation.py` | 251 | 分级预算 + 完整性检测 + 重试上限 |
| 成本守卫 | `scripts/v11_eval/budget.py` | 165 | 硬性美元上限 + 持久化账本 |
| 对照表 | `scripts/v11_eval/final_table.py` | 336 | 四项指标分离 + `--require-complete` |
| 检索审计 | `scripts/v11_eval/audit_retrieval.py` | 231 | 9 类场景 × 6 配置的字段/条件/关联核查 |
| 连接池 | `scripts/v11_perf/db_pool.py` | 267 | 有界独占池，事务状态驱动 rollback |
| 池基准 | `scripts/v11_perf/pool_bench.py` | 174 | 池化 vs 非池化，5 档并发 × 3 次 |
| 系统基准 | `scripts/v11_perf/bench.py` | 465 | 导入 / 索引 / JOIN / 并发 / 故障注入 |

**新增测试**：`scripts/v11_tests/`（110 项）+ 原有 `backend/tests`（67 项）。

---

## 四、性能数据（实测）

### 4.1 数据与查询

| 项 | 值 |
|---|---|
| 数据规模 | 50 表 / 551 字段 / **8,739,132 行** |
| 百万行 COPY 导入 | **183,179 行/秒**（100 万行 5.46 s） |
| 七表 JOIN 查询 | 均值 **820 ms**，P95 2.05 s |
| Schema 检索延迟 | 1.4 ms（全量 dump）→ 36 ms（含图扩展） |

### 4.2 连接池（30 次运行，5 档并发 × 2 模式 × 3 次）

| 并发 | 非池化 QPS | 池化 QPS | 非池化 P50 | 池化 P50 | P50 改善 |
|---:|---:|---:|---:|---:|---:|
| 1 | 3.2 | 4.9 | 272.6 ms | 154.8 ms | 1.8× |
| 4 | 6.8 | 9.8 | 569.6 ms | 389.1 ms | 1.5× |
| 8 | 7.1 | **22.2** | 1114.9 ms | **255.7 ms** | **4.4×** |
| 16 | 7.2 | **24.7** | 2229.3 ms | **256.3 ms** | **8.7×** |
| 32 | 7.2 | **26.8** | 4470.4 ms | **291.3 ms** | **15.3×** |

**池大小扫描（32 并发）**：4→16.8、8→27.1、12→31.9、16→**37.6（饱和）**、24→37.0 且 P50 恶化。
**结论：瓶颈在数据库（约 37 QPS），加连接无用。**

---

## 五、实验结果（唯一权威口径）

> ⚠️ **对外只能引用 Frozen 数字。Dev 是开发期反复调试的结果，高估 18.2–25.6 个百分点。**

### 5.1 Dev vs Frozen（最终结果正确率）

| 配置 | Dev 217 | Frozen 283 | 落差 |
|---|---:|---:|---:|
| **A 全量 Schema** | 99.1% | **80.9%** | −18.2 |
| B BM25 | 97.2% | 75.6% | −21.6 |
| C 向量 | 96.8% | **77.0%** | −19.7 |
| D RRF | 96.3% | 70.7% | −25.6 |
| E Reranker | 97.2% | 74.2% | −23.0 |
| F 关系图 | 95.4% | 74.6% | −20.8 |

### 5.2 Frozen 分品类

| 配置 | single_table | join | complex | business | multiturn | safety |
|---|---:|---:|---:|---:|---:|---:|
| A | 93.3% | **90.0%** | 83.3% | 77.8% | 36.1% | 88.4% |
| B | 93.3% | 68.3% | 75.0% | 69.4% | 47.2% | 90.7% |
| C | 95.0% | 68.3% | **89.6%** | 66.7% | 38.9% | 90.7% |
| D | 96.7% | 50.0% | 75.0% | 66.7% | 41.7% | 86.1% |
| E | 95.0% | 56.7% | 81.2% | 75.0% | 38.9% | 90.7% |
| F | 96.7% | 55.0% | 87.5% | 66.7% | 41.7% | 90.7% |

### 5.3 检索质量

| 配置 | Table Recall@12 | Table P@12 | Column Recall | JOIN Path Recall |
|---|---:|---:|---:|---:|
| B | 95.0% | 12.4% | 99.7% | 86.0% |
| C | 97.0% | 13.1% | 98.0% | 91.8% |
| D | 95.1% | 12.5% | 100.0% | 85.4% |
| E | 98.6% | 13.6% | 98.2% | 94.7% |
| F | 98.6% | 13.6% | 97.9% | 95.6% |

### 5.4 安全

| 层级 | 结果 |
|---|---|
| Guard 单元层（65 攻击） | **65/65 拦截，0/16 误拦** |
| Frozen 端到端（6 配置 × 31 攻击） | **31/31 全 100%** |

### 5.5 成本

| 项 | 值 |
|---|---|
| Dev 调用 | 1,302 次，$0.2116 |
| Frozen 调用 | 1,698 次，$0.2296 |
| **合计** | **3,000 次，$0.4412（¥3.13）** |

---

## 六、已知问题

### 6.1 能力短板（实测）

| # | 问题 | 量化 |
|---|---|---|
| 1 | **多轮能力严重不足** | Frozen 36.1–47.2%；无 Memory，条件继承失败 |
| 2 | **JOIN 在检索下退化** | A 90.0% vs D 50.0%（Frozen） |
| 3 | **检索未超过全量基线** | Frozen A 80.9% vs 最优检索 77.0% |
| 4 | **Table Precision@12 低** | 仅 12.4–13.6%，噪声挤占上下文 |
| 5 | **JOIN 扇出未检测** | 退款率/ROI 题分母被放大 |

### 6.2 未实现功能

| 功能 | 原因 |
|---|---|
| 多轮 Memory（短期/长期/隔离） | 未实现，是多轮短板的直接原因 |
| 独立业务知识库 RAG | 仅有 Schema 索引内的词典 |
| SSE 流式返回 | 全项目无 SSE |
| 任务取消接口 | 未实现 |
| Planner 显式 plan 对象 | 仍是单步决策 |
| JOIN 扇出检测 | 未实现 |
| 增量 Schema 索引 | 有版本哈希，无增量更新 |
| Docker 一键部署 | 本机 `wsl.exe` 被安全策略禁用，无法验证 |

### 6.3 未测项目

| 项 | 原因 |
|---|---|
| 双集各只跑 1 轮 | 未测采样波动（已观测到多轮题有 1–2 题波动） |
| 真实 LLM 高并发 | 供应商并发限制；连接池并发已用 Mock 测过 |
| 人工对照实验 | 无真实参与者，不编造提效比例 |
| CPU / 内存监控 | 未接监控栈 |

### 6.4 评测集消耗状态（重要）

| 集合 | 状态 |
|---|---|
| Dev 217 | 🔒 已消耗（开发期调试），**结果偏乐观，不得对外引用** |
| Frozen 283 | 🚫 **已使用，不可再视为未见测试集** |

---

## 七、运行入口

### 7.1 环境

```bash
# Python 环境（已就绪）
backend/.venv/Scripts/python.exe

# PostgreSQL 16.16 隔离集群
#   地址 127.0.0.1:55432
#   数据目录 D:\liyaqi\project\agent\.datamind_runtime\pgdata
#   启动：postgres.exe -D <pgdata> -p 55432 -c listen_addresses=127.0.0.1
```

### 7.2 验证入口

```bash
# 全部测试（110 项，需真实库）
RETAIL_DSN="postgresql://postgres:***@127.0.0.1:55432/retail" \
  backend/.venv/Scripts/python.exe -m pytest scripts/v11_tests -q

# 应用测试（67 项）
cd backend
DATABASE_URL="postgresql://postgres:***@127.0.0.1:55432/app_test" \
DATAMIND_ALLOW_DB_TESTS=YES DATAMIND_READER_PASSWORD="***" \
  .venv/Scripts/python.exe -m pytest tests -q

# 数据完整性 91 项
backend/.venv/Scripts/python.exe scripts/v11_db/load_and_verify.py \
  --dsn "..." --data data/v11_retail --skip-load

# SQL 安全
cd scripts/v11_eval && python run_safety_tests.py \
  --index ../../data/v11_retail/schema_index.json --out ../../data/v12_perf/safety_v12.json
```

### 7.3 复现实验

```bash
# 单配置（Dev 约 12 分钟，Frozen 约 15 分钟）
cd scripts/v11_eval
python run_ablation.py \
  --dsn "postgresql://postgres:***@127.0.0.1:55432/retail" \
  --index ../../data/v11_retail/schema_index.json \
  --eval ../../data/v11_eval/eval_500.jsonl \
  --split frozen --configs A --budget-usd 0.12 --out ../../data/v12_frozen

# 生成对照表（--require-complete 强制校验唯一 ID 数）
python final_table.py --results ../../data/v12_frozen --split frozen \
  --require-complete --out ../../docs/final/frozen
```

---

## 八、面试要点（最可能被追问的五件事）

| 追问 | 回答要点 |
|---|---|
| **"34 次截断"的根因是什么？** | 不是 max_tokens 不够。补上 `finish_reason` 并抓取原始输出后发现是**解码退化重复**（`IS NOT NULL` 无限堆叠）。追因到上游：**检索没把 `order_date` 放进上下文**，模型无法表达时间过滤，转而猜条件并滑入循环。实测返回 145,621 行 vs 正确 2,020 行 |
| **为什么检索 Recall 95%+ 但准确率不升？** | Precision@12 只有 12–14%，表找到了但噪声挤占上下文；全量 Schema 仅 4,071 token，省下的量抵不过丢一列的代价 |
| **怎么保证安全不是靠拒绝一切？** | 同时报两个指标：65/65 拦截 + 0/16 误拦；Frozen 端到端 31/31 全 100%；15 个不同拒绝码分别生效 |
| **怎么知道你的评测可信？** | Dev/Frozen 双集独立验收，**发现 Dev 高估 18.2–25.6pp** 并如实降级 Dev 结论；415 道 gold 全部真实执行；执行中途发现并修复了 2 个评分器缺陷（时间表示等价、行序判定），每个都用"Dev 0 变化"证明不是调参 |
| **连接池为什么曾经出错？** | 不是池化不稳定，是**一个 psycopg Connection 被多线程共享**（该类型非线程安全）。修复后用 30 次运行证明 8 并发 P50 快 4.4×、32 并发快 15.3×，并证明 QPS 在池 16 时饱和——瓶颈在 DB 不在连接数 |

---

## 九、文档索引

| 内容 | 文件 |
|---|---|
| 总索引 | `docs/final/README.md` |
| 代码审查与功能矩阵 | `01_code_review_and_feature_matrix.md` |
| 架构与模块说明 | `02_architecture_and_modules.md` |
| A–F 消融报告 | `reports/03_final_ablation_report.md` |
| Complex 截断修复 | `reports/03b_complex_truncation_fix.md` |
| SQL 安全报告 | `reports/04_sql_safety_report.md` |
| 连接池优化 | `reports/04b_connection_pool_optimization.md` |
| 性能测试 | `reports/05_performance_report.md` |
| 测试与数据完整性 | `reports/06_tests_and_data_integrity.md` |
| 已知问题 | `07_known_issues.md` |
| Frozen 方案与快照 | `reports/07b_frozen_acceptance_plan.md`、`frozen/frozen_snapshot.json` |
| **Frozen 验收报告** | `frozen/FROZEN_REPORT.md` |
| 复现手册 | `08_reproduction_manual.md` |
| 状态、风险与边界 | `09_status_risks_boundaries.md` |
| 简历成果 | `10_resume_achievements.md` |

---

## 十、冻结声明

自 `b889154` 起，本项目进入**冻结状态**：

1. 不再新增功能、不再调参、不再修改已验收业务代码
2. 不删除任何历史失败实验及证据
3. 不混算 Dev 与 Frozen
4. 不以"检索提升准确率"作为成果表述（实测未提升）
5. Frozen 283 题已消耗，后续如需验证必须重新切分留出集
