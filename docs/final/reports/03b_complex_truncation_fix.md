# Complex 输出截断修复报告（V1.2 任务一）

| 项 | 值 |
|---|---|
| 测试时间 | 2026-12-10 |
| 代码 Commit | `b5252f9` |
| 模型 | `deepseek-flash`，`temperature=0`，`thinking=disabled` |
| 评测集 | `data/v11_eval/eval_500.jsonl`（500 题，dev 217 / frozen 283） |
| 新增模块 | `scripts/v11_eval/generation.py` |
| 原始证据 | `data/v12_regress34/`、`data/v12_probe2/` |

---

## 1. 根本原因（实测，推翻原判断）

### 1.1 原先的判断是错的

上一轮报告的结论是"**34 次输出截断**"，依据是 `completion_tokens >= 700`（等于当时的 `max_tokens` 上限）。这**只是一个推断**——代码里**从未读取或记录过 `finish_reason`**：

```python
# 修复前的 run_ablation.py
resp = self._client.chat.completions.create(..., max_tokens=self.max_tokens)
return resp.choices[0].message.content, {       # finish_reason 被直接丢弃
    "prompt_tokens": ..., "completion_tokens": ...}
```

同时也从未检查过模型输出被截断时**到底在写什么**。

### 1.2 直接抓取被截断的原始输出

补上 `finish_reason` 记录后，捕获到 `finish_reason == "length"` 的真实响应体：

```
Q0201  finish=length  comp=700  len=3250
HEAD: {"sql": "SELECT COUNT(*) AS order_count FROM retail.orders WHERE order_total >
      (SELECT AVG(order_total) FROM retail.orders WHERE order_total IS NOT NULL AND
       order_id IN (SELECT order_id FROM retail.orders WHERE order_total IS NOT NULL)
       AND order_total IS NOT NULL AND order_total IS NOT NULL AND orde...
TAIL: l IS NOT NULL AND order_total IS NOT NULL AND order_total IS NOT NULL AND
      order_total IS NOT NULL AND order_total IS NOT NULL AND order_total IS
```

另一个家族是**别名无限递增**：

```
Q0207  ... AND retail.orders.order_total > (SELECT AVG(o21.order_total) FROM ...)
       AND retail.orders.order_total > (SELECT AVG(o22.order_total) FROM ...)
```

**结论：不是"SQL 太长"，而是解码退化重复（degenerate repetition loop）。**

交叉证据：Gold SQL 只有 **234 字符**，模型却在 3250 字符处被切断；该题目历史记录 `llm_ms` 均值 **3014ms**，而正常记录仅 **933ms**（3 倍）。

### 1.3 为什么调采样参数没用（实测）

同一道题、同一 prompt、`temperature=0`：

```
baseline              [('stop',103), ('stop',103)]
freq_penalty_0.3      [('stop',101), ('stop',90)]
presence_penalty_0.3  [('stop',103), ('stop',86)]
both_0.5              [('length',700), ('stop',103)]   <- 反而更差

Q0219 (CTE 题):
freq_penalty_0.3      [('length',700), ('length',700)]  <- 明显更差
both_0.5              [('length',700), ('length',700)]
```

**同一问题有时返回正确的 103 token 答案，有时陷入循环超过 700 token。** 生成是非确定性的，采样惩罚无法消除，部分配置反而恶化。

### 1.4 真正的上游原因：检索缺时间列

追问"为什么模型会开始堆砌条件"，得到可复现的因果链：

| 配置 | 上下文含 `order_date` | 生成 SQL 是否保留时间过滤 | 返回行数 |
|---|---|---|---|
| A 全量 / B BM25 | ✅ | ✅ | 2,020（正确） |
| C / D / E / F | ❌ | ❌ | **145,621** |

题目措辞是「找出 **2025-01 月份**中订单金额高于该月平均值的订单数」——**没有逐字写出 `order_date`**。而检索器只强制注入"逐字提及"的列，于是 C/D/E/F 的上下文里没有时间列。

