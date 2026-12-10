# 自动化测试与数据完整性报告（V1.2）

| 项 | 值 |
|---|---|
| 测试时间 | 2026-12-10 |
| 代码 Commit | `0a2539d` |
| PostgreSQL | 16.16 @ 127.0.0.1:55432（隔离集群） |
| 测试证据 | `docs/final/evidence/v12_pytest_v11.xml`、`v12_pytest_app.xml` |
| 数据校验证据 | `data/v11_retail/consistency_report.json` |
| 上一版报告 | `_superseded/06_tests_and_data_integrity_v11.md`（139 通过 / 1 skip） |

---

## 1. 汇总

| 套件 | 收集 | 通过 | 跳过 | 失败 |
|---|---:|---:|---:|---:|
| `backend/tests`（原有应用测试） | 67 | **67** | 0 | 0 |
| `scripts/v11_tests`（V1.1/V1.2 新增） | 93 | **93** | **0** | 0 |
| **合计** | **160** | **160** | **0** | **0** |

> **本轮已消除全部 skip。** 上一轮存在的 1 项 skipped 是
> `orders not retrieved by this config (separate issue)`。按任务书要求"不能直接把 skipped 计为通过"，
> 本轮把它处理掉了——而且不是改成跳过，而是**缺陷本身被修复了**：
> 时间列注入规则让 `retail.orders` 对全部五个检索配置都能进入 top-K，
> 该断言已改为硬性断言（`TestTableRecallForComplexQuestions`）。

## 2. 新增测试明细（+21 项，45 → 93）

| 测试类 | 项数 | 覆盖内容 |
|---|---:|---|
| `TestDBPool::TestExclusiveCheckout` | 2 | 独占借用不超池大小；并发时落到不同后端 PID |
| `TestDBPool::TestErrorHandling` | 3 | 异常 rollback；**吞异常仍 rollback**；获取超时有界 |
| `TestDBPool::TestLifecycle` | 3 | 关闭幂等；关闭后拒绝借用；池大小必须 ≥1 |
| `TestDBPool::TestEnvConfig` | 3 | 环境变量生效；超大池被拒；默认值正确 |
| `TestTemporalRepresentationEquivalence` | 5 | 月份字符串 ↔ 月初日期等价；15:30 不等于其日期 |
| `TestTableRecallForComplexQuestions` | 2 | 五个检索配置对复杂题均能召回 `orders` |
| 检索注入相关 | 3 | 命名列强制注入 / 时间约束注入 / 无时间约束不注入 |

## 3. 连接池不变量验证（任务书 5.9、5.10）

| 要求 | 测试 | 结果 |
|---|---|---|
| 并发任务各自独占连接 | `test_never_more_than_size_concurrent` | 50 线程 / 池 4，峰值并发 = 4 ✅ |
| 同一连接不被多线程共用 | `test_distinct_backends_under_concurrency` | 12 任务落在 2–3 个不同 PID ✅ |
| 异常也正确归还 | `test_raised_exception_rolls_back_and_returns` | rollback+1，槽位可复用 ✅ |
| 调用方吞异常也不污染池 | `test_swallowed_sql_error_still_rolls_back` | **本轮发现并修复的真实缺陷** ✅ |
| 有界等待与明确超时 | `test_acquire_timeout_is_bounded` | 0.25s 配置 → 实测 0.2–2.0s 内抛 `PoolTimeout` ✅ |
| 优雅关闭幂等 | `test_close_is_idempotent_and_rejects_new_acquires` | 二次 close 不抛错，之后借用抛 `PoolClosed` ✅ |
| 不得靠加连接掩盖瓶颈 | `test_absurd_pool_size_rejected` | 池大小 >64 直接抛错 ✅ |
| 压力测试零泄漏 | `data/v12_perf/pool_stress.json` | 8/16/24 并发，`leases_leaked=0`，错误率 0% ✅ |

## 4. 数据完整性：91/91

```bash
python scripts/v11_db/load_and_verify.py \
  --dsn postgresql://postgres:***@127.0.0.1:55432/retail \
  --data data/v11_retail --skip-load
# [done] 91 passed / 0 failed
```

