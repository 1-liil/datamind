
"""DataMind Agent: Workflow 与 Agent 对照评测。"""

import sys
from decimal import Decimal
from time import perf_counter
from uuid import UUID

from sqlmodel import Session

from app.core.db import engine
from app.core.llm_client import generate_sql, generate_answer
from app.models import Dataset, User
from app.agent.orchestrator import AgentHarness
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools


def number(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a number")
    return Decimal(str(value))


def normalize(kind, rows):
    """按题目语义比较结果，不依赖 SQL 列别名。"""
    try:
        if kind in ("count", "sum"):
            if len(rows) != 1 or len(rows[0]) != 1:
                return None
            return number(next(iter(rows[0].values())))

        if kind == "group":
            result = {}
            for row in rows:
                if "product" not in row or len(row) != 2:
                    return None

                product = str(row["product"])
                if product in result:
                    return None

                amount = next(
                    value
                    for key, value in row.items()
                    if key != "product"
                )
                result[product] = number(amount)

            return result

    except (ValueError, TypeError, KeyError, StopIteration):
        return None

    return None


def run_workflow(question, table_name, columns, tools):
    """原来的固定流程：生成 SQL → 执行 → 解释。"""
    try:
        sql = generate_sql(question, table_name, columns)
        result = tools.execute_sql(sql)

        if not result.ok:
            return {
                "status": "failed",
                "rows": None,
                "error": result.error_code,
            }

        data = result.data
        answer = generate_answer(
            question=question,
            rows=data["rows"],
            executed_sql=data["executed_sql"],
        )

        return {
            "status": "success",
            "rows": data["rows"],
            "answer": answer,
            "sql": data["executed_sql"],
        }

    except Exception as exc:
        return {
            "status": "failed",
            "rows": None,
            "error": type(exc).__name__,
        }


def run_agent(question, table_name, tools):
    """新 Agent：模型选择工具，Harness 受控执行。"""
    harness = AgentHarness(
        planner=DeepSeekPlanner(table_name),
        schema_tool=tools.get_schema,
        sql_tool=tools.execute_sql,
        max_steps=8,
        max_sql_calls=3,
    )

    run = harness.run(question)
    data = run.state.query_result or {}

    return {
        "status": run.status,
        "rows": data.get("rows"),
        "answer": run.answer,
        "sql": data.get("executed_sql"),
        "error": run.error,
        "sql_calls": sum(
            trace.action == "execute_sql"
            for trace in run.state.traces
        ),
    }


def main():
    if len(sys.argv) != 2:
        raise SystemExit(
            "Usage: compare_workflow_agent.py <dataset_uuid>"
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

        schema = tools.get_schema()
        if not schema.ok:
            raise SystemExit("Schema unavailable")

        columns = schema.data["columns"]
        names = {column["name"] for column in columns}

        if not {"product", "sales"}.issubset(names):
            raise SystemExit(
                "Dataset requires product and sales columns"
            )

        cases = [
            (
                "count",
                "这个数据集一共有多少条记录？",
                f"SELECT COUNT(*) FROM {table}",
            ),
            (
                "sum",
                "所有商品的销售总额是多少？",
                f"SELECT SUM(sales) FROM {table}",
            ),
            (
                "group",
                "分别统计每种商品的总销售额。",
                f"SELECT product, SUM(sales) "
                f"FROM {table} GROUP BY product",
            ),
        ]

        summary = {
            "Workflow": [],
            "Agent": [],
        }

        for kind, question, gold_sql in cases:
            gold = tools.execute_sql(gold_sql)

            if not gold.ok:
                raise SystemExit(
                    f"Gold SQL failed: {gold.error_code}"
                )

            expected = normalize(kind, gold.data["rows"])

            print(f"\n=== {kind}: {question} ===")
            print("Expected:", expected)

            for mode, runner in (
                (
                    "Workflow",
                    lambda: run_workflow(
                        question, table_name, columns, tools
                    ),
                ),
                (
                    "Agent",
                    lambda: run_agent(
                        question, table_name, tools
                    ),
                ),
            ):
                start = perf_counter()
                result = runner()
                elapsed = round(
                    (perf_counter() - start) * 1000
                )

                actual = normalize(
                    kind, result.get("rows") or []
                )

                correct = (
                    result["status"] == "success"
                    and actual is not None
                    and actual == expected
                )

                summary[mode].append((correct, elapsed))

                print(f"\n[{mode}]")
                print("Status:", result["status"])
                print("Correct:", correct)
                print("Elapsed:", elapsed, "ms")
                print("SQL:", result.get("sql"))
                print("Actual:", actual)
                print("Error:", result.get("error"))
                print("Answer:", result.get("answer"))

                if mode == "Agent":
                    print(
                        "SQL calls:",
                        result.get("sql_calls"),
                    )

        print("\n=== Comparison Summary ===")

        for mode, records in summary.items():
            passed = sum(ok for ok, _ in records)
            average_ms = sum(
                ms for _, ms in records
            ) / len(records)

            print(
                f"{mode}: "
                f"{passed}/{len(records)} correct, "
                f"average {average_ms:.0f} ms"
            )


if __name__ == "__main__":
    main()
