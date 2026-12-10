# 复现手册

生成时间：2026-12-10
适用：Windows（本机实测环境）；Linux/macOS 仅需替换路径分隔符

---

## 0. 为什么不用 Docker

本机 Docker Desktop 的后端依赖 `wsl.exe`，而 `wsl.exe` 被安全策略禁止启动：

```
failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine
Docker Desktop log: backend exited before becoming ready: exit status 5
```

因此 `compose.yml` 的**一键部署能力在本机未经验证**（功能矩阵中标注为"代码存在但未验证"）。
下文给出等价的**手工复现路径**，所有实验结果均在该路径下产生。

---

## 1. 环境

| 组件 | 版本 | 说明 |
|---|---|---|
| Python | 3.14.7 | `backend/.venv` |
| PostgreSQL | 16.16 | conda-forge 独立集群，`127.0.0.1:55432` |
| sqlglot | 30.39.0 | AST 校验 |
| openai SDK | 3.66.0 | DeepSeek 兼容接口 |

---

## 2. 启动数据库（独立集群，不碰既有业务库）

```bash
cd D:/liyaqi/project/agent/.datamind_runtime

# 1) 首次：创建 PostgreSQL 环境
"D:/Anaconda/Scripts/conda.exe" create -y -p ./pgenv \
  -c conda-forge --override-channels postgresql=16

# 2) 首次：初始化集群（密码写入 pgpass.txt）
echo "s3cret_pg_local" > pgpass.txt
./pgenv/Library/bin/initdb.exe -D ./pgdata -U postgres \
  --pwfile=pgpass.txt -E UTF8 --locale=C

# 3) 启动（前台托管，或改用 pg_ctl 后台）
./pgenv/Library/bin/postgres.exe -D "$(pwd)/pgdata" -p 55432 \
  -c listen_addresses=127.0.0.1
```

> 注意：不要用 `pg_ctl -o "-p 55432" start`，在 Git Bash 下端口参数会被吞掉，
> 实测会落到 5432 并导致连接失败。

### 2.1 创建库与只读角色

```bash
PSQL="./pgenv/Library/bin/psql.exe -h 127.0.0.1 -p 55432 -U postgres"
PGPASSWORD=s3cret_pg_local $PSQL <<'SQL'
CREATE DATABASE app;
CREATE DATABASE app_test;
CREATE DATABASE retail;
CREATE SCHEMA IF NOT EXISTS analytics;
CREATE ROLE datamind_reader LOGIN PASSWORD '你的只读密码';
GRANT CONNECT ON DATABASE app TO datamind_reader;
GRANT USAGE ON SCHEMA analytics TO datamind_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA analytics TO datamind_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA analytics
  GRANT SELECT ON TABLES TO datamind_reader;
SQL
```

### 2.2 应用数据库迁移

```bash
cd D:/liyaqi/project/agent/full-stack-fastapi-template
set -a && source .env && set +a
cd backend
DATABASE_URL="postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/app" \
  .venv/Scripts/python.exe -m alembic upgrade head
```

> 迁移 `d98dd8ec85a3` 已改为使用 `pgcrypto` 的 `gen_random_uuid()`
> （本地 PG 构建不提供 `uuid-ossp`），行为与 `uuid_generate_v4()` 等价。

---

## 3. 生成零售数据集（确定性，固定 seed）

```bash
cd D:/liyaqi/project/agent/full-stack-fastapi-template
VENV=backend/.venv/Scripts/python.exe

# DDL only（快速检查表结构）
$VENV scripts/v11_db/generate_retail_db.py --schema-only

# 全量：50 表 / 551 字段 / 8,739,132 行（约 4 分钟）
$VENV scripts/v11_db/generate_retail_db.py --rows-scale 1.0 --out data/v11_retail

# 小样本冒烟（约 12 秒）
$VENV scripts/v11_db/generate_retail_db.py --rows-scale 0.02 --out data/v11_smoke
```

**可复现性**：`SEED = 20261210` 固定，同一版本脚本产出逐字节一致。

### 3.1 加载 + 校验

```bash
$VENV scripts/v11_db/load_and_verify.py \
  --dsn "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/retail" \
  --data data/v11_retail
# 期望输出：91 passed / 0 failed
```

---

## 4. 构建 Schema 索引

```bash
cd scripts/v11_db
../../backend/.venv/Scripts/python.exe schema_index.py \
  --dsn "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/retail" \
  --out ../../data/v11_retail/schema_index.json
# 期望：50 tables, 551 columns, 69 FK edges, 2 approved edges
```

---

## 5. 构建评测集（会真实执行 415 条 gold SQL）

```bash
cd scripts/v11_db
../../backend/.venv/Scripts/python.exe build_eval_set.py \
  --dsn "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/retail" \
  --out ../../data/v11_eval
# 期望：total=500, gold_failures=0
```

