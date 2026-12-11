# DataMind 核心能力专项评测 — 阶段一：现状审查与实验设计

| 项 | 值 |
|---|---|
| 审查时间 | 2026-12-11 |
| Git HEAD | `0291c60` `docs(freeze): project dossier and freeze-state reconciliation` |
| 工作区 | 13 项原有未提交内容**原样保留**，未做任何改动 |
| 本轮是否修改代码 | **否**（仅新增本文档） |
| 是否调用模型 | **否**（未运行任何正式实验） |
| 项目路径 | `D:\liyaqi\project\agent\full-stack-fastapi-template` |

---

## 0. 必须先讲清楚的一件事：项目里有两套 SQL 系统

审查中最重要的发现，会直接决定实验设计是否成立：

| | **A. 线上 Agent 系统** | **B. V1.1/V1.2 评测系统** |
|---|---|---|
| 位置 | `backend/app/` | `scripts/v11_db/`、`scripts/v11_eval/` |
| SQL 安全器 | `app/core/sql_guard.py`（4.3 KB） | `scripts/v11_db/multi_sql_guard.py`（18.5 KB） |
| 允许语法 | **单表、单层 SELECT、无子查询、无 JOIN、无 CTE、无窗口函数、无 CASE** | 多表 JOIN、CTE、窗口函数、UNION |
| 表范围 | `analytics.ds_<uuid>` 单张表 | `retail` schema 下 50 表 |
| 数据 | `sales_demo_2026.csv`（9,850 行） | 50 表 / 551 字段 / 8,739,132 行 |
| 评测集 | `backend/evals/data/sales_eval_*.jsonl`（10 题） | `data/v11_eval/eval_500.jsonl`（500 题） |
| 两者关系 | **代码完全不共享**（`scripts/` 不 import `app/`，反之亦然） | 同左 |

**这意味着：**

- 之前交付的 **Dev 99.1% / Frozen 80.9%** 属于 **B 系统**（脚本级 Text-to-SQL），**不是线上 Agent 的能力**。
- 本轮任务书要求的 Planner / Harness / 自动纠错 / 报告证据校验，全部属于 **A 系统**。
- **两套系统的指标不可混用**。本报告与后续实验只针对 **A 系统**，并在结论中明确标注。

> 这不是缺陷，而是历史演进的结果。但对外表述时必须区分，否则等于夸大。

---

## 一、模块逐项审查

### 1.1 Planner（任务拆解）

| 项 | 事实 |
|---|---|
| 文件 | `backend/app/agent/planner.py`（383 行） |
| 类 | `DeepSeekPlanner`（第 21 行） |
| 入口 | `__call__(state) -> AgentDecision`（第 48 行） |
| 模型 | `os.environ["DEEPSEEK_MODEL"]`，`temperature=0`，`max_tokens=2400`，`timeout=30s` |
| 决策空间 | `get_schema` / `execute_sql` / `finish`（三分支，无子任务对象） |
| 上下文输入 | question、schema、query_history、`last_error`（截断 200 字符）、calculated_facts、country_comparison_facts |
| 调用链 | `orchestrator.AgentHarness.run()` → `self.planner(state)` → 返回 `AgentDecision` |
| 已有测试 | `backend/evals/check_planner.py`（67 行，单例冒烟） |

**能力边界（重要）**：

- **没有显式 plan 对象**。所谓"任务拆解"是通过多轮 `execute_sql` + `query_history` 隐式实现的，不是先生成子任务列表。
- **没有独立的子任务状态机**。完成度判断完全依赖模型读 `query_history` 自行决定是否 `finish`。
- **没有任何 Planner 级消融开关**。`temperature=0` 硬编码，无法在不改代码的情况下替换 Planner 实现（但 `AgentHarness` 接受任意 `Callable`，可通过测试替身注入）。

### 1.2 Harness（执行循环）

| 项 | 事实 |
|---|---|
| 文件 | `backend/app/agent/orchestrator.py`（344 行） |
| 类 | `AgentHarness`（第 73 行）、`AgentState`、`AgentRun`、`StepTrace` |
| 循环 | `for step in range(1, max_steps+1)`，默认 `max_steps=10`、`max_sql_calls=6` |
| 停止条件 | ① `finish` 且 `query_result` 非空且 answer 非空 ② 步数上限 ③ 不可修复错误 ④ 证据报告被拒且无新 SQL |
| 异常处理 | Planner 异常 → `planner_failed`；工具异常 → `internal_tool_error`；均 `fail` 而非抛栈 |
| 轨迹 | 每步一个 `StepTrace`：`action`、`success`、`duration_ms`、`planner_duration_ms`、`prompt/completion/total_tokens`、`error_code`、`attempted_sql` |
| 已有测试 | 无独立 harness 单测；行为散落在 `test_country_finish_v1.py` 等 42 项中 |

