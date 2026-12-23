# DataMind — 可信 Text-to-SQL 数据分析 Agent

面向企业结构化业务数据的**可信 Text-to-SQL 分析 Agent**。项目基于 FastAPI + PostgreSQL + SQLGlot + React 构建（未引入 LangChain / LangGraph / 向量数据库 / 微服务等重型框架），聚焦五个核心工程问题：

1. **复杂 Schema 下的多表 SQL 生成**：支持多表 `JOIN`、CTE、子查询与窗口函数，请求级实时构建权限内建的 Schema 上下文。
2. **纵深 SQL 安全执行**：不依赖模型自觉，通过 SQLGlot 全 AST 校验 + 只读数据库账号 + `statement_timeout` + 行数硬上限实现多层防御。
3. **结果可信性与防幻觉**：引入结构化数值证据绑定（Evidence Gate）与错误分类定向纠错（Repair），阻止模型在报告中引用未经 SQL 查询支撑的数值。
4. **可审计、可复现的量化评测**：严格区分 Dev 与 Frozen 留出集，记录全部原始运行日志与负向实验结论，杜绝自我欺骗式刷分。
5. **数据库与并发性能工程**：874 万行确定性电商数仓验证、PostgreSQL 百万行导入与连接池并发瓶颈定位。

---

## 系统架构

![DataMind 架构图](docs/final/diagrams/architecture_final.svg)

> 生成管线与输出截断治理见 [pipeline_v12.svg](docs/final/diagrams/pipeline_v12.svg)，详细模块说明见 [02_architecture_and_modules.md](docs/final/02_architecture_and_modules.md)。

### 技术栈

- **后端**：Python + FastAPI + SQLModel / SQLAlchemy + PostgreSQL 16 + SQLGlot + OpenAI 兼容 LLM API
- **前端**：React + TypeScript + Vite + Tailwind CSS + shadcn/ui + TanStack Router / Query
- **评测与基准**：Pytest + 确定性数据生成器 + AST 安全测试套件 + 多轮配对消融框架

---

## 核心能力与工程亮点

- **统一多表 Agent 链路**：将离线评测侧的 Schema 检索器与多表安全器整合进 `backend/app`，按数据集表数自动分流（单表走 `sql_guard.py` 保持零回归，多表走 `multi_table_guard.py`），支撑 `JOIN` / CTE / 子查询 / 窗口函数。
- **三层 SQLGlot AST 安全防御**：采用“语句形状白名单 + 别名感知标识符解析 + 全树遍历”，覆盖 DML/DDL、多语句注入、跨 Schema、未授权列、敏感 PII 列、危险函数、文件读取、笛卡尔积等 **15 类拒绝码**。
- **输出截断根因治理**：通过补齐 `finish_reason` 观测，将“34 次复杂题输出截断”追溯到上游检索缺失时间列导致的解码退化循环；通过时间列强制注入 + 分级输出预算（400/700/1200）+ 五类完整性门禁 + 有限重试，实现 **0 截断**。
- **结构化数值证据门控**：将 SQL 返回的数值与维度/指标上下文绑定，拦截未查询的编造数值；冻结后进一步定位并修复了“问题阈值被误当待核验事实”与“多指标查询丢弃非末尾列”两项实现缺陷（见 [DEFECT_FIX_REPORT.md](docs/final/eval_freeze/DEFECT_FIX_REPORT.md)）。
- **多轮会话记忆、SSE 流式输出与自动图表（V1.3）**：支持按 `session_id` 持久化结构化多轮记忆（自动按字符预算压缩旧轮次、严格隔离用户与数据集、过滤失败轮次）；提供 `POST /api/v1/datasets/{id}/agent/ask/stream` 实时推送规划/SQL/预算事件并支持客户端断开取消；在线 `RunBudget` 护栏按 Token / 估算成本 / 耗时硬限制熔断失控循环；Agent 查询结果自动生成柱状图/折线图配置。
- **连接池并发优化与瓶颈定位**：定位并修复 `psycopg` 单连接多线程共享问题，实现有界独占连接池；通过池大小扫描证明系统在数据库侧约 **37 QPS** 处饱和，盲目增大连接池反而恶化 P50。