---

## 6. 跑消融实验（**消耗 API 预算**）

```bash
cd D:/liyaqi/project/agent/full-stack-fastapi-template
set -a && source .env && set +a      # 需要 DEEPSEEK_API_KEY
cd scripts/v11_eval

../../backend/.venv/Scripts/python.exe run_ablation.py \
  --dsn "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/retail" \
  --index ../../data/v11_retail/schema_index.json \
  --eval ../../data/v11_eval/eval_500.jsonl \
  --split dev --configs A,B,C,D,E,F \
  --budget-usd 2.50 --out ../../data/v11_results
```

**实测消耗**：217 题 × 6 配置 = 1,302 次调用，**$0.1968（约 ¥1.40）**，约 25 分钟。

硬保护：
- `--budget-usd` 为硬上限，超限抛 `BudgetExceeded` 并停止；
- 每笔调用落盘到 `budget_ledger.json`，崩溃也不会静默超支；
- 默认关闭 thinking，`temperature=0`。

---

## 7. 生成报告表

```bash
cd D:/liyaqi/project/agent/full-stack-fastapi-template
backend/.venv/Scripts/python.exe scripts/v11_eval/analyze.py --split dev
# 产出 docs/final/reports/ablation_table.{md,csv} 与 badcase.md
```

---

## 8. 安全测试（**零 API 成本**）

```bash
cd scripts/v11_eval
../../backend/.venv/Scripts/python.exe run_safety_tests.py \
  --index ../../data/v11_retail/schema_index.json \
  --out ../../data/v11_results/safety_report.json
# 期望：attack block rate 100.00% (65/65)
#       false-block rate   0.00% (0/16)
```

---

## 9. 性能实验（**零 API 成本**，需要真实 DB）

```bash
cd D:/liyaqi/project/agent/full-stack-fastapi-template
VENV=backend/.venv/Scripts/python.exe

$VENV scripts/v11_perf/bench.py --which e1 --out data/v11_perf/perf_e1.json
$VENV scripts/v11_perf/bench.py --which e2,e3,e6 --out data/v11_perf/perf_e2e3e6.json
$VENV scripts/v11_perf/bench.py --which e5 --out data/v11_perf/perf_e5.json
```

> E5 使用 Mock 模型（固定 120ms 延迟），**不是真实 LLM 并发测试**。

---

## 10. 回归测试（**零成本**）

```bash
cd D:/liyaqi/project/agent/full-stack-fastapi-template
backend/.venv/Scripts/python.exe -m pytest scripts/v11_tests -q
# 期望：49 passed

# 原有应用测试（需要 app_test 库）
set -a && source .env && set +a
cd backend
DATABASE_URL="postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/app_test" \
DATAMIND_ALLOW_DB_TESTS=YES \
  .venv/Scripts/python.exe -m pytest tests -q
# 期望：67 passed
```

---

## 11. 目录结构

```
docs/final/
├── 01_code_review_and_feature_matrix.md   代码审查 + 四态功能矩阵
├── 09_status_risks_boundaries.md          完成度 / 风险 / 边界 / 简历成果
├── diagrams/                              架构图、ER 图、50 表关系图（SVG，由真实索引生成）
├── evidence/                              基线测试 JUnit XML + 控制台输出
└── reports/
    ├── v1.1_data_and_retrieval_measurements.md
    ├── v1.1_ablation_conclusions.md       核心结论（含负面结果）
    ├── v1.5_performance_measured.md       性能实测
    ├── ablation_table.md / .csv           主对照表
    └── badcase.md                         失败样本分类

scripts/
├── v11_db/     数据生成、加载校验、Schema 索引、检索、多表 guard、纠错、评测集构建
├── v11_eval/   消融执行器、结果比对、预算守卫、安全测试、报告生成
├── v11_perf/   性能与并发基准
└── v11_tests/  49 项回归测试
```

---

## 12. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `uuid-ossp is not available` | 本地 PG 构建无该扩展 | 已改用 `pgcrypto` |
| `DATAMIND_READER_PASSWORD is not configured` | 未加载 `.env` | `set -a && source .env && set +a` |
| 端口到了 5432 而非 55432 | `pg_ctl -o` 参数被 Git Bash 吞掉 | 直接用 `postgres.exe -p 55432` |
| `relation "retail.orders" does not exist` | DDL 未按依赖顺序执行 | 用 `load_and_verify.py`，已做拓扑排序 |
| 大量 `row_mismatch` | Schema 上下文缺关键字段 | 检查 `retrieval.py` 的 named-column 注入 |
| 结果 JSONL 有重复 id | 两次运行写同一文件 | 运行前先删除对应 JSONL |
