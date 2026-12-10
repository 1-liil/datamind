# V1.0 代码审查报告与功能矩阵

生成时间：2026-12-10
审查对象：`full-stack-fastapi-template` @ `master`
审查基线 commit：`743c950`（在 `3e9e032` 之上仅做环境兼容修复）
审查方式：逐文件阅读源码 + 实际执行测试，不以文档或历史描述为依据。

---

## 1. 代码版本与工作目录核实

| 项 | 实际值 |
|---|---|
| 项目目录 | `D:/liyaqi/project/agent/full-stack-fastapi-template` |
| Git 分支 | `master` |
| HEAD commit | `3e9e032 feat(agent): implement safe SQL execution and verified analytics` |
| 审查基线 commit | `743c950 chore(env): use pgcrypto gen_random_uuid instead of uuid-ossp in migrations` |
| 未提交改动 | 11 项（1 个 M `.gitignore`、M `compose.override.yml`、M `frontend/src/routes/_layout/analysis.tsx`，其余为未跟踪的 `backend/evals/` 与 `frontend/src/components/analysis/`） |
| 后端代码规模 | `backend/app/` 共 4702 行（agent 1582 行、core 639 行、routes 2034 行、models 430 行） |
| Python | 3.14.7（`backend/.venv`，新建，与 `pyproject.toml` 的 `requires-python = ">=3.14"` 一致） |

### 1.1 关键环境事实（影响后续所有实验）

- **Docker 守护进程不可用**：Docker Desktop 的后端依赖 `wsl.exe`，而 `wsl.exe` 被本机安全策略（Program Blacklist）禁止启动。实测 `docker ps` 全部报 `failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`，Docker Desktop 日志记录 `backend exited before becoming ready: exit status 5`。
- **替代方案**：使用 conda-forge 的独立 PostgreSQL 16.16，运行在 `127.0.0.1:55432`，数据目录 `D:/liyaqi/project/agent/.datamind_runtime/pgdata`。该实例为**全新独立集群**，不连接、不写入任何现有业务库，满足"禁止污染现有业务数据"的约束。
- **迁移兼容修复**：本地 PG 构建不提供 `uuid-ossp` contrib 扩展，迁移 `d98dd8ec85a3` 中 5 处 `uuid_generate_v4()` 已改为等价的 `gen_random_uuid()`（PG13+ 内置，行为一致）。此改动为环境适配，不改变业务语义。

---

## 2. 原有测试实际执行结果

### 2.1 应用测试 `backend/tests/`

```
cd backend
DATABASE_URL=postgresql://postgres:***@127.0.0.1:55432/app_test \
DATAMIND_ALLOW_DB_TESTS=YES \
.venv/Scripts/python.exe -m pytest tests -q --junitxml=../docs/final/evidence/baseline_pytest_tests.xml
```

| 指标 | 实测值 |
|---|---|
| 通过 | **67** |
| 失败 | **0** |
| 耗时 | **7.54 s** |
| 警告 | 50（均为 JWT 密钥长度过短的 `InsecureKeyLengthWarning`，来自上游模板的测试用短 key） |
| 证据 | `docs/final/evidence/baseline_pytest_tests.xml` |

### 2.2 Agent 评测测试 `backend/evals/`

```
.venv/Scripts/python.exe -m pytest evals -q --junitxml=../docs/final/evidence/baseline_pytest_evals.xml
```

| 指标 | 实测值 |
|---|---|
| 通过 | **42** |
| 失败 | **4** |
| 耗时 | **19.10 s** |
| 证据 | `docs/final/evidence/baseline_pytest_evals.xml` |

4 个失败全部来自 `evals/test_agent_pipeline_db_v1.py::AgentRealDatabaseIntegration`，原因是该测试把连接地址**硬编码**为 `localhost:5432`，而本机 5432 端口没有服务：

```
sqlalchemy.exc.OperationalError: connection to server at "127.0.0.1", port 5432 failed: Connection refused
```

失败用例：
- `test_r01_real_tool_to_harness_country_finish`
- `test_recovery_from_rewrite_to_success`
- `test_s10_real_tool_to_harness_report_guard`
- `test_sql_guard_rewrite_and_unauthorized_access`

结论：这 4 项属于**代码存在但未经验证**，不是功能缺陷。它们依赖的历史数据集 UUID（`b74624dc…`、`09a38adc…`）在本机数据库中也不存在。

### 2.3 合计

