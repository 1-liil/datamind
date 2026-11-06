
"""验证 DeepSeek 能否根据真实 SQL 错误修正查询。"""

from decimal import Decimal
from uuid import UUID

from sqlmodel import Session

from app.core.db import engine
from app.models import Dataset, User
from app.agent.orchestrator import (
    AgentDecision,
    AgentHarness,
)
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools


DATASET_ID = UUID(
    "7365f635-9e16-47f8-b08c-49afd0c47f88"
)


class InjectWrongSQLPlanner:
    """
    测试专用 Planner。

    第一次查询故意使用错误 SQL，
    后续决策完全交给真实 DeepSeek。
    """

    def __init__(self, real_planner, table):
        self.real_planner = real_planner
        self.table = table
        self.injected = False

    def __call__(self, state):
        if state.schema is None:
            return AgentDecision(action="get_schema")

        if not self.injected:
            self.injected = True

            return AgentDecision(
                action="execute_sql",
                sql=(
                    "SELECT product, "
                    "SUM(product) AS total_sales "
                    f"FROM {self.table} "
                    "GROUP BY product"
                ),
            )

        # 这里才真正调用 DeepSeek 修复
        return self.real_planner(state)


def product_sales(rows):
    """按商品比较销售额，忽略列别名和行顺序。"""
    result = {}

    for row in rows:
        product = str(row["product"])

        values = [
            value
            for key, value in row.items()
            if key != "product"
        ]

        assert len(values) == 1
        assert product not in result

        result[product] = Decimal(str(values[0]))

    return result


def main():
    with Session(engine) as session:
        dataset = session.get(Dataset, DATASET_ID)

        if dataset is None or dataset.status != "ready":
            raise SystemExit("Dataset unavailable")

        owner = session.get(User, dataset.owner_id)

        if owner is None:
            raise SystemExit("Dataset owner unavailable")

        table_name = f"ds_{dataset.id.hex}"
        table = f"analytics.{table_name}"

        tools = DatasetAgentTools(
            dataset_id=dataset.id,
            session=session,
            current_user=owner,
        )

        attempts = []

        def tracked_sql_tool(sql):
            result = tools.execute_sql(sql)

            attempts.append({
                "sql": sql,
                "ok": result.ok,
                "error_code": result.error_code,
            })

            return result

        planner = InjectWrongSQLPlanner(
            real_planner=DeepSeekPlanner(table_name),
            table=table,
        )

        harness = AgentHarness(
            planner=planner,
            schema_tool=tools.get_schema,
            sql_tool=tracked_sql_tool,
            max_steps=8,
            max_sql_calls=3,
        )

        run = harness.run(
            "分别统计每种商品的总销售额。"
        )

        print("\n=== SQL Repair Test ===")
        print("Status:", run.status)
        print("Answer:", run.answer)
        print("Error:", run.error)

        for index, item in enumerate(attempts, 1):
            print(f"\nSQL attempt {index}")
            print("SQL:", item["sql"])
            print("OK:", item["ok"])
            print("Error:", item["error_code"])

        # 第一条 SQL 必须真实执行失败
        assert len(attempts) >= 2, (
            "Agent did not retry SQL"
        )

        assert attempts[0]["ok"] is False
        assert attempts[0]["error_code"] == (
            "execution_failed"
        )

        # 至少存在一次成功的修改后查询
        repaired = any(
            item["ok"]
            and item["sql"] != attempts[0]["sql"]
            for item in attempts[1:]
        )

        assert repaired, (
            "Agent did not successfully repair SQL"
        )

        assert run.status == "success", run.error

        # 使用可信标准 SQL 检查结果
        gold = tools.execute_sql(
            "SELECT product, "
            "SUM(sales) AS total_sales "
            f"FROM {table} "
            "GROUP BY product"
        )

        assert gold.ok, gold.error_code

        actual_data = run.state.query_result
        assert actual_data is not None

        expected = product_sales(
            gold.data["rows"]
        )

        actual = product_sales(
            actual_data["rows"]
        )

        print("\nExpected:", expected)
        print("Actual:", actual)

        assert actual == expected, (
            "Repaired SQL returned incorrect results"
        )

        print("\nSQL Repair Test OK")


if __name__ == "__main__":
    main()
