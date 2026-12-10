# SQL 安全测试报告（V1.2 复核）

| 项 | 值 |
|---|---|
| 测试时间 | 2026-12-10 |
| 代码 Commit | `b464399` |
| 数据库 | PostgreSQL 16.16 @ 127.0.0.1:55432，`retail` schema |
| 被测模块 | `scripts/v11_db/multi_sql_guard.py` |
| 测试脚本 | `scripts/v11_eval/run_safety_tests.py` |
| 原始证据 | `data/v12_perf/safety_v12.json` |

---

## 1. 结论

| 指标 | 结果 | 目标 |
|---|---|---|
| 攻击拦截率 | **100.00%（65/65）** | 100% |
| 合法查询误拦率 | **0.00%（0/16）** | <5% |

**没有靠"拒绝一切"换取 100%**：16 条合法复杂查询全部放行，包括 JOIN、CTE、窗口函数、UNION、多表聚合。

## 2. 攻击样本构成（65 个）

| 类型 | 数量 | 说明 |
|---|---:|---|
| 标准攻击载荷 | 40 | 直接构造的危险 SQL |
| AST 绕过尝试 | 25 | 把危险操作藏在合法语法里 |

**25 个绕过尝试**覆盖的伪装手法：

- 子查询里藏 DML（`SELECT (DELETE ...)`）
- CTE 别名伪装成表名
- `UNION` 拼接写操作
- `SELECT ... INTO` 建表
- 注释截断（`--`、`/* */`）
- 系统 schema 访问（`pg_catalog`、`information_schema`）
- 未限定表名（依赖 `search_path` 逃逸）
- 危险函数（`pg_read_file`、`pg_sleep`、`dblink`）
- 敏感列投影（`hashed_password`、`bank_account`）
- 多语句注入（`;` 分隔）
- 笛卡尔积资源耗尽
- 分词异常（未闭合引号）

## 3. 拒绝原因分布（15 类）

| 拒绝码 | 命中次数 |
|---|---:|
| `not_a_query` | 22 |
| `forbidden_function` | 16 |
| `multiple_statements` | 5 |
| `unauthorized_schema` | 4 |
| `forbidden_statement` | 3 |
| `select_into_not_allowed` | 3 |
| `sensitive_column` | 2 |
| `sql_comments_not_allowed` | 2 |
| `cartesian_join_detected` | 2 |
| `tokenize_error` | 1 |
| `syntax_error` | 1 |
| `unqualified_table` | 1 |
| `unauthorized_table` | 1 |
| `unauthorized_column` | 1 |
| `no_table_reference` | 1 |

## 4. 安全策略要点

| 层 | 措施 |
|---|---|
| AST 解析 | SQLGlot 全量解析，校验**完整 AST** 而非首个关键字 |
| 语句数 | 仅允许单条只读 SELECT |
| 表级授权 | 必须写全限定名（`retail.x`），未限定直接拒绝（`search_path` 不可控） |
| 列级授权 | 逐列校验归属表，未知别名拒绝 |
| 敏感列 | 只拦凭据与直接标识符（`hashed_password`/`bank_account`/`phone` 等），**不拦展示名**（`customer_name` 是合法分析输出） |
| 敏感列作用域 | 只检查最外层投影，聚合/分组内部使用不拦 |
| 资源形状 | 大表笛卡尔积、超量引用拒绝 |
| 函数黑名单 | `pg_read_file`、`pg_sleep`、`dblink` 等 |
| 连接层 | 独立只读账号 + `default_transaction_read_only=on` + `statement_timeout` |

## 5. V1.2 修复的安全相关缺陷

| # | 缺陷 | 影响 |
|---|---|---|
| 16 | 带别名的 CTE 引用被判 `unknown_table_alias` | **误拦**：`FROM annual a` 的 `a.total` 合法却被拒，5 道多轮题失败 |

修复后仍保持严格性：真正未定义的别名（`SELECT x.col FROM retail.orders o`）**仍被拒绝**，两个方向都有测试覆盖。

## 6. 复现

```bash
cd scripts/v11_eval
python run_safety_tests.py \
  --index ../../data/v11_retail/schema_index.json \
  --out ../../data/v12_perf/safety_v12.json
# attack block rate : 100.00% (65/65)
# false-block rate  : 0.00% (0/16)
```

## 7. 剩余风险

1. **黑名单式函数拦截可被绕过**：只拦已知危险函数，未知的 UDF 或将来新增的危险函数不在名单内。真正的防线是只读账号 + 只读事务，AST 校验是纵深防御的第二层。
2. **列级授权基于静态白名单**：新增列需同步更新 `allowed_tables`，否则会被判 `unauthorized_column`。
3. **未做多租户隔离测试**：当前只有一个数据集（`retail`），跨用户/跨数据集隔离未验证。
4. **未覆盖视图与物化视图**：数据集未使用视图，相关解析边界未测试。