`tests` + `evals` 共可收集 **113** 项，基线 **109 通过 / 4 失败 / 26.64 s**。

> 注：任务书中提到的"46 项自动化测试"与本次实测的 113 项不一致。实测口径更完整（`tests/` 67 项 + `evals/` 46 项），后续统一以 113 项为准。

---

## 3. 功能矩阵

状态定义：
- **已实现**：代码存在，且本次已通过真实执行验证。
- **部分实现**：代码存在并可用，但能力范围明显窄于目标。
- **未实现**：目标能力在代码中不存在。
- **代码存在但未验证**：代码存在，但本次环境无法真实执行或缺少可复现验证。

### 3.1 数据接入与数据集管理

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| CSV 导入 | 已实现 | `routes/datasets.py:455 import_dataset` | `pandas.read_csv(encoding="utf-8-sig")` |
| XLSX 导入 | 已实现 | `routes/datasets.py:455` | `pandas.read_excel(engine="openpyxl")` |
| 类型推断 | 部分实现 | `routes/datasets.py:222 infer_column_type` | 仅映射 bool/int/float/datetime/object，由 pandas dtype 决定，无业务含义推断 |
| 导入规模限制 | 已实现 | `routes/datasets.py:547` | **硬限制 30000 行 / 50 列 / 5MB**，与"百万级记录"目标直接冲突 |
| 数据集 CRUD | 已实现 | `routes/datasets.py:78-220` | 含 owner 隔离 |
| 导入进度 | 未实现 | — | 同步阻塞导入，无进度上报，无 SSE |
| 多表数据集 | 未实现 | — | 单 CSV → 单表 `analytics.ds_<uuid hex>` |
| 列名规范 | 部分实现 | `routes/datasets.py:559` | 正则 `[A-Za-z_][A-Za-z0-9_]{0,62}`，中文列名会被拒绝 |

### 3.2 Schema 索引与检索

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| 表级 Schema | 部分实现 | `agent/tools.py:43 get_schema` | 只取单表 `columns(name,type)`，无表描述 |
| 字段级 Schema | 已实现 | `agent/tools.py:77` | 字段名 + PG 类型 |
| 关系级 Schema | 未实现 | — | 无外键/关系抽取 |
| 关键词检索（BM25） | 未实现 | — | 无倒排索引 |
| 向量检索 | 未实现 | — | 无 embedding、无 pgvector |
| RRF 融合 | 未实现 | — | — |
| Reranker | 未实现 | — | — |
| Schema Graph / 多跳 JOIN | 未实现 | — | — |
| 字段别名 / 中文业务名 | 未实现 | — | — |
| Schema 版本管理 / 增量更新 | 未实现 | — | 每次 `get_schema` 现场 `inspect` |
| 检索结果权限过滤 | 部分实现 | `agent/tools.py:34 _load_dataset` | 数据集级 owner 校验存在；表/字段级过滤无从谈起（单表） |

### 3.3 Agent 执行

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| Planner–Harness 分离 | 已实现 | `agent/orchestrator.py:73`、`agent/planner.py:21` | 职责清晰 |
| 有界执行循环 | 已实现 | `orchestrator.py:108` | `max_steps=10`、`max_sql_calls=6` |
| 意图识别 / 任务拆解 | 未实现 | — | Planner 是单步决策器，无显式 plan 对象 |
| 工具注册机制 | 未实现 | — | 硬编码 3 个动作 `get_schema / execute_sql / finish`，`Action` 为 `Literal` |
| 工具集合 | 部分实现 | `orchestrator.py:17` | 仅 3 个；缺 `search_schema`、`search_business_knowledge`、`validate_result`、`calculate_metrics`、`generate_chart` |
| 动态调整计划 | 部分实现 | `orchestrator.py:287` | 依据上一轮结果继续循环，但无 plan 状态机 |
| Token 预算 | 未实现 | — | 无累计 token 上限，无成本守卫 |
| 任务超时 | 未实现 | — | 无 wall-clock 超时 |
| 取消执行 | 未实现 | — | 同步阻塞，无取消通道 |
| 失败原因记录 | 已实现 | `orchestrator.py:97 fail` | 错误码 + safe_message |
| 执行轨迹 | 已实现 | `orchestrator.py:36 StepTrace` | 含 planner 耗时、工具耗时、token |
| 工具参数校验 | 部分实现 | `orchestrator.py:247` | 仅长度/空值，无 JSON Schema 级校验 |