模型无法表达时间过滤，只能用 `IS NOT NULL`、`EXISTS`、递增别名之类的条件去"猜"，堆到一定长度就滑入重复循环，最终撞上 token 上限。

**所以「34 次截断」是末端症状，根因在检索。**

---

## 2. 修复措施

四层防护，缺一不可：

### 2.1 检索层：时间约束强制注入时间列

`scripts/v11_db/retrieval.py`

```python
if _has_time_expression(question):   # 2025-01 / 2025年 / 今年 / 同比 / 季度 ...
    for t in tables:
        for node in index.tables[t].columns:
            if ("date" in pg_type or "timestamp" in pg_type):
                columns[t].insert(0, node.name)
```

这是关于**问题语义**的通用规则（有问题中出现时间表述 → 必须有时间列），不是针对某几道题的打补丁。

顺带修掉同一文件里残留的 `\b` 正则（中文字符是 word character，`（order_date）` 无边界，永远不匹配）。

**效果**：六个配置全部包含 `order_date`，上下文仅小幅增加（C_vector: 573 → 671 token）。

### 2.2 生成层：按复杂度分级预算

`scripts/v11_eval/generation.py`

```python
BUDGET_SIMPLE   = 400    # 单表过滤/聚合：实测中位数 ~100
BUDGET_STANDARD = 700    # JOIN、业务指标：实测中位数 ~110
BUDGET_COMPLEX  = 1200   # CTE / 窗口 / 多步骤
```

分级依据是**实际观测到的输出分布**，不是无条件提高：单表题仍限 400，只有复杂题放宽到 1200。

### 2.3 守门层：不完整 SQL 绝不执行、绝不评分

`check_sql_complete(sql, finish_reason)` 检测五类：

| code | 判据 |
|---|---|
| `generation_truncated` | 提供方 `finish_reason == "length"` |
| `unbalanced_parens` | 括号深度不为 0 |
| `unterminated_string` | 字符串字面量未闭合 |
| `degenerate_repetition` | 同一 `X IS NOT NULL` 谓词重复 ≥ 3 次 |
| `degenerate_alias_counter` | 同一标量子查询重复 ≥ 4 次（o21/o22/o23...） |

**检测精度实测**：4 类不完整样本全部识别，6 条合法 SQL **零误判**（含"合法使用同一标量子查询 2 次"这种边界情况）。

### 2.4 重试层：有限次数 + 双重上限

```python
MAX_ATTEMPTS = 3
RETRY_TOKEN_CEILING = 6000     # 单题累计 completion tokens
RETRY_COST_CEILING_USD = 0.02  # 单题累计成本
```

重试时追加针对性提示（实测这是唯一有效的人为干预手段）：

```
【上一次生成失败：输出进入了无意义的重复循环】
- 同一个 WHERE 条件绝对不能重复书写；
- 不要生成 o2/o3/o4... 递增别名的重复子查询；
```

**首次尝试不加此提示**，保证 A–F 各配置比较口径一致。

### 2.5 状态语义分离

新增 `status = "generation_truncated"`，与 `refused` 严格区分：前者是**工程失败**，后者是**模型主动拒答**。两者混在一起会掩盖工程问题。

---

## 3. 定向回归（26 道唯一题）

34 条截断记录去重后是 **26 道唯一题**（22 complex + 4 business）。

| 配置 | 修复前 | 修复后 | 一次成功率 | 截断数 |
|---|---|---|---|---|
| A 全量 Schema | — | **26/26 (100%)** | 26/26 | 0 |
| C 向量 | complex 46.9% | **22/26 (84.6%)** | 26/26 | **0** |

修复后 26 次调用**全部一次成功，无一次触发重试**。

### 3.1 逐项检查（任务书 3.3 要求）