**能力边界**：

- 循环是**有界且 fail-closed** 的：任何不确定状态都直接失败，不会静默产出答案。
- 但**没有重试预算的成本控制**——`max_steps=10` 是步数上限，不是 token 或费用上限。单任务最坏情况可产生 ~30 次 Planner 调用。

### 1.3 SQL 自动纠错

**这是本轮最需要校正认知的模块。** 实际实现是：

```python
# orchestrator.py:328
if result.error_code not in {"execution_failed", "sql_rewrite_required"}:
    return fail(result.error_code)
```

即：只有两类错误会进入下一轮重试。

| 错误码 | 来源 | 是否重试 |
|---|---|---|
| `sql_rewrite_required` | `tools.py:156`，安全器报 `Unsupported SQL operation` / `Unknown column` / `Invalid SQL syntax` | ✅ 重试 |
| `execution_failed` | `tools.py:204`，数据库返回 HTTP 400 | ✅ 重试 |
| `validation_failed` | 明确的安全拒绝 | ❌ **不重试**（第 324 行硬性阻止） |
| 其他 | 数据集不可用、工具故障 | ❌ 不重试 |

**纠错机制的实际形态：**

- 错误信息写入 `state.last_error`（截断 200 字符）
- Planner 的 prompt 规则第 7 条："如果上一条 SQL 执行失败，可以根据 `last_sql` 和 `last_error` 尝试修正 SQL"
- **没有错误类型分类**，没有针对不同错误注入不同的修复上下文，没有专门的修复 prompt

**结论：现状 = 任务书中的 A2（普通错误反馈重试）。A3（基于错误分类的定向纠错）不存在。**

这意味着 A3 若要实现，属于**新增功能**，需用户确认（任务书第九条：不得未经确认修改核心业务行为）。

### 1.4 Schema 检索

| 项 | 事实 |
|---|---|
| 位置 | `scripts/v11_db/retrieval.py`（705 行）、`schema_index.py`（441 行） |
| 实现 | BM25（中文二字切分）+ 哈希向量 + RRF + Reranker + Schema Graph |
| **是否被线上 Agent 使用** | **否**。`backend/app/agent/tools.py` 的 `get_schema()` 直接把整表 Schema 返回，**没有任何检索** |
| 已有指标 | V1.1/V1.2 已测 Table Recall@12、P@12、Column Recall、JOIN Path Recall |
| 缺口 | **MRR 未计算**；K=3/5/10/20 的表级与字段级分层指标未分别输出 |

**这是第二个关键事实：检索模块只存在于评测系统中，线上 Agent 走的是全量单表 Schema（因为只有一张表，检索无意义）。**

### 1.5 SQL 安全校验

| 层 | 文件 | 行为 |
|---|---|---|
| AST 校验 | `app/core/sql_guard.py` | 单语句、仅 SELECT、禁子查询、节点白名单、单表且必须在 `analytics` schema、列名白名单、自动加 LIMIT |
| 只读执行 | `app/api/routes/datasets.py::_run_sql_query` | 复用原有接口，权限校验 + 超时 |
| 二次校验 | `tools.py:132` 调用 `validate_sql` | 与 API 同一套规则 |
| 已有测试 | 内嵌在各 eval 脚本的断言中，无独立单测 |

**能力边界**：安全性强（白名单式），但**能力窄**（不支持 JOIN / 子查询）。这是刻意的取舍，不是缺陷。

### 1.6 报告生成

| 项 | 事实 |
|---|---|
| 普通路径 | Planner 在 `finish` 时返回 `decision.answer`（LLM 生成的自然语言） |
| 证据路径 | 当问题命中窄场景时，用程序渲染的确定性文本替换 LLM 回答 |
| 两个窄场景 | ① `report_validator.py`：2 个月 + 销售额 + 地区/品类/渠道三维 ② `country_report.py`：国家两月对比 |

### 1.7 报告证据校验 —— **关键澄清**

任务书特别要求区分"报告证据校验"与"普通 SQL 结果校验"。审查结论：

**`report_validator.py` 不是通用的报告证据校验器，而是窄场景的确定性报告渲染器。**

证据（源码第 1-7 行自述）：

> "Only activates when the question explicitly requests 2 months AND all three (region / category / channel) comparisons. The trusted numeric report is rendered from reconciled, successful SQL evidence; **LLM prose is not used for those facts**. This is **NOT** a general semantic or causal claim validator."

三个文件的真实职责：