### 3.4 SQL 纠错

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| 自动纠错 | 部分实现 | `orchestrator.py:328`、`agent/tools.py:148` | 仅 `execution_failed` / `sql_rewrite_required` 可重试 |
| 错误分类 | 部分实现 | `agent/tools.py:148` | 仅按错误字符串前缀分 3 类（语法/未知列/不支持语法），未覆盖类型不匹配、聚合错误、JOIN 错误、超时、权限 |
| 定向修复上下文 | 未实现 | — | 见下方"关键缺陷" |
| 安全拒绝不可绕过 | 已实现 | `orchestrator.py:324` | `validation_failed` 直接终止，不重试 |
| 纠错指标记录 | 部分实现 | `orchestrator.py:162 record` | 有 attempted_sql / 重试次数，无"分类 → 定向"对照 |

### 3.5 SQL 安全与执行

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| SQLGlot AST 解析 | 已实现 | `core/sql_guard.py:78` | `sqlglot.parse(read="postgres")` |
| 单条只读查询 | 已实现 | `sql_guard.py:90` | `len(statements) != 1` 拒绝 |
| 全量 AST 校验（非首关键字） | 已实现 | `sql_guard.py:103 tree.walk()` | 白名单节点校验，比首关键字检查严格 |
| 子查询 / CTE / UNION | 部分实现 | `sql_guard.py:99` | **主动禁止**（`find_all(exp.Select)` 必须为 1） |
| 只读数据库账号 | 已实现 | `core/readonly_db.py` | 独立 `datamind_reader` 账号 + `default_transaction_read_only=on` |
| 只读事务 | 已实现 | `routes/datasets.py:846` | `SET TRANSACTION READ ONLY` |
| statement_timeout | 已实现 | `readonly_db.py:31`、`datasets.py:850` | 3000ms |
| 返回行数限制 | 已实现 | `sql_guard.py:9` | `MAX_RESULT_ROWS = 100`，自动注入 LIMIT |
| 表级授权 | 已实现 | `sql_guard.py:120` | 表名必须等于 `analytics.ds_<uuid>`，且无别名 |
| 字段级授权 | 已实现 | `sql_guard.py:135` | 字段必须在 `allowed_columns ∪ output_aliases` |
| 危险函数拦截 | 已实现 | `sql_guard.py:107` | 白名单节点，`pg_sleep` 等不在白名单即拒绝 |
| CTE 别名 / schema 限定名边界 | 部分实现 | `sql_guard.py:141` | 因禁 CTE，相关解析边界未覆盖 |
| lock_timeout / 并发 / 内存限制 | 未实现 | — | 仅 statement_timeout |
| 审计日志 | 部分实现 | `models.py:328 AgentRun` | 记录 question/answer/traces；无拒绝原因分类字段，无独立审计表 |
| 提示注入防护 | 部分实现 | `planner.py:172` | 仅在 Prompt 中声明"数据不可信"，无程序化隔离 |

### 3.6 结果可信性

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| 确定性计算（两月销售额） | 已实现 | `agent/analysis_evidence.py` | `Decimal` 计算，两位小数 |
| 与总额对账 | 已实现 | `analysis_evidence.py:153` | 维度分组之和必须精确等于整体 |
| 报告数字可追溯 | 部分实现 | `agent/report_validator.py` | 仅覆盖"2 个月 + region/category/channel"单一场景 |
| JOIN 扇出检测 | 未实现 | — | 无 JOIN 即无扇出检测 |
| NULL / 分母为零处理 | 部分实现 | `analysis_evidence.py:41` | 分母为 0 返回 None；NULL 处理仅限金额字段 |
| 澄清 / 拒答 | 部分实现 | `orchestrator.py:201` | 无查询结果时不能 finish；但无可回答性判定 |
| 报告验证覆盖面 | **严重受限** | `report_validator.py:33` | 参见下方关键缺陷 |

### 3.7 前端与工程化

| 能力 | 状态 | 代码位置 | 说明 |
|---|---|---|---|
| 数据集列表/上传 | 已实现 | `routes/_layout/datasets.tsx` | — |
| 对话式问数 | 已实现 | `routes/_layout/analysis.tsx` | 872 行 |
| 执行记录展示 | 已实现 | `components/analysis/AgentRunHistory.tsx` | 548 行 |
| SSE 流式返回 | 未实现 | — | 全项目无 `EventSourceResponse` / `StreamingResponse` |
| 任务取消 | 未实现 | — | — |
| 图表 | 部分实现 | `core/chart_builder.py` | 2–30 行才生成，规则式 |
| LLM 超时/重试/限流 | 部分实现 | `planner.py:37` | 固定 `timeout=30, max_retries=0`，无退避 |
| 连接池管理 | 部分实现 | `core/db.py:7` | `create_engine` 未显式配置 pool 参数 |
| Docker Compose | 代码存在但未验证 | `compose.yml` | **本机无法启动**（见 1.1） |
| 健康检查 | 代码存在但未验证 | `compose.yml` | 同上 |