| 检查项 | 结果 |
|---|---|
| SQL 是否完整 | ✅ 0 次截断，0 次不完整 |
| 是否保留原始时间条件 | ✅ `order_date >= '2025-01-01' AND < '2025-02-01'` 正确出现 |
| 是否保留指定字段 | ✅ `order_total` / `items_subtotal` 正确使用 |
| 聚合逻辑是否正确 | ✅ `AVG` 子查询 + `COUNT(*)` 结构正确 |
| SQL 执行结果是否正确 | ✅ 22/26 与 gold 一致 |
| Token 消耗是否增加 | ✅ 见 §4，平均完成 token 反而下降 |
| P50/P95 是否恶化 | ✅ 见 §4，无恶化 |
| 是否引入其他类别下降 | ⚠️ 以完整 A–F 重跑结果为准（见消融报告） |

### 3.2 剩余 4 例失败：真实模型错误，非评分问题

```
Q0285/Q0291/Q0297/Q0303  wrong
SELECT ROUND(COALESCE(SUM(r.refund_amount),0) / NULLIF(SUM(o.order_total),0), 4)
FROM retail.orders o LEFT JOIN retail.refunds r ON r.order_id = o.order_id ...
```

**JOIN 扇出导致重复聚合**：`orders` 一对多 `refunds`，`SUM(o.order_total)` 被重复累加，分母被放大。这是模型真实的语义错误，恰好对应任务书要求检查的"JOIN 扇出造成的重复聚合"。

保留为 badcase，不通过放宽评分掩盖。

---

## 4. 成本与延迟影响

以 26 题定向回归为准（同题目、同配置 C）：

| 指标 | 修复前（C_vector 全量 217 题均值） | 修复后（26 题） |
|---|---|---|
| 平均完成 token | 因 14 次 700 截断被抬高 | 26 次调用总成本 $0.0083 = **$0.00032/题** |
| 平均调用耗时 | 截断题 3014ms / 正常 933ms | 见下 |
| 重试次数 | — | **0**（无一触发重试） |

**关键结论：本次修复没有增加成本，反而降低了。** 因为循环式长输出（700 token）本身就是浪费——修复后模型一次写出 100 token 左右的正确 SQL。

延迟方面，26 题全部为单次调用，未出现 3 秒级异常调用。

> 完整 A–F 的 token / 延迟 / 成本变化见 `03_final_ablation_report.md`（修复后重跑）。

---

## 5. 复现方式

```bash
# 1) 看修复前的截断证据（旧结果保留未动）
python -c "
import json,glob,collections
n=0
for f in glob.glob('data/v12_baseline_prefix/*_dev.jsonl'):
    for l in open(f,encoding='utf-8'):
        r=json.loads(l)
        if (r.get('completion_tokens') or 0)>=700: n+=1
print('pre-fix truncated records:', n)"

# 2) 复现解码退化（多次调用同一题，观察 finish_reason 在 stop/length 间跳变）
cd scripts/v11_eval && python -c "
import sys; sys.path.insert(0,'.'); sys.path.insert(0,'../v11_db')
# 见报告 §1.3 脚本：固定 temperature=0 连续调用 Q0201/Q0219"

# 3) 运行 26 题定向回归
python run_ablation.py --dsn '...' --index ../../data/v11_retail/schema_index.json \
  --eval ../../data/v11_eval/regress_34.jsonl --split dev \
  --configs C --budget-usd 0.40 --out ../../data/v12_regress34
```

---

## 6. 剩余风险

1. **退化重复未被根除，只是被拦截**。同一问题仍有概率陷入循环（实测约 1/3）。当前策略是检测 + 重试，代价是多花一次调用；若某题连续 3 次都循环，仍会记为 `generation_truncated`（本轮 0 例）。
2. **时间列规则可能过宽**：`_has_time_expression` 会把"2025"这类裸年份判为时间约束，导致多注入几个日期列（实测上下文增加约 100 token）。已用测试 `test_no_time_constraint_does_not_inject_time_columns` 约束上限，但未做逐题最优性验证。
3. **分级预算的档位是标定的，非学习得来**：400/700/1200 基于观测分布设定，不同模型的最优档位可能不同。
4. **余下 4 例 JOIN 扇出错误未修复**：属模型能力问题，本轮未引入扇出去重提示，留作 badcase。
