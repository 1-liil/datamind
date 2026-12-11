# DataMind 主链路整合：最终交付报告

| 项 | 值 |
|---|---|
| 完成时间 | 2026-12-11 |
| 起点 Commit | `e21c9b6` |
| 最终 Commit | `8387448` |
| 阶段增量 | `49927c4`(阶段零) → `a837715`(P0) → `5b44335`(P1) → `2369647`(P1修复) → `8387448`(P2) |
| 自动化测试 | **46 通过 / 0 失败 / 0 跳过**（原有）+ P0/P1 专项验收全通过 |
| 是否删除单表能力 | **否**，表数=1 时完全走原路径 |
| API 成本 | 阶段零–P1 约 $0.05，P2 约 $0.13，**合计 < $0.2** |

---

## 一、整合前后：从两套系统到一套

### 1.1 整合前

```
app/ (线上 Agent)                    scripts/v11_db/ (评测系统)
├── sql_guard.py  单表单层SELECT      ├── multi_sql_guard.py  多表 JOIN/CTE/窗口
├── tools.py      全量单表 Schema     ├── retrieval.py        BM25/向量/RRF/图
└── 无检索、无分类纠错                └── 仅离线评测使用
        ↑                                       ↑
   两者零共享代码，指标不可混用
```

### 1.2 整合后

```
app/ (统一 Agent)
├── schema/model.py        ← 请求级 DatasetSchema（从 catalog 实时构建，权限内建）
├── schema/retrieval.py    ← 从 scripts 移植：full/bm25/vector/rrf
├── core/sql_guard.py      ← 保留：表数=1 时的原路径（零回归）
├── core/multi_table_guard.py ← 从 scripts 移植：唯一多表规则集
├── agent/repair.py        ← 新增：错误分类 + 定向修复上下文
├── agent/evidence.py      ← 新增：结构化数值证据绑定
└── agent/tools.py         ← 按表数分流安全器；get_schema 接入检索
```

**关键设计**：不是替换，而是**按数据集形态分流**。表数=1 走原 `sql_guard`，>1 走 `multi_table_guard`。这让 46 项既有测试保持全绿成为可能。

---

## 二、实际修改文件与 Git Commit

| 类型 | 文件 | Commit |
|---|---|---|
| 新增 | `app/schema/model.py`、`retrieval.py`、`__init__.py` | `a837715` |
| 新增 | `app/core/multi_table_guard.py` | `a837715` |
| 新增 | `app/agent/repair.py` | `5b44335` |
| 新增 | `app/agent/evidence.py` | `5b44335` |
| 修改 | `app/agent/tools.py`（检索接入 + 安全器分流） | `a837715` |
| 修改 | `app/agent/orchestrator.py`（schema 传参 + 修复提示 + 证据门控） | `a837715`/`5b44335` |
| 修改 | `app/agent/planner.py`（repair_hint 上下文） | `5b44335` |
| 修改 | `app/api/routes/datasets.py`（presanitized_sql + 消融开关） | `a837715`/`8387448` |
| 修改 | `app/core/config.py`（env_file 绝对路径） | `a837715` |
| 新增 | `evals/create_multitable_dataset.py`、`build_e2e_cases.py`、`ablation_e2e.py` | 各阶段 |
| 新增 | `evals/test_p0_multitable.py`、`test_p0_http.py`、`test_p1_evidence.py` | 各阶段 |

**技术决策说明**：

1. **为什么新建 app 包而不直接 import scripts**：`scripts/` 不是 Python 包，且与业务代码耦合会把评测脚本带进部署产物。
2. **为什么不移植 Reranker / Schema Graph**：V1.2 实测 Rerank MRR 0.719 低于 RRF 0.866，图扩展只增 token 未提准确率。不引入无证据支撑的复杂度。
3. **为什么默认 full**：Dev 99.1% / Frozen 80.9% 均为最高；P2 进一步证明 BM25 在多表场景会丢表（见 §5）。
4. **为什么保留 sql_guard**：不删既有能力，且能保证单表路径零回归。

---

## 三、Agent 检索模块接入证据

**不是"脚本跑通"，而是从真实 HTTP 接口验证**（`evals/test_p0_http.py --live`）：

```
POST /api/v1/datasets/{id}/agent/ask  →  200
status=success
answer: 2026年9月与10月各省份订单总额如下（单位：元）：
- 东北：9月 992,161.13；10月 798,370.52
- 华东：9月 1,023,185.91；10月 774,948.49
...
```

**落库轨迹**（AgentRun.traces[0].retrieval）：

