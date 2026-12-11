# 阶段零：恢复测试、核实架构、整合方案

| 项 | 值 |
|---|---|
| 时间 | 2026-12-11 |
| 起点 Commit | `e21c9b6` |
| 本轮是否改动业务代码 | **否**（仅修数据与评测脚本） |
| 是否调用模型 | **否** |
| 状态 | 待确认后进入 P0 |

---

## 一、测试恢复：真实数字与根因

### 1.1 46 项全部通过（0 失败 / 0 跳过 / 0 收集失败）

```
evals:  46 passed in 3.04s
```

命令（必须在 `backend/` 下执行）：

```bash
cd backend
DATABASE_URL="postgresql://postgres:***@127.0.0.1:55432/app" \
DATAMIND_SALES_DATASET_ID=<uuid> \
DATAMIND_RETAIL_DATASET_ID=<uuid> \
  .venv/Scripts/python.exe -m pytest evals -q
```

### 1.2 "Pydantic 收集失败"的真实原因 —— **不是版本冲突**

上一轮报告的"pydantic_core 冲突"是**误判**。真实原因有两个，都与依赖版本无关：

| # | 真实原因 | 证据 |
|---|---|---|
| 1 | `Settings` 的 `env_file="../.env"` 是**相对当前工作目录**的路径。在 `backend/` 下运行能读到；在仓库根目录运行读不到，导入期即抛 `ValidationError: FIRST_SUPERUSER Field required` | `app/core/config.py:20`；根目录 `pytest backend/evals` 失败、`cd backend && pytest evals` 成功 |
| 2 | `test_agent_pipeline_db_v1.py` 硬编码了 `DATASET_ID` 默认值，而我此前重建数据集导致 UUID 变化 | `evals/test_agent_pipeline_db_v1.py:31,34` |

**Pydantic 版本**：`pydantic 2.14`，`pydantic-settings` 正常，**无冲突**。

### 1.3 恢复动作（均不涉及业务代码）

1. 数据集重建：`sales_demo_2026`（9,850 行）+ `online_retail_2011_09_10`（18,570 行，R01 题依赖）
2. 补 `datamind_reader` 对 `analytics` schema 的 SELECT 授权（此前缺失会让所有只读查询报 `execution_failed`）
3. 数据集 UUID 通过环境变量传入，不改测试代码

**建议（待确认）**：把 `env_file` 改为基于 `__file__` 的绝对路径，消除"必须在某个目录下运行"的隐性约束。这是 3 行改动，但不影响行为，也可留到 P0 一并做。

---

## 二、HTTP 请求到报告生成的完整调用链

### 2.1 实际调用链（已逐行核对）

```
POST /api/v1/datasets/{dataset_id}/agent/ask        datasets.py:1755
  │ ① 所有权校验：Dataset.owner_id == current_user.id（否则 404）
  │ ② status 必须为 "ready"（否则 409）
  │ ③ 创建 AgentRun 记录（用于轨迹落库）
  ▼
AgentHarness.run(question)                          orchestrator.py:92
  │ 循环 max_steps=10，max_sql_calls=6
  │
  ├─[每轮开始] render_if_verified()                 country_report.py:31
  │     证据齐备则直接 finish，不再调模型
  │
  ├─ planner(state) → AgentDecision                 planner.py:48
  │     DeepSeekPlanner：model=DEEPSEEK_MODEL, temperature=0, max_tokens=2400
  │     action ∈ {get_schema, execute_sql, finish}
  │     输入：question / schema / query_history / last_error(截断200) / calculated_facts
  │
  ├─ action == "get_schema"  → tools.get_schema()   tools.py:43
  │     返回整表的 columns（**无检索**，因为只有一张表）
  │
  ├─ action == "execute_sql" → tools.execute_sql(sql)   tools.py:112
  │     ① get_schema() 再取一次真实 Schema
  │     ② 长度校验（≤3000 字符）
  │     ③ validate_sql(...)  ← app/core/sql_guard.py
  │          · 单语句、仅 SELECT、禁子查询
  │          · 节点白名单 ALLOWED_NODES
  │          · 必须单表且 table.db == "analytics"
  │          · 列名必须在 allowed_columns
  │          · 自动追加 LIMIT
  │     ④ _run_sql_query(...)  ← datasets.py:768
  │          · reader_engine（datamind_reader 账号）
  │          · SET TRANSACTION READ ONLY
  │          · statement_timeout = 3000ms
  │
  ├─ action == "finish"
  │     ① query_result 必须存在且 answer 非空
  │     ② validate_and_render_sales_report()    report_validator.py:125
  │         命中窄场景 → 程序渲染（LLM 不参与）
  │         未命中 → 用 LLM 的 decision.answer
  │     ③ 证据不足时给 Planner 一次补查机会，否则失败
  │
  └─ 错误处理：仅 execution_failed / sql_rewrite_required 进入下一轮
                validation_failed（安全拒绝）**不重试**
  ▼
持久化：AgentRun.traces（每步耗时/Token/错误）+ query_execution（分阶段耗时）
```