---

## 核心实测数据（权威口径）

> **口径原则**：对外仅引用独立留出集（Frozen）与冻结评测数据；仓库内两套评测体系（50 表离线数仓评测 vs 线上 HTTP Agent 端到端评测）严格分开统计，所有负向结果均如实保留。

### 1. 离线 50 表数仓评测（V1.2 Frozen 283 题）

在 **50 表 / 551 字段 / 8,739,132 行**电商零售数仓（91/91 数据一致性不变量全通过）上，按模板家族切分 Dev (217) / Frozen (283) 零泄漏验证，共 3,000 次真实模型调用（总成本 `$0.4412`）：

| 配置 | 说明 | Frozen 283 正确率 | 上下文 Token | Table Recall@12 | 攻击拦截 (Frozen) | 截断次数 |
|---|---|---:|---:|---:|---:|---:|
| **A (全量 Schema)** | 全量表结构基线 | **80.9%** | 6,545 | — | 31/31 (100%) | 0 |
| B (BM25) | 词法检索 | 75.6% | 1,075–1,364 | 95.0% | 31/31 (100%) | 0 |
| **C (向量)** | 哈希向量检索 | **77.0%** | 1,075–1,364 | 97.0% | 31/31 (100%) | 0 |
| D (RRF) | BM25 + Vector 融合 | 70.7% | 1,075–1,364 | 95.1% | 31/31 (100%) | 0 |
| E (Reranker) | 混合检索 + 重排 | 74.2% | 1,075–1,364 | 98.6% | 31/31 (100%) | 0 |
| F (Schema Graph) | 混合检索 + 关系图 | 74.6% | 1,075–1,364 | 98.6% | 31/31 (100%) | 0 |

- **关键发现（负向结论）**：Schema 检索将上下文压缩 **79–84%**，但在 50 表（全量 ~4k token）规模下**准确率始终未超过全量基线**（80.9% vs 77.0%），且 Dev 集普遍高估 Frozen 集 **18.2–25.6 个百分点**。
- **SQL 安全单元层**：Guard 单元层 **65/65 攻击全部拦截（100%）**，**16/16 合法复杂查询零误拦（0%）**。

### 2. 线上 HTTP Agent 端到端消融（50 题 × 4 配置 × 3 轮 = 600 次真实请求）

通过真实 FastAPI 接口 `/api/v1/datasets/{id}/agent/ask` 评测（20 Dev / 30 Frozen，配对置信区间检验，总成本 `$1.24`）：

| 配置 | 3 轮均值 | 波动区间 | 相对 `full` 配对差 (95% CI) | 运行成功率 (3 轮) | 平均 Token |
|---|---:|---|---|---:|---:|
| `full`（默认全量 + 纠错 + 证据门） | **50.7%** | 46–54% | — | 70.7% | 8,584 |
| `bm25`（BM25 检索） | 27.3% | 26–28% | −23.3pp [`−31.9, −14.8`]（显著） | 71.3% | 6,369 |
| `norepair`（关闭纠错） | 48.7% | 46–50% | −2.0pp [`−7.1, +3.1`]（不显著） | 71.3% | 7,583 |
| `noeviden`（关闭证据门） | **69.3%** | 64–72% | +18.7pp [`+11.2, +26.2`]（显著） | **97.3%** | 6,979 |

- **根因定位**：
  - `bm25` 退化并非 Top-K 不足，而是中文问句分词与英文 `snake_case` 字段名**零重叠**，得分全为 0 导致退化为仅保留主表。
  - `full` 低于 `noeviden` 并非证据校验方向错误，而是两项确定性实现缺陷（将问句中的比较阈值如 `1500` 当成待核验事实；多指标查询只登记最后一列），导致 41 次拦截中 32 次 SQL 结果本身完全正确。两项缺陷已在冻结后修复并通过 78 项回归测试（不篡改历史冻结分数）。