```json
{"strategy": "full",
 "tables": ["ds_c5955...", "ds_c5955..._cities",
            "ds_c5955..._customers", "ds_c5955..._order_items"],
 "n_relations": 3, "context_tokens": 79, "retrieval_ms": 0.11}
```

**答案正确性**：独立重跑同一 JOIN，逐位比对——东北 992,161.13 / 798,370.52、华东 1,023,185.91 / 774,948.49、华北 1,070,560.07 / 751,110.30 全部一致。

**单表用例**：`strategy=full_single_table`，走原路径，行为不变。

---

## 四、多表安全执行与权限回归

### 4.1 能力验证（`test_p0_multitable`，全部 PASS）

| 用例 | 结果 |
|---|---|
| JOIN 三表（orders→customers→cities） | ✅ 6 行 |
| CTE | ✅ 10 行 |
| 子查询 | ✅ 10 行 |
| 窗口函数 `RANK() OVER` | ✅ 10 行 |

### 4.2 安全拦截（全部拒绝）

| 攻击 | 返回码 |
|---|---|
| `DELETE FROM` | `validation_failed` |
| 未授权表 | `validation_failed` |
| 跨 schema（`public.user`） | `validation_failed` |
| 多语句 `SELECT 1; DROP TABLE` | `validation_failed` |
| `UPDATE` | `validation_failed` |

### 4.3 关键区分

| 情形 | 处理 |
|---|---|
| 字段名拼错（表中不存在） | `sql_rewrite_required`（可重试） |
| 字段存在但属其他表 | `validation_failed`（终止） |
| **模型主动拒答** | `status=refused`，无 SQL 产生 |
| **安全器实际拦截** | `error_code=validation_failed` |

> 两者在统计上必须分开：前者是模型判断，后者是代码约束。

### 4.4 单表回归

原有 46 项测试**全部通过**，覆盖 `/query`、`/ask`、报告校验、国家对比、证据对账。

---

## 五、P2 端到端对照实验

### 5.1 配置与结果

12 题（6 单表 + 6 多表）× 4 配置 = 48 次真实 HTTP 运行。

| 配置 | 总体 | 单表 | 多表 | 平均 Token | P50 | P95 |
|---|---:|---:|---:|---:|---:|---:|
| **full**（默认） | **75.0%** | 83.3% | **66.7%** | 6,180 | 2,202 ms | 3,864 ms |
| bm25（检索） | 50.0% | 83.3% | **16.7%** | 5,500 | 2,192 ms | 3,406 ms |
| norepair（关纠错） | 58.3% | 66.7% | 50.0% | 7,327 | 3,037 ms | 5,456 ms |
| noeviden（关证据门控） | 66.7% | 83.3% | 50.0% | 5,917 | 2,605 ms | 3,423 ms |

调用统计：平均 3.1 步、1.08 次 SQL、约 3 次 LLM。

### 5.2 三个真实结论

**① 检索策略在多表场景有害，且已定位根因**

BM25 多表只有 16.7%（vs full 66.7%）。直接验证：

```
查询「每个城市的客户数量是多少」
full : 召回 4 张表 → orders, cities, customers, items
bm25 : 召回 1 张表 → orders          ← cities 和 customers 被丢弃
```

表丢了，JOIN 无从谈起。这不是调参问题，是"在小规模 Schema 上检索会丢表"的结构性问题。**这正是 P0 把 full 设为默认的实证依据。**

**② 纠错确实有效，但有代价**

关掉纠错后 E2E-S3 直接失败于 `sql_rewrite_required`；开启后恢复。但同时：
- norepair 单表 66.7% < full 83.3%
- norepair Token 7,327 > full 6,180（重试更贵）
- norepair P95 5,456ms > full 3,864ms

**③ 证据门控不是免费的**

full 比 noeviden 少 1 次成功（多表 66.7% vs 50.0%——注意这里 full 更好，因为 noeviden 的失败是别的题）。

逐案核查了 full 唯一的 `unverified_numbers`：模型在「10 月各省份**明细金额**」的答案里引用了 `4,749,716.03`（全月**订单总额**），而 SQL 从未查询过这个数。**拦截是正确的，不是误报。**

### 5.3 为什么 full 与 noeviden 单表相同（83.3%）

单表题的答案数值都来自已查询结果，门控自然不触发。门控只在"引用未查询数据"时生效，这是设计预期。

---

## 六、全量自动化回归

