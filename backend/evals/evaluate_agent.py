
"""DataMind Agent - 基础 SQL 正确性评测。

使用指定数据集，对比 Agent 查询结果与标准 SQL 结果。
只执行只读查询，不修改业务数据。
"""

import sys
from decimal import Decimal
from time import perf_counter
from uuid import UUID

from sqlmodel import Session

from app.core.db import engine
from app.models import Dataset, User
from app.agent.orchestrator import AgentHarness
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools


def normalize_value(value):
    """统一数字格式，避免 2500 和 2500.0 被误判。"""
    if isinstance(value, (int, float, Decimal)) and not isinstance(
        value, bool
    ):
        return f"number:{Decimal(str(value)).normalize()}"

    return f"text:{value}"


def normalize_rows(rows):
    """忽略行顺序和列别名，比较查询结果。"""
    return sorted(
        tuple(
            sorted(normalize_value(value) for value in row.values())
        )
        for row in rows
    )


def main():
    if len(sys.argv) != 2:
        raise SystemExit(
            "Usage: evaluate_agent.py <dataset_uuid>"
        )

    dataset_id = UUID(sys.argv[1])

    with Session(engine) as session:
        dataset = session.get(Dataset, dataset_id)

        if dataset is None or dataset.status != "ready":
            raise SystemExit("Dataset not found or not ready")

        owner = session.get(User, dataset.owner_id)

        if owner is None:
            raise SystemExit("Dataset owner not found")

        table_name = f"ds_{dataset.id.hex}"
        table = f"analytics.{table_name}"

        tools = DatasetAgentTools(
            dataset_id=dataset.id,
            session=session,
            current_user=owner,
        )

        # 先确认表里有 product 和 sales 字段
        schema = tools.get_schema()
        if not schema.ok:
            raise SystemExit(
                f"Schema failed: {schema.error_code}"
            )

        columns = {
            col["name"]
            for col in schema.data["columns"]
        }

        if not {"product", "sales"}.issubset(columns):
            raise SystemExit(
                "Dataset requires product and sales columns"
            )

        # 三道基础评测题
        cases = [
            {
                "name": "记录总数",
                "question": "这个数据集一共有多少条记录？",
                "gold_sql": (
                    f"SELECT COUNT(*) AS total FROM {table}"
                ),
            },
            {
                "name": "销售总额",
                "question": "所有商品的销售总额是多少？",
                "gold_sql": (
                    f"SELECT SUM(sales) AS total_sales FROM {table}"
                ),
            },
            {
                "name": "按商品分组",
                "question": "分别统计每种商品的总销售额。",
                "gold_sql": (
                    f"SELECT product, SUM(sales) AS total_sales "
                    f"FROM {table} GROUP BY product"
                ),
            },
        ]

        passed = 0

        for index, case in enumerate(cases, start=1):
            print(f"\n=== Case {index}: {case['name']} ===")

            # 标准 SQL 的真实执行结果
            gold = tools.execute_sql(case["gold_sql"])

            if not gold.ok:
                raise SystemExit(
                    f"Gold SQL failed: {gold.error_code}"
                )

            # 每道题创建独立的 Agent
            harness = AgentHarness(
                planner=DeepSeekPlanner(table_name),
                schema_tool=tools.get_schema,
                sql_tool=tools.execute_sql,
                max_steps=8,
                max_sql_calls=3,
            )

            started = perf_counter()
            run = harness.run(case["question"])
            elapsed = round(
                (perf_counter() - started) * 1000
            )

            actual = run.state.query_result

            correct = (
                run.status == "success"
                and actual is not None
                and normalize_rows(actual.get("rows", []))
                == normalize_rows(gold.data.get("rows", []))
            )

            if correct:
                passed += 1

            print("Question:", case["question"])
            print("Status:", run.status)
            print("Correct:", correct)
            print("Expected:", gold.data.get("rows"))
            print(
                "Actual:",
                actual.get("rows") if actual else None
            )
            print("Elapsed:", elapsed, "ms")
            print(
                "SQL Calls:",
                sum(
                    trace.action == "execute_sql"
                    for trace in run.state.traces
                ),
            )

        print("\n=== Evaluation Summary ===")
        print("Total:", len(cases))
        print("Passed:", passed)
        print("Failed:", len(cases) - passed)
        print(
            "Accuracy:",
            f"{passed / len(cases) * 100:.1f}%"
        )


if __name__ == "__main__":
    main()