### 3. V1.3 增量实测（多轮 Memory 消融 + 证据门控修复后复测）

在不改动任何 V1.2 冻结档案的前提下，通过真实 HTTP 接口完成两组 V1.3 增量验证（详见 [V13_EVAL_REPORT.md](docs/final/v13_eval/V13_EVAL_REPORT.md)）：

- **多轮 Memory 消融（12 组两轮追问，冻结 `grader.py` 判分）**：
  - `no_memory`：**0 / 12（0.0%）**，P50 2,176 ms，平均 7,189 tokens
  - `with_memory`（共享 `session_id`）：**8 / 12（66.7%，+66.7pp）**（有效入记忆轮次 **8 / 10 = 80.0%**），P50 2,167 ms，平均 7,624 tokens（+6.1%）
- **证据门控修复后 50 题复测（`full_postfix` vs `noeviden`，1 轮）**：
  - `unverified_numbers` 拦截从修复前 **13.7 次 / 50 题**降至 **1 次 / 50 题（−92.7%）**，**0 条正确 SQL 被证据门误杀**；
  - `full` 与 `noeviden` 的差距从 **−18.7pp** 收窄至 **−4.0pp**（52.0% vs 56.0%）；`having` 类由 50.0% 升至 **83.3%**，`multistep` 类由 27.0% 升至 **54.5%**。

### 4. 数据与性能基准

| 基准项 | 实测结果 | 说明 |
|---|---|---|
| 百万行 COPY 导入 | **183,179 行/秒** | 100 万行耗时 5.46 s |
| 874 万行七表 JOIN | 均值 **820 ms**，P95 **2.05 s** | PostgreSQL 16.16 本地实测 |
| 连接池 8 并发 | QPS **7.1 → 22.2（3.1×）**，P50 **1114.9 → 255.7 ms（4.4×）** | Mock LLM (120 ms) 固定延迟 |
| 连接池 32 并发 | QPS **7.2 → 26.8（3.7×）**，P50 **4470.4 → 291.3 ms（15.3×）** | 池大小=16 时 DB 饱和于 37.6 QPS |

---

## 仓库结构

```text
.
├── backend/
│   ├── app/
│   │   ├── agent/          # Agent 编排器、Planner、Tools、定向纠错、数值证据绑定、报告校验
│   │   ├── api/routes/     # FastAPI 路由（datasets / agent / knowledge / auth / users）
│   │   ├── core/           # sql_guard、multi_table_guard、LLM 客户端、只读数据库连接
│   │   ├── schema/         # 请求级 DatasetSchema 构建与检索器（full/bm25/vector/rrf）
│   │   └── alembic/        # 数据库迁移脚本
│   ├── evals/              # 线上 Agent 端到端评测、冻结评分器（grader.py）与专项回归测试
│   └── tests/              # 原有后端单元测试
├── frontend/
│   └── src/                # React + TypeScript 前端（数据集管理、分析工作台、Agent 运行轨迹）
├── scripts/
│   ├── v11_db/             # 50 表电商数仓生成器、91 项一致性校验、三级 Schema 索引、评测集构建
│   ├── v11_eval/           # A-F 消融执行器、结果比对、输出治理、成本守卫、安全测试
│   ├── v11_perf/           # 有界独占连接池、并发基准与系统性能压测
│   └── v11_tests/          # 110 项数据/检索/安全/连接池自动化测试
└── docs/
    └── final/              # 完整技术档案、架构图、消融与冻结报告、复现手册
```

---

## 快速验证与本地运行

> 本地环境基于 Python + 独立 PostgreSQL 16 集群验证（Docker Compose 配置已保留，但未在本机验证）。完整环境搭建步骤见 [08_reproduction_manual.md](docs/final/08_reproduction_manual.md)。