---

## 4. 关键缺陷（按严重度排序）

### 4.1 【高】报告验证器把"未覆盖"误报为"验证通过"

`report_validator.validate_and_render_sales_report` 对不匹配的场景返回 `applicable=False`，而 `orchestrator.py:225` 的逻辑是：

```python
final_answer = (
    report_check.answer
    if report_check.applicable and report_check.answer is not None
    else decision.answer      # applicable=False 时，直接用 LLM 的 answer
)
```

即：**只要问题不是"某年两个月 + region/category/channel"这种特定形式，LLM 的答复会不经任何数字校验直接返回给用户**。任务书要求"报告中的关键数字必须能追溯到真实查询结果"，当前实现只在一个极窄场景满足。

### 4.2 【高】错误反馈把完整 Schema 与历史全量回灌

`planner.py:57-62` 在每一步都把 `json.dumps(state.schema)[:6000]` 全量塞进上下文，`query_history` 再带 6 条 SQL + 每条 10 行。任务书要求的"按错误类型提供定向修复上下文，避免每次重发整个 Schema 和完整历史"**未实现**。

### 4.3 【高】"SQL 能执行"与"结果正确"未分离

`orchestrator.py` 的成功判据是 `result.ok`（即 SQL 执行成功），判定 `AgentRun.status = "success"`。`tools.py` 完全不比对结果语义。这正是任务书明令禁止的做法，当前项目实际存在。

### 4.4 【中】单表硬约束与多表目标冲突

`DeepSeekPlanner.__init__` 强制校验 `table_name.startswith("ds_") and len == 35`；`sql_guard` 强制 `len(tables) != 1` 拒绝。两者叠加使多表 JOIN 推理在当前架构下**架构性不可达**。这是 V1.1 必须新增数据集类型（而非修改现有单表路径）的直接原因。

### 4.5 【中】导入上限 30000 行阻碍百万级验证

`routes/datasets.py:547` 的 `row_count > 30000` 检查发生在 `to_sql` 之前。百万级导入必须走新的导入通道。

### 4.6 【中】无可达的 LLM 成本控制

`planner.py` 无累计 token 上限、无单任务预算、无全局成本守卫。在本项目预算有限的前提下，这是实验失控的直接风险。

### 4.7 【低】`get_schema` 在每次 `execute_sql` 内重复执行

`tools.py:116` 每执行一条 SQL 都重新 `get_schema()`（含 `inspect` + 权限查询）。在多表 + 大 schema 场景下会成为显著开销。

---

## 5. 对任务书约束的回应

| 任务书约束 | 现状符合度 | 处理方式 |
|---|---|---|
| 保留 Python/FastAPI/PostgreSQL/SQLModel/React/Docker/SQLGlot/LLM | 符合 | 不改技术栈 |
| 优先复用 Planner–Harness、SQLGuard、工具、轨迹、导入、评测 | 符合 | 单表内核完全不动，新增并行路径 |
| 不盲目加 LangChain/LangGraph/MCP/Milvus/Kafka/微服务 | 符合 | 仅按需引入 BM25（`bm25s` 或自实现）、pgvector、Reranker |
| 独立开发测试环境，禁止污染业务数据 | 符合 | 新集群 `55432`，独立 `app` / `app_test` 库 |
| 保留 Git 检查点，不覆盖未提交代码 | 已执行 | 基线 commit `743c950`，未提交内容保持原样 |
| 指标必须真实执行 | 符合 | 本报告全部数字来自实测 |
| 外部模型调用设预算 | **新增实现** | 新增 `BudgetGuard`，硬上限 + 累计成本落盘 |

---

## 6. 证据清单

| 证据 | 路径 |
|---|---|
| 应用测试 JUnit XML | `docs/final/evidence/baseline_pytest_tests.xml` |
| 评测测试 JUnit XML | `docs/final/evidence/baseline_pytest_evals.xml` |
| 审查基线 commit | `743c950` |
| 测试输出原文 | `docs/final/evidence/baseline_pytest_console.txt` |
