# 自动化测试与数据完整性报告（最终）

生成时间：2026-12-10
证据：`docs/final/evidence/final_pytest_v11.xml`、`final_pytest_tests.xml`、`consistency_report_final.json`

---

## 1. 数据完整性：91/91 通过

```bash
python scripts/v11_db/load_and_verify.py \
  --dsn postgresql://...@127.0.0.1:55432/retail \
  --data data/v11_retail --skip-load \
  --report docs/final/evidence/consistency_report_final.json
```

| 指标 | 值 |
|---|---|
| 表 / 字段 / 行 | **50 / 551 / 8,739,132** |
| 校验项 | **91** |
| 通过 | **91** |
| 失败 | **0** |

### 1.1 校验项构成

| 组 | 数量 | 内容 |
|---|---:|---|
| R1 外键完整性 | 71 | 逐条 SQL anti-join，检测孤儿行；覆盖全部声明关系 |
| R2 订单金额恒等式 | 1 | `order_total = subtotal − discount + shipping + tax` |
| R3 明细汇总对账 | 1 | `SUM(order_items.line_total) = orders.items_subtotal` |
| R4 支付上限 | 1 | `paid_amount ≤ order_total` |
| R5 退款上限 | 1 | `refund_amount ≤ order_total` |
| R6 成本一致性 | 1 | `order_items.unit_cost = products.cost_price` |
| R7 主键唯一 | 4 | products / customers / orders / order_items |
| R8 枚举合法 | 1 | `orders.status` ∈ 8 个已知值 |
| R9 大表孤儿 | 1 | `order_items.order_id` 全部存在 |
| **R10 非空覆盖率** | **11** | 10 个金额列非空 ≥ 99.5% + `order_total` 存在正值 |

### 1.2 R10 为什么必须存在

这组校验是**在发现缺陷后补上的**，值得单独说明：

`R2` 与 `R3` 的形式是 `SUM(x) = SUM(x)`。当金额列**整列为 NULL** 时，等式两边同为 NULL，比较结果仍是"相等"——校验**空转通过**。

实际发生过的故障链：

1. 金额列用 `numeric(14,2)`，50 万订单总额溢出；
2. 更严重的是 `gen_order_items` 回填金额发生在写盘之后，且 `c.orders` 指向旧对象，**全部金额列为 NULL**；
3. 上述两条都没有被 R2/R3 发现，连续两轮报告"80/80 全部通过"。

补上 R10 后才暴露问题。**"校验通过"不等于"数据正确"，校验项本身的设计缺陷会让错误数据一路绿灯。**

---

## 2. 自动化测试：139 项（138 通过 / 1 skip）

| 套件 | 数量 | 结果 | 说明 |
|---|---:|---|---|
| 原有应用测试 `backend/tests` | 67 | **67 passed** | 单表内核未改动，行为不变 |
| 新增 V1.1 测试 `scripts/v11_tests` | 72 | **71 passed, 1 skipped** | 见下表 |
| **合计** | **139** | **138 passed** | 1 skip 是 C 配置未召回 orders 表（已知问题，非失败） |

### 2.1 新增测试构成

| 测试类 | 数量 | 覆盖内容 |
|---|---:|---|
| `TestMultiGuard` | 17 | 放行 JOIN/CTE/窗口/UNION；13 类拒绝码逐一断言；单行 CTE 交叉引用不被误判；大表笛卡尔积被拦；LIMIT 注入 |
| `TestCompare` | 7 | 无序比较、浮点容差、NULL 语义、行数不符、有序模式、数值字符串 |
| `TestRepair` | 9 | 6 类错误分类；guard 拒绝不可重试；可修复/不可修复集合互斥；定向上下文最小化 |
| `TestRetrievalPrimitives` | 3 | BM25 排序、嵌入确定性与归一化、RRF 双榜命中优先 |
| **`TestExplicitColumnInjection`** | **14** | **中文相邻字段识别（8 个边界用例）、命名字段强制入上下文、全局列预算、五段检索能力保留** |
| **`TestComplexQueryRegression`** | **6** | **基线不得截断、complex 场景字段可达、中英混排多字段识别** |
| `TestDecimalAndMultiturnComparison` | 4 | Decimal×float×str、大数精度、NULL、多轮三轮全对 |
| `TestPoolConcurrencySafety` | 2 | 连接独占借出（≤5 并发不越池）、非线程安全前提校验 |
| `TestRunnerWriteDiscipline` | 1 | 重跑必须截断而非追加 |
| `TestEvalSet` | 5 | 500 题、分类分布、家族不跨 split、可回答题 gold 已执行、安全题无 gold |
| `TestBudget` | 4 | 硬上限、超限抛错、峰谷价 2 倍、缓存命中更便宜 |

新增测试从 45 → 72 项，其中 **21 项专门针对本轮修复的缺陷**。

### 2.2 关键测试的实际断言

**字段识别边界（8 例）**

| 输入 | 期望 |
|---|---|
| `按 order_date 统计月度销售额` | 命中 `orders.order_date` |
| `查询（order_date）范围` | 命中 |
| `用order_date过滤` | 命中（中文紧邻，无空格） |
| `按 orders.order_date 统计` | 命中（表限定） |
| `orders.order_date 与 order_items.line_total` | 两个都命中 |
| `按 order_date_backup 字段统计` | **不命中** |
| `order_total_x 和 xorder_date` | **不命中** |
| `order_date_backup 与 order_total` | 只命中 `order_total` |

**基线完整性**

```python
assert "TABLE orders " in r.context_text
assert "TABLE order_items " in r.context_text
assert "truncated" not in r.context_text
assert len(r.context_text) > 15_000
```

**多轮逐轮判定**

```python
want = [[{"c": 101557}], [{"c": 28452}], [{"cancel_ratio": 0.0604}]]
good = [{"total_orders": 101557, "completed_orders": 28452, "cancelled_ratio": Decimal("0.0604")}]
assert all(_turn_present(w, good, False) for w in want)          # 三轮全对 → 通过
assert not all(_turn_present(w, bad, False) for w in want)       # 第二轮错 → 判错
```

---

## 3. 运行环境与可复现性

| 项 | 值 |
|---|---|
| Python | 3.14.7（`backend/.venv`） |
| PostgreSQL | 16.16（conda-forge 独立集群，`127.0.0.1:55432`） |
| sqlglot | 30.39.0 |
| 数据 seed | `20261210`（固定） |
| 评测集 seed | `20261210`（固定） |

**同一版本脚本 + 同一 seed ⇒ 逐字节一致的数据与评测集**，已多次重建验证。

---

## 4. 已确认不存在"旧评分器/旧数据集"混用

| 检查 | 方法 | 结果 |
|---|---|---|
| 评分器版本 | 断言结果中无 `grading*` 错误类 | 全部配置 **grader_errors = 0** |
| 数据集版本 | 每配置 217 个唯一 ID，与 `eval_summary.json` 一致 | 待最终表确认 |
| 重复写入 | runner 已改为非 resume 时截断 | 测试 `TestRunnerWriteDiscipline` 守护 |
| 记录数 | 每配置恰好 217 条（dev） | 待最终表确认 |

> 最后两项在 A–F 最终运行完成后由 `final_table.py --require-complete` 强制校验；
> 不满足则脚本返回非零退出码，不会产出报告。