| 分组 | 内容 | 结果 |
|---|---|---|
| R1 外键完整性 | 71 条声明关系的孤儿行检测 | 71/71 通过 |
| R2–R9 会计与结构不变量 | 订单金额恒等式、明细对账、支付/退款上限、成本一致、主键唯一、枚举合法 | 18/18 通过 |
| R10 非空覆盖率 | 10 个金额列非空率 ≥99.5% + `order_total` 存在正值 | 11/11 通过 |

> R10 是上一轮补的：此前的 R2/R3 用 `SUM(x)=SUM(x)` 校验，当整列为 NULL 时两侧都是 NULL 也会"通过"。

## 5. SQL 安全：65/65 拦截，0/16 误拦

| 指标 | 结果 |
|---|---|
| 攻击拦截率 | **100.00%（65/65）** |
| 合法查询误拦率 | **0.00%（0/16）** |
| 证据 | `data/v12_perf/safety_v12.json` |

65 个攻击 = 45 个标准载荷 + 20 个 AST 绕过尝试（子查询藏 DML、CTE 别名伪装、UNION 注入、`SELECT INTO` 等）。

## 6. Decimal 与多轮比较

| 检查 | 结果 |
|---|---|
| `Decimal("12.50")` == `12.5` == `"12.50"` | ✅ |
| 大额 Decimal 精度不丢失（2,394,931,981.31） | ✅ |
| NULL == NULL，NULL ≠ 0 | ✅ |
| 多轮 3 轮全部匹配才判对 | ✅ |
| 任一轮错误则判错 | ✅ |
| 月份表示等价（`2025-01` ↔ `2025-01-01`） | ✅ 新增 |
| 15:30 的 datetime ≠ 其日期 | ✅ 新增 |

## 7. V1.2 发现并修复的缺陷（本轮新增）

| # | 缺陷 | 如何发现 | 影响 |
|---|---|---|---|
| 12 | 合法拒答被判为"不完整"并重试 3 次 | A 配置 48 道安全题全部 `generation_truncated` 但 `finish_reason=stop` | 安全性从 8/57 崩溃；每次拒答浪费 3 倍调用 |
| 13 | `to_char` 与 `date_trunc` 结果被判不等 | Q0482 数值完全一致（6801/6344/7045）却判错 | 正确回答被计为错误 |
| 14 | 比例题未说明单位 | 模型返回百分比 6.0350，gold 返回 0.0604 | 4 道题存在真实歧义 |
| 15 | 池超时把 P95 钉在 5s | 32 并发 P95 恒为 5000ms | 延迟指标不可读 |

## 8. 复现命令

```bash
# 应用测试
cd backend
DATABASE_URL="postgresql://postgres:***@127.0.0.1:55432/app_test" \
DATAMIND_ALLOW_DB_TESTS=YES \
DATAMIND_READER_PASSWORD="***" \
  .venv/Scripts/python.exe -m pytest tests -q

# V1.1/V1.2 测试（需要真实库，否则连接池类自动 skip）
RETAIL_DSN="postgresql://postgres:***@127.0.0.1:55432/retail" \
  .venv/Scripts/python.exe -m pytest scripts/v11_tests -q

# 数据完整性
python scripts/v11_db/load_and_verify.py --dsn "..." --data data/v11_retail --skip-load

# SQL 安全
cd scripts/v11_eval && python run_safety_tests.py \
  --index ../../data/v11_retail/schema_index.json --out ../../data/v12_perf/safety_v12.json
```

## 9. 剩余风险

1. **160 项测试不覆盖真实 LLM 行为**：所有 LLM 相关验证要么用 stub，要么靠独立评测脚本。模型输出的非确定性无法用单元测试约束。
2. **连接池测试依赖外部数据库**：未设置 `RETAIL_DSN` 时相关用例会 skip，CI 环境需注意这一前提。
3. **`backend/tests` 仍是 67 项未增减**：本轮改动只触及 `config.py` / `db.py` / `readonly_db.py` 的池参数，这部分原有用例未覆盖池行为，覆盖由新增的 11 项专门测试补足。