### 1. 运行自动化测试

```bash
# 线上 Agent 评测与回归套件（含评分器正反例与证据缺陷回归，74 passed）
cd backend
.venv/Scripts/python.exe -m pytest evals/ -q

# 后端应用单元测试（需配置测试库与只读账号）
DATABASE_URL="postgresql://postgres:<password>@127.0.0.1:55432/app_test" \
DATAMIND_ALLOW_DB_TESTS=YES \
DATAMIND_READER_PASSWORD="<reader_password>" \
  .venv/Scripts/python.exe -m pytest tests/ -q

# V1.1/V1.2 数据、检索、安全与连接池测试（110 passed）
cd ..
RETAIL_DSN="postgresql://postgres:<password>@127.0.0.1:55432/retail" \
  backend/.venv/Scripts/python.exe -m pytest scripts/v11_tests -q
```

### 2. 启动后端与前端开发服务

```bash
# 后端（在 backend/ 目录下）
.venv/Scripts/uvicorn.exe app.main:app --reload --port 8000

# 前端（在 frontend/ 目录下）
npm install && npm run dev
```

---

## 已知边界与未实现项

为保证工程透明度，以下能力明确标注为**当前未实现或受限**（详见 [07_known_issues.md](docs/final/07_known_issues.md)）：

- **V1.3 评测样本规模与 Prompt 遗留**：多轮消融（12 题）与证据门控复测（50 题）均为单轮实测；复测中同时暴露 `planner.py` 仍残留历史单表约束文本“禁止 JOIN”，导致 `join3` 类别出现 12–14 次 `no_query_result`，列为下一步优先修复项。
- **权限粒度**：支持表级 + 列级授权与敏感列拦截，暂不支持行级权限（RLS）。
- **独立业务知识库 RAG**：当前仅包含 Schema 索引内置业务词典，无独立文档 RAG 链路。
- **并发压测口径**：连接池并发测试使用固定 120 ms Mock LLM，测的是调度与数据库行为，非真实 LLM 供应商吞吐。

---

## 核心文档索引

| 文档 | 内容说明 |
|---|---|
| [00_PROJECT_DOSSIER_V1.2.md](docs/final/00_PROJECT_DOSSIER_V1.2.md) | 项目总技术档案（架构、核心模块、性能与 Frozen 权威数据一册读完） |
| [FINAL_INTEGRATION_REPORT.md](docs/final/integration/FINAL_INTEGRATION_REPORT.md) | 主链路整合报告（两套 SQL 系统统一、多表能力与安全验证） |
| [FINAL_EVAL_REPORT.md](docs/final/eval_freeze/FINAL_EVAL_REPORT.md) | 50 题 × 3 轮端到端扩展评测与冻结报告（含配对 CI 与负结论分析） |
| [DEFECT_FIX_REPORT.md](docs/final/eval_freeze/DEFECT_FIX_REPORT.md) | 冻结后证据门控 P0 缺陷修复与回归验证报告 |
| [V13_EVAL_REPORT.md](docs/final/v13_eval/V13_EVAL_REPORT.md) | V1.3 增量评测报告（多轮 Memory 消融 + 证据门控修复后 50 题复测） |
| [04_sql_safety_report.md](docs/final/reports/04_sql_safety_report.md) | SQLGlot AST 多表安全校验设计与 65 项攻击测试报告 |
| [04b_connection_pool_optimization.md](docs/final/reports/04b_connection_pool_optimization.md) | 连接池并发排错、30 轮压测与数据库瓶颈定位报告 |
| [07_known_issues.md](docs/final/07_known_issues.md) | 22+ 项真实缺陷记录、未实现功能与能力边界清单 |
| [08_reproduction_manual.md](docs/final/08_reproduction_manual.md) | 完整手工部署与实验复现手册 |

## License

MIT License (see [LICENSE](LICENSE)).