| 文件 | 职责 | 是否校验 LLM 文本 |
|---|---|---|
| `analysis_evidence.py`（188 行） | 从 SQL 历史提取数值，验证各维度之和与总额**精确对账**，不通过则不产证据 | ❌ 不涉及 LLM |
| `report_validator.py`（166 行） | 判断是否命中窄场景；检查证据完整性、月份匹配、净下降；命中则**程序渲染**报告 | ❌ 不涉及 LLM |
| `country_report.py`（119 行） | 同理，国家场景 | ❌ 不涉及 LLM |

**因此：**

- **不存在"对 LLM 生成的报告做 claim 级事实核验"的能力**
- **不存在"检出错误声明 / 误拦截率 / 自动修复"机制**
- 现有机制是**"不让 LLM 参与那些事实"**（bypass），而非**"检查 LLM 说的是否正确"**（verify）

这两种范式都能降低幻觉，但**不能混为一谈**。因此任务书的 **B0/B1/B2 三组实验在当前代码上无法按原设计运行**。

**替代设计**（需用户选择，见 §四）。

### 1.8 Token / 工具调用 / 耗时采集

| 能力 | 状态 | 证据 |
|---|---|---|
| Planner Token | ✅ 真实 usage | `StepTrace.prompt/completion/total_tokens`，来自 API 返回 |
| 分步耗时 | ✅ | `StepTrace.duration_ms`（工具）+ `planner_duration_ms`（决策） |
| 分阶段耗时落库 | ✅ | `query_execution` 表：`generation/validation/execution/answer_duration_ms` |
| 端到端耗时 | ✅ | `agent_run.elapsed_ms` |
| 工具调用计数 | ⚠️ 可推导 | 无独立计数器，需从 `traces` 按 `action` 统计 |
| SQL 执行次数 | ✅ | 从 `traces` 中 `action='execute_sql'` 计数 |
| API 成本 | ⚠️ 需补 | 有 token，无单价换算；需新增汇总脚本 |

**结论：采集能力基本齐备，缺口仅在"汇总与成本换算"这一层，属脚本工作，不需改业务代码。**

---

## 二、数据集与可复现性核查

### 2.1 当前环境状态

| 项 | 状态 |
|---|---|
| PostgreSQL 16 实例 | ✅ 已重启（`127.0.0.1:55432`，数据目录 `.datamind_runtime/pgdata`） |
| `app` 库 | ✅ 7 张表：`user`、`dataset`、`item`、`knowledge`、`agent_run`、`query_execution`、`alembic_version` |
| `retail` 库 | ✅ 50 表（V1.2 评测数据） |
| **`analytics` schema** | ❌ **空** |
| **`dataset` 表记录数** | ❌ **0 条** |

**这意味着现有 eval 脚本无法直接运行**：`check_sql_repair.py` 等硬编码了 `DATASET_ID = UUID("7365f635-...")`，而该记录已不存在。

### 2.2 重建成本（低）

| 步骤 | 工具 | 成本 |
|---|---|---|
| 生成 CSV | `backend/evals/generate_sales_demo.py`（固定 `SEED=20261111`） | 秒级，无 API 调用 |
| 建 Dataset 记录 | 需一个小脚本调用现有 API/CRUD | 秒级 |
| 导入 analytics 表 | 复用 `datasets.py` 的上传逻辑 | 秒级 |
| 校验 | 与 `sales_demo_ground_truth.json` 对账 | 秒级 |

**数据本身（CSV + ground truth）完好，只需重建数据库对象，不需要重新生成数据。**

### 2.3 现有题集

| 题集 | 题数 | 状态 |
|---|---:|---|
| `sales_eval_all_10.jsonl` | 10 | 历史结果（每题 1 条汇总行，**非原始 trace**） |
| `sales_eval_S04..S10.jsonl` | 各 1 | 同上 |
| `sales_eval_v1.jsonl` | 3 | 同上 |
| `retail` 500 题集 | 500 | 属 B 系统，**不适用本 Agent** |

**历史结果无法直接复用于消融**，因为只有汇总行，没有逐次决策轨迹，无法拆分"首次 vs 纠错后"。

---

## 三、能力缺口汇总