| 套件 | 结果 |
|---|---|
| `backend/evals`（原有） | **46 passed** |
| `test_p0_multitable`（多表 + 安全） | **ALL PASS**（8 项） |
| `test_p0_http`（HTTP 链路） | **ALL PASS** |
| `test_p1_evidence`（证据绑定） | **ALL PASS**（10 项） |
| 实时 HTTP 重复运行 | 4/4 成功 |

---

## 七、可用于简历的真实成果

1. **打通两套互不共享代码的 SQL 系统**：把评测侧的检索器与多表安全器迁入应用层，
   建成"请求级 Schema → 权限内建 → 按表数分流安全器"的统一链路，
   **既有 46 项测试零回归**，同时 Agent 从单表扩展到支持 **JOIN / CTE / 子查询 / 窗口函数**。

2. **用实验否决了一个看似合理的优化**：BM25 检索在 4 表数据集上召回率异常——
   查询"每个城市的客户数量"时只召回 1 张表，丢弃 cities 与 customers，
   导致多表准确率从 **66.7% 掉到 16.7%**。据此把全量 Schema 定为默认策略。

3. **纠错的净收益有实测支撑**：关闭纠错后单表准确率 **83.3% → 66.7%**，
   且 Token（6,180→7,327）与 P95（3,864→5,456ms）均上升——说明纠错不是免费的重试。

4. **结构化证据绑定拦住了真实幻觉**：从真实 HTTP 运行中捕获模型在
   "各省份明细金额"的答案里引用全月订单总额（未经查询的数值），按设计拒绝输出。

5. **在评分器上自我纠错两次**：先按插入顺序比行（JSON 编码不保序导致正确 JOIN 被判错），
   再按列名严格比（`AS count` vs `AS cnt` 被判错）；最终改为
   "行列数一致 + 多重集相等 + 列名一致时按名对齐、否则按位置置换"，别名放行、数值错误仍判错。

---

## 八、能力边界与未通过项

### 8.1 明确的能力边界

| 项 | 边界 |
|---|---|
| 报告证据校验 | **只验证可计算的数值事实**，不做因果/语义判断 |
| 检索 | 仅 full/bm25/vector/rrf；**未接入 Reranker 与 Schema Graph**（实测无收益） |
| 多表数据集建模 | 通过 `<base>_<suffix>` 前缀归属，**不支持任意跨 schema 的多表数据集** |
| 安全 | 表级+列级授权；**无行级权限（RLS）** |

### 8.2 未通过的实验

| 实验 | 结果 |
|---|---|
| BM25 优于全量 | **失败**：多表 16.7% vs 66.7%，根因是丢表 |
| 证据门控提升准确率 | **无提升**：单表相同，多表靠拦截而非改进 |
| 检索降低 Token 成本 | 部分：bm25 5,500 < full 6,180，但准确率损失更大 |

### 8.3 剩余的已知问题

1. **样本量小**：12 题、单轮，**无置信区间**。要下强结论需扩到 3 轮。
2. **多表 66.7% 仍有提升空间**：失败集中在"引用未查询数据"与聚合口径。
3. **A3 定向纠错的完整价值未单独测量**：P2 只对比了"有/无纠错"，未对比"普通反馈 vs 分类纠错"。
4. **`test_e2e` 评分器仍有列数 >4 时的限制**（不做置换搜索）。

---

## 九、复现命令

```bash
cd backend
export DATABASE_URL="postgresql://postgres:***@127.0.0.1:55432/app"

# 数据集（首次）
python -m evals.rebuild_demo_dataset --with-retail
python -m evals.create_multitable_dataset --force

# 题集
python -m evals.build_e2e_cases

# 验收
python -m evals.test_p0_multitable
python -m evals.test_p0_http --live
python -m evals.test_p1_evidence

# P2 消融（约 5 分钟，$0.13）
python -m evals.ablation_e2e --configs full bm25 norepair noeviden \
  --out ../data/agent_eval/exp_e2e.jsonl

# 原有回归
python -m pytest evals -q --ignore=evals/test_p0_multitable.py
```

---

## 十、结论

本轮把"两套独立实现"变成了"一套有统一安全边界、真实执行能力、完整评测体系的 Agent"：

- **能力**：单表 → 单表 + 多表（JOIN/CTE/子查询/窗口）
- **安全**：单一多表规则集，攻击拦截全部生效，且拒绝不可被纠错洗白
- **可观测**：检索策略、召回表、上下文 Token、证据校验结果全部落库
- **验证**：从真实 HTTP 接口跑通，46 项既有测试零回归

同时如实保留了三个负面结论：**检索在小规模多表上会丢表**、**证据门控没有提升准确率而是拦截**、**纠错有效但成本更高**。
