
"""测试 Agent 能否从一次 SQL 执行失败中恢复。"""

from uuid import UUID

from sqlmodel import Session

from app.core.db import engine
from app.models import Dataset, User
from app.agent.orchestrator import AgentHarness, ToolResult
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools


dataset_id = UUID("7365f635-9e16-47f8-b08c-49afd0c47f88")

with Session(engine) as session:
    dataset = session.get(Dataset, dataset_id)

    if dataset is None or dataset.status != "ready":
        raise SystemExit("Dataset unavailable")

    owner = session.get(User, dataset.owner_id)

    if owner is None:
        raise SystemExit("Dataset owner unavailable")

    tools = DatasetAgentTools(
        dataset_id=dataset.id,
        session=session,
        current_user=owner,
    )

    # 记录 SQL 工具一共被调用多少次
    attempts = {"count": 0}

    def flaky_sql_tool(sql: str) -> ToolResult:
        attempts["count"] += 1

        print(
            f"SQL attempt {attempts['count']}: {sql}"
        )

        # 第一次人为模拟执行失败
        if attempts["count"] == 1:
            return ToolResult(
                ok=False,
                error_code="execution_failed",
                safe_message="数据库发生临时执行错误，请重试查询",
            )

        # 第二次开始使用真正的安全 SQL 工具
        return tools.execute_sql(sql)

    harness = AgentHarness(
        planner=DeepSeekPlanner(
            table_name=f"ds_{dataset.id.hex}"
        ),
        schema_tool=tools.get_schema,
        sql_tool=flaky_sql_tool,
        max_steps=8,
        max_sql_calls=3,
    )

    result = harness.run(
        "这个数据集一共有多少条记录？"
    )

    print("\n=== Agent Recovery Test ===")
    print("Status:", result.status)
    print("Answer:", result.answer)
    print("Error:", result.error)
    print("SQL Attempts:", attempts["count"])

    for trace in result.state.traces:
        print(
            f"Step {trace.step}: "
            f"{trace.action}, "
            f"success={trace.success}, "
            f"error={trace.error_code}"
        )

    # 检查是否真的发生过失败和恢复
    sql_traces = [
        t for t in result.state.traces
        if t.action == "execute_sql"
    ]

    assert len(sql_traces) >= 2
    assert sql_traces[0].success is False
    assert sql_traces[0].error_code == "execution_failed"
    assert any(t.success for t in sql_traces[1:])
    assert result.status == "success", result.error

    # 再检查最终查询结果是否正确
    gold = tools.execute_sql(
        f"SELECT COUNT(*) AS total "
        f"FROM analytics.ds_{dataset.id.hex}"
    )

    assert gold.ok

    actual_rows = result.state.query_result["rows"]
    expected_rows = gold.data["rows"]

    assert len(actual_rows) == 1
    assert len(actual_rows[0]) == 1

    actual = next(iter(actual_rows[0].values()))
    expected = next(iter(expected_rows[0].values()))

    assert actual == expected

    print("Expected:", expected)
    print("Actual:", actual)
    print("Agent Recovery Test OK")
