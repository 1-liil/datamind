
from sqlmodel import Session, select

from app.core.db import engine
from app.models import Dataset, User

from app.agent.orchestrator import AgentHarness
from app.agent.planner import DeepSeekPlanner
from app.agent.tools import DatasetAgentTools


def main():
    with Session(engine) as session:

        # 1. 选择一份已经导入的数据集
        dataset = session.exec(
            select(Dataset).where(
                Dataset.status == "ready"
            )
        ).first()

        if dataset is None:
            raise SystemExit("No ready dataset found")

        # 本地测试中使用真实的数据集所属用户
        owner = session.get(User, dataset.owner_id)

        if owner is None:
            raise SystemExit("Dataset owner not found")

        table_name = f"ds_{dataset.id.hex}"

        print("Dataset:", dataset.name)
        print("Table:", table_name)

        # 2. 创建真实数据库工具
        tools = DatasetAgentTools(
            dataset_id=dataset.id,
            session=session,
            current_user=owner,
        )

        # 3. 创建 DeepSeek 决策器
        planner = DeepSeekPlanner(
            table_name=table_name,
        )

        # 4. 组合成完整 Agent Harness
        harness = AgentHarness(
            planner=planner,
            schema_tool=tools.get_schema,
            sql_tool=tools.execute_sql,
            max_steps=6,
            max_sql_calls=2,
        )

        # 5. 用户提出问题
        question = (
            "这个数据集一共有多少条记录？"
            "请使用阿拉伯数字回答。"
        )

        print("Question:", question)

        # 6. 运行完整 Agent
        result = harness.run(question)

        print("\n=== Agent Run ===")
        print("Status:", result.status)
        print("Answer:", result.answer)
        print("Error:", result.error)

        # 7. 查看每一步的执行轨迹
        print("\n=== Execution Trace ===")

        for trace in result.state.traces:
            print(
                f"Step {trace.step}: "
                f"{trace.action} | "
                f"success={trace.success} | "
                f"{trace.duration_ms}ms | "
                f"error={trace.error_code}"
            )

        # 8. 验证 Agent 是否完成任务
        assert result.status == "success", result.error

        # 9. 使用可信 SQL 查询计算标准答案
        expected_result = tools.execute_sql(
            f"SELECT COUNT(*) AS total "
            f"FROM analytics.{table_name}"
        )

        assert expected_result.ok
        expected_count = expected_result.data["rows"][0]["total"]

        # 10. 比较 Agent 实际查询结果
        query_result = result.state.query_result
        assert query_result is not None

        rows = query_result.get("rows", [])

        assert len(rows) == 1
        assert len(rows[0]) == 1

        actual_count = next(iter(rows[0].values()))

        assert actual_count == expected_count, (
            f"Expected {expected_count}, got {actual_count}"
        )

        print("\nExpected:", expected_count)
        print("Actual:", actual_count)
        print("Agent End-to-End Test OK")


if __name__ == "__main__":
    main()
