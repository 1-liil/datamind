# DataMind

DataMind 是一个面向结构化业务数据的 Text-to-SQL 分析 Agent，基于 FastAPI、PostgreSQL、SQLGlot 和 React 实现，没有引入 LangChain、LangGraph 或向量数据库等外部编排框架。

项目主要关注四个实际落地问题：多表 SQL 生成、执行期安全拦截、报告数值防幻觉，以及可复现的量化评测。

![Architecture](docs/final/diagrams/architecture_final.svg)

## 主要功能

- **多表 SQL 分析**：根据数据集形态自动分流——单表走原有 `sql_guard.py`，多表走 `multi_table_guard.py`，支持 `JOIN`、CTE、子查询和窗口函数。
- **SQL 安全校验**：用 SQLGlot 解析完整 AST，结合语句形状白名单、别名感知标识符解析和敏感列过滤，配合 PostgreSQL 只读账号与 `statement_timeout` 做执行限制。
- **数值证据校验与定向纠错**：在 Agent 输出结论前核对回答中的数字是否能追溯到本轮 SQL 结果；SQL 执行失败时按错误类型返回候选列或关联键提示，安全拒绝不重试。
- **多轮会话与流式交互**：通过 `session_id` 保存结构化轮次摘要（超长时自动压缩旧轮次、过滤失败轮次）；提供 `/agent/ask/stream` SSE 接口实时推送执行步骤与 Token/成本消耗，客户端断开时中止后台任务；支持在线 Token/成本/耗时预算限制与结果自动出图。

## 评测与基准

仓库包含两套独立评测：离线 50 表电商数仓评测（`scripts/v11_*`）和线上 FastAPI 接口端到端评测（`backend/evals/`）。对外只统计留出集或冻结口径，负面结果照实保留。

### 1. 离线 50 表数仓（V1.2 Frozen 283 题）

测试库为 50 表 / 551 字段 / 8,739,132 行确定性生成数据（91 项外键与会计不变量全通过）。评测集按模板家族切分 Dev (217) / Frozen (283) 避免泄漏，共运行 3,000 次真实模型调用（总费用 `$0.44`）。

| 配置 | Frozen 283 正确率 | Prompt Token | Table Recall@12 | Frozen 攻击拦截 | 截断次数 |
|---|---:|---:|---:|---:|---:|
| A 全量 Schema | 80.9% | 6,545 | — | 31/31 | 0 |
| B BM25 | 75.6% | 1,075–1,364 | 95.0% | 31/31 | 0 |
| C 哈希向量 | 77.0% | 1,075–1,364 | 97.0% | 31/31 | 0 |
| D RRF | 70.7% | 1,075–1,364 | 95.1% | 31/31 | 0 |
| E Reranker | 74.2% | 1,075–1,364 | 98.6% | 31/31 | 0 |
| F Schema Graph | 74.6% | 1,075–1,364 | 98.6% | 31/31 | 0 |

几个实测结论：
- 检索把上下文压缩了约 80%，但在 50 表（全量约 4k token）规模下准确率始终低于全量基线；同时 Dev 集普遍高估 Frozen 18–25 个百分点。
- Guard 单元层在 65 项攻击用例上全部拦截，16 项合法复杂查询 0 误拦。
- 早期 34 次复杂题输出截断排查后发现根因是检索漏注入时间列导致模型解码循环，补齐时间列注入与完整性重试后截断归零。

### 2. 线上 HTTP Agent 评测（4 表数据集）

**V1.2 冻结基线（50 题 × 4 配置 × 3 轮 = 600 次真实 HTTP 请求）：**

| 配置 | 3 轮均值 | 相对 `full` 配对差 (95% CI) | 运行成功率 | 平均 Token |
|---|---:|---|---:|---:|
| `full` | 50.7% | — | 70.7% | 8,584 |
| `bm25` | 27.3% | −23.3pp [`−31.9, −14.8`] | 71.3% | 6,369 |
| `norepair` | 48.7% | −2.0pp [`−7.1, +3.1`] | 71.3% | 7,583 |
| `noeviden` | 69.3% | +18.7pp [`+11.2, +26.2`] | 97.3% | 6,979 |