| # | 缺口 | 严重度 | 是否需要改代码 |
|---|---|---|---|
| 1 | `analytics` schema 与 `dataset` 记录为空，现有 eval 无法运行 | 🔴 阻塞 | 需重建数据（脚本级） |
| 2 | **A3 定向纠错不存在**，只有 A2 普通反馈 | 🟡 影响实验设计 | 需新增（待确认） |
| 3 | **报告证据校验不存在**（只有窄场景确定性渲染） | 🔴 影响 B 组 | 需新增（待确认） |
| 4 | 无 Planner 级消融开关（`temperature=0` 硬编码） | 🟡 | 可通过测试替身绕过，无需改 |
| 5 | 无 Tool 调用计数器 | 🟢 | 汇总脚本可从 traces 推导 |
| 6 | 无成本换算（token → USD） | 🟢 | 汇总脚本 |
| 7 | `test_agent_pipeline_db_v1.py` 收集失败（pydantic 导入错误） | 🟡 | 需修复才能跑全量回归 |
| 8 | Schema 检索未接入线上 Agent（仅评测系统有） | 🟡 说明性 | 不改，如实说明 |
| 9 | MRR、K=3/5/10/20 分层指标未计算 | 🟢 | 汇总脚本 |

---

## 四、需要您决策的三件事

### 决策 1：报告证据校验（B 组）怎么做？

| 选项 | 说明 | 成本 |
|---|---|---|
| **B-1（推荐）** | 不新增校验器，改为测**现有证据门控的真实效果**：B0 = 禁用 `report_validator`（改由 LLM 自由生成），B1 = 启用（程序渲染）。只测窄场景题（2 月 + 三维度），样本约 20 题 | 改 1 个开关，成本低 |
| B-2 | 新增通用 claim 级校验器（抽取声明 → 比对数值 → 拦截/修复） | 需新增 300–500 行，属新功能 |
| B-3 | 不做 B 组，列为能力缺口 | 0 |

### 决策 2：A3 定向纠错要不要做？

| 选项 | 说明 |
|---|---|
| **A-1（推荐）** | 只做 A0（不纠错）vs A1（现状纠错），如实报告 A3 不存在 |
| A-2 | 新增错误分类 + 定向修复上下文，再做 A2 vs A3 对照 |

### 决策 3：实验样本规模

| 选项 | 样本 | 预计调用 | 预计成本 |
|---|---|---|---|
| **小规模（推荐）** | 10 题 × 4 配置 × 2 轮 = 80 次 Agent 运行 | ~600 次 LLM 调用 | **~$0.4** |
| 中规模 | 20 题（补充错误注入）× 4 配置 × 3 轮 | ~1,500 次 | ~$1.0 |
| 大规模 | 50 题 × 4 × 3 | ~4,000 次 | ~$2.8 |

> 说明：本 Agent 每题平均 3–7 次 Planner 调用、约 3,700–12,200 token。按 dev 实测单价推算。

---

## 五、计划修改的文件清单

全部为**新增**，不改核心业务（决策 1/2 选 B-2/A-2 才涉及改业务）：

| 文件 | 类型 | 作用 |
|---|---|---|
| `backend/evals/rebuild_demo_dataset.py` | 新增 | 重建 dataset 记录 + analytics 表 |
| `backend/evals/ablation_sql_repair.py` | 新增 | 实验 A：A0/A1 对照，复用 `InjectWrongSQLPlanner` |
| `backend/evals/ablation_report_evidence.py` | 新增 | 实验 B（视决策 1） |
| `backend/evals/retrieval_metrics_v12.py` | 新增 | 实验 C：补 MRR 与分层 K |
| `backend/evals/trace_metrics.py` | 新增 | 实验 D：从 `agent_run` 汇总 Token/工具/耗时 |
| `backend/evals/inject_error_cases.py` | 新增 | 错误注入题集（8 类错误 × N） |
| `backend/evals/data/error_injection_v1.jsonl` | 新增 | 注入用例数据 |
| `docs/final/agent_eval/*` | 新增 | 报告与证据 |

---

## 六、本轮已确认的事实清单（可直接引用）

| 事实 | 证据位置 |
|---|---|
| 线上 Agent 仅支持单表查询 | `app/core/sql_guard.py:110-127`（禁止嵌套、多表） |
| 安全拒绝不可通过纠错绕过 | `orchestrator.py:324-325` |
| 只对 2 类错误重试 | `orchestrator.py:328` |
| 报告校验仅 3 个窄场景文件，且不校验 LLM 文本 | `report_validator.py:1-7`、`analysis_evidence.py:7` |
| 轨迹采集已具备 | `orchestrator.py:37-51`、`agent_run` / `query_execution` 表结构 |
| 两套系统不共享代码 | `scripts/` 无 `from app.` 导入 |
| 数据可确定性重建 | `generate_sales_demo.py` 固定 `SEED=20261111` |

---

## 七、等待确认

**请确认：**

1. 决策 1（B 组）：**B-1 / B-2 / B-3**
2. 决策 2（A3）：**A-1 / A-2**
3. 决策 3（规模）：**小 / 中 / 大**

确认后我将：重建数据集 → 小规模冒烟（验证开关与指标）→ 正式实验 → 出报告。

在收到确认前，不运行任何正式实验、不修改任何业务代码。
