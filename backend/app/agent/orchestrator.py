
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Literal
import logging


Action = Literal["get_schema", "execute_sql", "finish"]


# Agent 一次只能选择一个允许的动作
@dataclass(frozen=True)
class AgentDecision:
    action: Action
    sql: str = ""
    answer: str = ""


# 工具执行结果
@dataclass
class ToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    safe_message: str = ""


# 一步执行轨迹
@dataclass
class StepTrace:
    step: int
    action: str
    success: bool
    duration_ms: int
    error_code: str | None = None


# 当前任务状态

@dataclass
class AgentState:
    question: str
    schema: dict[str, Any] | None = None

    # 最近一次成功的查询结果
    query_result: dict[str, Any] | None = None

    # 所有成功的查询结果，供多步骤分析使用
    query_history: list[dict[str, Any]] = field(
        default_factory=list
    )

    # 记录最近尝试的 SQL，便于错误修复
    last_sql: str | None = None
    last_error: str | None = None

    traces: list[StepTrace] = field(
        default_factory=list
    )



# 整个 Agent 任务的执行结果
@dataclass
class AgentRun:
    status: Literal["success", "failed"]
    answer: str | None
    error: str | None
    state: AgentState


class AgentHarness:
    def __init__(
        self,
        *,
        planner: Callable[[AgentState], AgentDecision],
        schema_tool: Callable[[], ToolResult],
        sql_tool: Callable[[str], ToolResult],
        max_steps: int = 6,
        max_sql_calls: int = 2,
    ):
        if max_steps < 1 or max_sql_calls < 1:
            raise ValueError("Execution limits must be positive")

        self.planner = planner
        self.schema_tool = schema_tool
        self.sql_tool = sql_tool
        self.max_steps = max_steps
        self.max_sql_calls = max_sql_calls

    def run(self, question: str) -> AgentRun:
        state = AgentState(question=question)
        sql_calls = 0

        def fail(reason: str) -> AgentRun:
            return AgentRun(
                status="failed",
                answer=None,
                error=reason,
                state=state,
            )

        if not question.strip():
            return fail("empty_question")

        # Agent 执行循环
        for step in range(1, self.max_steps + 1):

            # 1. 让 Planner 决定下一步
            try:
                decision = self.planner(state)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Agent planner failed"
                )
                return fail("planner_failed")

            # 2. 检查动作是否合法
            if decision.action not in {
                "get_schema",
                "execute_sql",
                "finish",
            }:
                return fail("invalid_action")

            # 3. Agent 主动结束任务
            if decision.action == "finish":

                # 必须执行过真实数据查询才能给出结果
                if state.query_result is None:
                    return fail("no_query_result")

                if not decision.answer.strip():
                    return fail("empty_answer")

                state.traces.append(
                    StepTrace(
                        step=step,
                        action="finish",
                        success=True,
                        duration_ms=0,
                    )
                )

                return AgentRun(
                    status="success",
                    answer=decision.answer,
                    error=None,
                    state=state,
                )

            # 4. 查询表结构
            if decision.action == "get_schema":
                tool = self.schema_tool

            # 5. 执行 SQL
            else:
                if state.schema is None:
                    return fail("schema_required")

                if sql_calls >= self.max_sql_calls:
                    return fail("sql_call_limit")

                if (
                    not decision.sql.strip()
                    or len(decision.sql) > 10000
                ):
                    return fail("invalid_sql_input")

                sql_calls += 1
                state.last_sql = decision.sql

                tool = lambda sql=decision.sql: (
                    self.sql_tool(sql)
                )

            # 6. 调用工具，并记录耗时
            started = perf_counter()

            try:
                result = tool()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Agent tool execution failed"
                )
                state.traces.append(
                    StepTrace(
                        step=step,
                        action=decision.action,
                        success=False,
                        duration_ms=round(
                            (perf_counter() - started) * 1000
                        ),
                        error_code="internal_tool_error",
                    )
                )
                return fail("internal_tool_error")

            duration_ms = max(
                0,
                round((perf_counter() - started) * 1000),
            )

            state.traces.append(
                StepTrace(
                    step=step,
                    action=decision.action,
                    success=result.ok,
                    duration_ms=duration_ms,
                    error_code=result.error_code,
                )
            )

            # 7. 工具成功
            if result.ok:
                state.last_error = None

                if decision.action == "get_schema":
                    state.schema = result.data


                elif decision.action == "execute_sql":
                    state.query_result = result.data

                    rows = result.data.get("rows", [])

                    state.query_history.append(
                        {
                            "sql": (
                                result.data.get("executed_sql")
                                or decision.sql
                            ),
                            "row_count": result.data.get("row_count"),
                            "rows": rows[:10],
                            "truncated": (
                                result.data.get("truncated", False)
                                or len(rows) > 10
                            ),
                        }
                    )
                

                # 回到循环，让 Planner 决定下一步
                continue

            # 8. 工具失败：只暴露安全的反馈
            state.last_error = (
                result.safe_message[:200]
                or "工具执行失败"
            )

            # Schema 失败，不能继续查询
            if decision.action == "get_schema":
                return fail(
                    result.error_code or "schema_failed"
                )

            # SQL 安全校验失败：直接停止
            # 绝不绕过安全规则
            if result.error_code == "validation_failed":
                return fail("validation_failed")

            # 仅允许执行类错误进入有限重试循环
            if result.error_code != "execution_failed":
                return fail(
                    result.error_code or "tool_failed"
                )

        return fail("max_steps_exceeded")
