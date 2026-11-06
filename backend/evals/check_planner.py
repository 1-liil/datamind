
from app.agent.planner import DeepSeekPlanner
from app.agent.orchestrator import AgentState

from sqlglot import parse_one, exp


# 1. 创建 DeepSeek Planner
table_name = "ds_" + "0" * 32

planner = DeepSeekPlanner(
    table_name=table_name
)


# 2. 模拟用户提问
state = AgentState(
    question="这份数据一共有多少条销售记录？"
)


# 3. 第一次调用：应该获取 Schema
decision1 = planner(state)

print("第一次决策：", decision1.action)

assert decision1.action == "get_schema"


# 4. 模拟 Schema 已经获取成功
state.schema = {
    "table": f"analytics.{table_name}",
    "columns": [
        {"name": "product", "type": "VARCHAR"},
        {"name": "sales_amount", "type": "INTEGER"},
    ],
}


# 5. 第二次调用：应该生成 SQL
decision2 = planner(state)

print("第二次决策：", decision2.action)
print("生成 SQL：", decision2.sql)

assert decision2.action == "execute_sql"


# 6. 检查生成 SQL 的结构
tree = parse_one(
    decision2.sql,
    read="postgres"
)

assert tree.find(exp.Count) is not None, (
    "错误：没有使用 COUNT"
)

assert tree.find(exp.Sum) is None, (
    "错误：不应该使用 SUM"
)

assert tree.find(exp.Group) is None, (
    "错误：不应该使用 GROUP BY"
)

print("SQL structure test OK")