### 2.2 关键事实（影响后续设计）

| 事实 | 位置 | 影响 |
|---|---|---|
| Agent 只拿到**当前数据集单表的全量字段**，无检索 | `tools.py:43` | P0 要接入检索 |
| 安全器只允许**单表单层 SELECT** | `sql_guard.py:110-127` | P0 要换成多表安全器 |
| 纠错只有 `last_error` 回填 | `orchestrator.py:328` | P1 要做分类纠错 |
| 报告渲染仅命中窄场景 | `report_validator.py:42` | P1 要做结构化证据绑定 |
| 轨迹与 Token 采集齐备 | `orchestrator.py:37-51` | P2 可直接用 |

---

## 三、scripts/v11_db 模块依赖关系与复用判定

### 3.1 依赖图

```
schema_index.py   ← 依赖 psycopg（读 PostgreSQL catalog）+ 标准库；自带 CLI
      ▲
      │ from schema_index import ...
retrieval.py      ← 依赖仅标准库 + schema_index；**零 app 依赖**
      │
multi_sql_guard.py ← 依赖仅 sqlglot + 标准库；**零 app 依赖**
```

### 3.2 复用判定

| 模块 | 能否直接复用 | 需要改造什么 |
|---|---|---|
| `multi_sql_guard.py` | ✅ **可直接复用** | 仅需把 `allowed_schema` 从默认 `"retail"` 改为 `"analytics"`（已是参数）；把异常类型映射到 app 的 `ToolResult` 错误码 |
| `retrieval.py` | ⚠️ **需改导入** | 唯一的阻塞是 `from schema_index import ...` 绝对导入，移入 app 包后必须改为相对导入。其余零依赖 |
| `schema_index.py` | ⚠️ **需裁剪** | 核心是 dataclass + JSON 序列化，可复用；CLI 部分（argparse）应剥离，改为从数据库 catalog 构建 |
| `compare.py` | ✅ 可复用 | 评测侧已稳定，P2 直接用 |
| `generation.py` | ✅ 可复用 | 输出完整性与重试预算逻辑与 app 无关 |

### 3.3 无法直接复用的部分（需新写）

| 需求 | 现状 | 处理 |
|---|---|---|
| 按**数据集权限**限定检索范围 | retrieval 无权限概念 | 新增 `authorized_tables` 入参（`retrieve()` 已有该参数，值为 None 时不过滤） |
| 多表 Schema → 授权映射 `{table: {cols}}` | app 只有单表 concepts | 需从 `analytics` catalog 构建 |
| 分类纠错 | 不存在 | P1 新写 |

---

## 四、实施范围与文件清单

### 4.1 P0（Schema 检索接入 + 多表安全统一）

| 文件 | 动作 | 说明 |
|---|---|---|
| `backend/app/schema/__init__.py` | 新增 | 包入口 |
| `backend/app/schema/model.py` | 新增 | 统一 Schema 表示（table/column/relation），从 `analytics` catalog 构建 |
| `backend/app/schema/retrieval.py` | 新增 | 从 `scripts/v11_db/retrieval.py` 移植，改相对导入 |
| `backend/app/core/multi_table_guard.py` | 新增 | 从 `scripts/v11_db/multi_sql_guard.py` 移植，作为**唯一**多表校验入口 |
| `backend/app/core/sql_guard.py` | **不改** | 保留单表路径，避免回归 |
| `backend/app/agent/tools.py` | 修改 | `get_schema()` 接入检索；`execute_sql()` 按数据集表数选择单表/多表安全器 |
| `backend/app/agent/planner.py` | 修改 | 上下文加入检索结果与 JOIN 关系 |
| `backend/app/agent/orchestrator.py` | 修改 | StepTrace 增加检索字段 |
| `backend/evals/test_retrieval_integration.py` | 新增 | 真实 HTTP 接口级测试 |

**关键设计决策**：

1. **默认策略不用 RRF**。V1.2 实测全量 Schema 正确率最高（Dev 99.1% / Frozen 80.9%），RRF 在 Frozen 上最低（70.7%）。默认按**表数阈值**自适应：
   - 表数 ≤ 10 → Full Schema（本项目的单表/小数据集全走这条路）
   - 表数 > 10 → BM25（Recall@12 93.6%，MRR 0.854，且无向量模型依赖）
   - 可通过配置覆盖为 vector/rrf/rerank/graph