- `bm25` 掉分是因为中文问句分词与英文 `snake_case` 字段名零重叠，导致退化为只保留主表。
- `full` 低于 `noeviden` 定位出两处实现缺陷：问题中的比较阈值（如 `> 1500`）被当成待核验事实，以及多指标查询只登记了最后一列。

**V1.3 修复后增量验证（不修改原有冻结数据）：**
- **证据门控复测（50 题 1 轮）**：修复上述两处缺陷后，`unverified_numbers` 拦截从平均 13.7 次 / 50 题降到 1 次 / 50 题（0 条正确 SQL 被误杀）；`having` 题型从 50.0% 升至 83.3%，`multistep` 从 27.0% 升至 54.5%，`full` 与 `noeviden` 差距收窄至 52.0% vs 56.0%。
- **多轮 Memory 消融（12 组两轮追问）**：不带 `session_id` 第 2 轮正确率 0/12（0%），开启 `session_id` 后升至 8/12（66.7%，有效入记忆轮次 8/10 = 80.0%），P50 耗时基本持平（2,167 ms vs 2,176 ms），Token 增加 6.1%。

### 3. 数据库与连接池基准

- PostgreSQL 16 百万行 COPY 导入：183,179 行/秒（100 万行 5.46 s）。
- 874 万行库七表 JOIN：均值 820 ms，P95 2.05 s。
- 有界独占连接池（Mock LLM 120 ms 固定延迟）：8 并发 QPS 7.1 → 22.2，32 并发 P50 4,470 ms → 291 ms；池大小扫到 16 时数据库饱和于 ~37.6 QPS，继续加连接 P50 反而恶化。

## 目录结构

```text
backend/
├── app/agent/       # AgentHarness、Planner、Tools、Memory、Budget、Repair、Evidence
├── app/api/routes/  # FastAPI 路由（datasets / agent / knowledge / auth）
├── app/core/        # sql_guard、multi_table_guard、chart_builder、只读数据库连接
├── app/schema/      # 请求级 Schema 构建与检索
└── evals/           # 冻结评分器、端到端消融与回归测试
frontend/src/        # React + TypeScript 分析工作台（SSE 轨迹、多轮会话、图表）
scripts/             # 50 表数仓生成、离线消融、安全测试与连接池压测
docs/final/          # 技术档案、架构图、消融报告与复现手册
```

## 本地运行与测试

详细环境准备见 [docs/final/08_reproduction_manual.md](docs/final/08_reproduction_manual.md)。

```bash
# 运行离线单元测试（不依赖数据库）
cd backend
DATAMIND_READER_PASSWORD=dummy uv run pytest \
  evals/test_grader.py \
  evals/test_evidence_defects.py \
  evals/test_p1_evidence.py \
  evals/test_v13_memory_sse_budget.py -q

# 数据库迁移并启动后端
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8000

# 启动前端开发服
cd ../frontend
bun install && bun run dev
```

## 已知限制

- 权限只做到表级和列级授权，暂不支持行级权限（RLS）。
- 知识库表与路由已存在，但尚未接入 Agent 作为独立业务指标 RAG。
- 连接池压测使用的是固定延迟 Mock 模型，反映的是数据库和连接调度行为，不代表外部 LLM 供应商吞吐。
- 本地 Docker Compose 未在 Windows 环境下验证，当前以独立 PostgreSQL + 本地进程方式运行。

## 相关文档

- [技术档案（V1.2）](docs/final/00_PROJECT_DOSSIER_V1.2.md)
- [主链路整合报告](docs/final/integration/FINAL_INTEGRATION_REPORT.md)
- [50 题冻结评测报告](docs/final/eval_freeze/FINAL_EVAL_REPORT.md)
- [证据门控缺陷修复报告](docs/final/eval_freeze/DEFECT_FIX_REPORT.md)
- [V1.3 增量评测报告](docs/final/v13_eval/V13_EVAL_REPORT.md)
- [SQL 安全测试报告](docs/final/reports/04_sql_safety_report.md)
- [连接池优化报告](docs/final/reports/04b_connection_pool_optimization.md)
- [已知问题清单](docs/final/07_known_issues.md)

## License

MIT