2. **不删单表路径**：表数 = 1 时仍走 `sql_guard.py`，保证现有 46 项测试零回归。
3. **权限前置**：检索的 `authorized_tables` 只能是当前用户在当前数据集内可访问的表。

### 4.2 P1（分类纠错 + 报告证据治理）

| 文件 | 动作 |
|---|---|
| `backend/app/agent/repair.py` | 新增：错误分类与定向修复上下文 |
| `backend/app/agent/evidence.py` | 新增：evidence_id、结构化事实、声明校验 |
| `backend/app/agent/orchestrator.py` | 修改：循环控制（重复检测、预算、子任务账本） |
| `backend/app/agent/planner.py` | 修改：结构化声明输出 |

### 4.3 P2（端到端评测）

| 文件 | 动作 |
|---|---|
| `backend/evals/ablation_agent_e2e.py` | 新增：真实 HTTP 接口评测 |
| `backend/evals/data/e2e_cases.jsonl` | 新增：冻结题集（含少量新题） |

---

## 五、验收标准（每阶段独立可验）

### P0 验收

| # | 标准 | 判定方式 |
|---|---|---|
| 1 | 现有 46 项测试**零回归** | `pytest evals` 全绿 |
| 2 | 从**真实 HTTP 接口**发起请求，检索被实际调用 | 响应中 `trace.retrieval` 字段非空，日志可见 |
| 3 | Planner 收到检索上下文 | StepTrace 记录 `context_tokens` > 0 且含召回表 |
| 4 | 单表用例走原路径 | 表数=1 时 `retrieval.strategy == "full_single_table"` |
| 5 | 多表用例可执行 JOIN/CTE/子查询/窗口 | 4 类各 ≥1 例，均成功 |
| 6 | 跨数据集/越权表被拒 | 构造越权 SQL，拒绝率 100% |
| 7 | 原 65 项攻击样例在新路径复验 | 拦截率 100%，误拦 0 |
| 8 | 区分模型拒绝与安全器拦截 | `status=refused` vs `error_code=validation_failed` |

### P1 验收

| # | 标准 |
|---|---|
| 1 | A0/A1/A2 三组对照，控制初始 SQL 与模型配置 |
| 2 | 复现 S10 回归并定位原因（纠错 vs 规划） |
| 3 | 复现 S06 数值幻觉并被检出 |
| 4 | 结构化证据绑定后，数值错误率可量化 |
| 5 | 报告完成率与事实覆盖率同时报告，不允许删声明降错 |

### P2 验收

| # | 标准 |
|---|---|
| 1 | 从真实 HTTP 接口跑完所有配置 |
| 2 | 每配置记录 usage / Git Commit / 数据版本 / JSONL |
| 3 | 负收益如实报告 |

---

## 六、预估成本与规模（P2 正式实验前）

本阶段**不消耗 API**。P2 前会另行提供准确估算。粗估依据（本轮实测）：单任务 ~5,400 token、~$0.0015。

| 规模 | 题数 | 配置数 | 预计 Agent 运行 | 预计成本 |
|---|---:|---:|---:|---:|
| 冒烟 | 5 | 2 | 10 | ~$0.02 |
| 正式最小对照 | 20 | 5 | 100 | ~$0.15 |
| 含重复 2 轮 | 20 | 5 | 200 | ~$0.30 |

---

## 七、风险与边界

| 风险 | 处理 |
|---|---|
| 换成多表安全器可能放宽现有约束 | 保留单表路径；多表路径单独建测试；原 65 攻击样例全部复验 |
| 检索接入后准确率可能下降 | V1.2 已证明检索不优于全量。默认按表数自适应，小表仍走全量 |
| S10 回归原因未知 | P1 专项复现，不预设是纠错还是规划导致 |
| 报告证据治理可能过度拦截 | 同时报必要事实覆盖率，防"删声明降错" |
| `env_file` 相对路径隐患 | 建议 P0 顺手改为绝对路径（3 行） |

---

## 八、需要确认的事项

1. **是否按本文 §四 的文件清单实施**？特别是：
   - 新建 `app/schema/` 包（而非直接 import `scripts/`）
   - `sql_guard.py` 保持不动，按表数分流
2. **默认检索策略**是否为「≤10 表用全量、>10 表用 BM25」？
3. **是否顺手修 `env_file` 为绝对路径**（消除必须在 `backend/` 下运行的约束）？
4. **P0 完成后是否需要一次真实 HTTP 冒烟**（约 $0.01）再进入 P1？

确认后我按 P0 → P1 → P2 推进，每阶段测试 + 提交。
