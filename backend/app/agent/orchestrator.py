"""DataMind Agent - 有界执行循环和统一步骤指标。

每个 StepTrace 对应一次 Planner 决策及其随后的一次工具调用；
finish 没有工具耗时。SQL 安全边界由实际 SQL 工具保证。
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Literal

from app.agent import repair
from app.agent.budget import BudgetTracker, RunBudget
from app.agent.evidence import EvidenceStore
from app.agent.report_validator import validate_and_render_sales_report
from app.agent.country_report import render_if_verified


Action = Literal["get_schema", "execute_sql", "finish"]
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentDecision:
    action: Action
    sql: str = ""
    answer: str = ""


@dataclass
class ToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    safe_message: str = ""


@dataclass
class StepTrace:
    step: int
    action: str
    success: bool
    duration_ms: int  # 工具调用耗时；finish 为 0
    error_code: str | None = None
    safe_message: str | None = None
    attempted_sql: str | None = None

    # 同一步中，Planner 决策的耗时（包含模型请求和本地解析）
    planner_duration_ms: int | None = None
    # DeepSeek 返回的 Token 数；模拟 Planner 时可能没有
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None

    # What schema retrieval actually did on this step (strategy, recalled
    # tables, context size, elapsed). None unless action == "get_schema".
    retrieval: dict[str, Any] | None = None


@dataclass
class AgentState:
    question: str
    schema: dict[str, Any] | None = None
    query_result: dict[str, Any] | None = None
    query_history: list[dict[str, Any]] = field(default_factory=list)
    last_sql: str | None = None
    last_error: str | None = None
    traces: list[StepTrace] = field(default_factory=list)
    # Targeted repair block for the next planner turn (see agent/repair.py).
    # Empty when the last failure is not repairable, so a security rejection
    # never comes with "here is how to fix it" guidance.
    repair_hint: str = ""
    repair_trace: dict[str, Any] | None = None
    # V1.3: bounded structured history from prior successful turns in the same
    # session (see app/agent/memory.py). Empty for single-turn requests.
    conversation_history: list[dict[str, Any]] = field(default_factory=list)
    # V1.3: per-run token / cost / time budget snapshot.
    budget_summary: dict[str, Any] | None = None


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
        max_steps: int = 10,
        max_sql_calls: int = 6,
        enable_repair: bool = True,
        enable_evidence: bool = True,
        budget: RunBudget | None = None,
    ):
        if max_steps < 1 or max_sql_calls < 1:
            raise ValueError("Execution limits must be positive")

        self.planner = planner
        self.schema_tool = schema_tool
        self.sql_tool = sql_tool
        self.max_steps = max_steps
        self.max_sql_calls = max_sql_calls
        # Both default on; off is only for ablation runs.
        self.enable_repair = enable_repair
        self.enable_evidence = enable_evidence
        self.budget = budget

    def run(
        self,
        question: str,
        *,
        conversation_history: list[dict[str, Any]] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> AgentRun:
        state = AgentState(
            question=question,
            conversation_history=list(conversation_history or []),
        )
        tracker = BudgetTracker(self.budget)
        sql_calls = 0
        last_report_rejection_sql_calls: int | None = None
        last_evidence_sql_calls: int | None = None

        def emit(event_type: str, payload: dict[str, Any]) -> None:
            if on_event is None:
                return
            try:
                on_event({"event": event_type, "data": payload})
            except Exception:
                logger.exception("Agent on_event callback failed")

        def finalize(
            status: Literal["success", "failed"],
            answer: str | None,
            error: str | None,
        ) -> AgentRun:
            state.budget_summary = tracker.as_dict()
            return AgentRun(
                status=status,
                answer=answer,
                error=error,
                state=state,
            )

        def fail(reason: str) -> AgentRun:
            return finalize("failed", None, reason)

        if not question.strip():
            return fail("empty_question")

        for step in range(1, self.max_steps + 1):
            if cancel_check is not None and cancel_check():
                emit("cancelled", {"step": step})
                return fail("cancelled")

            exceeded, budget_err = tracker.check()
            if exceeded and budget_err:
                emit("budget_exceeded", {"step": step, "error_code": budget_err, "budget": tracker.as_dict()})
                return fail(budget_err)

            emit("step_started", {"step": step, "phase": "planning"})

            # An entirely evidence-based report can finish without another model call.
            # Only applies to R01-like two-month country sales questions and only
            # after complete, reconciled successful SQL query results exist.
            verified_country_answer = render_if_verified(question, state.query_history)
            if verified_country_answer is not None:
                state.traces.append(StepTrace(
                    step=step,
                    action="finish",
                    success=True,
                    duration_ms=0,
                    planner_duration_ms=0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                ))
                emit("step_completed", {"step": step, "action": "finish", "success": True, "duration_ms": 0})
                return finalize("success", verified_country_answer, None)
            # 获取这次决策前的指标数量，用于将 Token 关联到正确步骤
            before_metrics = getattr(self.planner, "call_metrics", None)
            before_count = (
                len(before_metrics)
                if isinstance(before_metrics, list)
                else 0
            )

            started = perf_counter()
            decision: AgentDecision | None = None
            planner_failed = False

            try:
                decision = self.planner(state)
            except Exception:
                logger.exception("Agent planner failed")
                planner_failed = True

            planner_duration_ms = max(
                0, round((perf_counter() - started) * 1000)
            )

            # 不是所有 Planner 都提供 Token：模拟 Planner 的字段会是 None
            after_metrics = getattr(self.planner, "call_metrics", None)
            metric: dict[str, Any] = {}
            if (
                isinstance(after_metrics, list)
                and len(after_metrics) > before_count
                and isinstance(after_metrics[-1], dict)
            ):
                metric = after_metrics[-1]
                tracker.record_usage(
                    prompt_tokens=metric.get("prompt_tokens"),
                    completion_tokens=metric.get("completion_tokens"),
                    total_tokens=metric.get("total_tokens"),
                )
                emit("budget_update", tracker.as_dict())

            def record(
                action: str,
                success: bool,
                duration_ms: int = 0,
                error_code: str | None = None,
                safe_message: str | None = None,
            ) -> None:
                trace = StepTrace(
                    step=step,
                    action=action,
                    success=success,
                    duration_ms=duration_ms,
                    error_code=error_code,
                    safe_message=safe_message,
                    attempted_sql=(
                        decision.sql
                        if decision is not None
                        and action == 'execute_sql'
                        and not success
                        else None
                    ),
                    planner_duration_ms=planner_duration_ms,
                    prompt_tokens=metric.get("prompt_tokens"),
                    completion_tokens=metric.get("completion_tokens"),
                    total_tokens=metric.get("total_tokens"),
                )
                state.traces.append(trace)
                emit(
                    "step_completed",
                    {
                        "step": trace.step,
                        "action": trace.action,
                        "success": trace.success,
                        "duration_ms": trace.duration_ms,
                        "planner_duration_ms": trace.planner_duration_ms,
                        "total_tokens": trace.total_tokens,
                        "error_code": trace.error_code,
                        "sql": (
                            decision.sql
                            if decision is not None and action == "execute_sql"
                            else None
                        ),
                    },
                )

            if planner_failed or decision is None:
                record("planner", False, error_code="planner_failed")
                return fail("planner_failed")

            exceeded, budget_err = tracker.check()
            if exceeded and budget_err:
                record("budget", False, error_code=budget_err)
                emit("budget_exceeded", {"step": step, "error_code": budget_err, "budget": tracker.as_dict()})
                return fail(budget_err)

            if decision.action not in {
                "get_schema", "execute_sql", "finish"
            }:
                record(str(decision.action), False, error_code="invalid_action")
                return fail("invalid_action")

            if decision.action == "finish":
                if state.query_result is None:
                    record("finish", False, error_code="no_query_result")
                    return fail("no_query_result")
                if not decision.answer.strip():
                    record("finish", False, error_code="empty_answer")
                    return fail("empty_answer")

                # V1: only for explicit two-month sales decline questions that
                # request region/category/channel. Other tasks are unchanged.
                report_check = validate_and_render_sales_report(
                    state.question, state.query_history
                )
                if report_check.applicable and not report_check.ok:
                    record("finish", False, error_code=report_check.error_code)
                    # Never turn incomplete evidence into a successful report.
                    # Give the Planner one chance to query missing evidence;
                    # repeated finish without any new SQL fails instead of looping.
                    if last_report_rejection_sql_calls == sql_calls or step >= self.max_steps:
                        return fail(report_check.error_code or "report_evidence_incomplete")
                    last_report_rejection_sql_calls = sql_calls
                    state.last_error = report_check.safe_message[:200]
                    continue

                final_answer = (
                    report_check.answer
                    if report_check.applicable and report_check.answer is not None
                    else decision.answer
                )

                # Structured numeric evidence check. A SQL statement succeeding
                # is NOT proof that the question was answered: the numbers in
                # the prose must trace back to a specific query result with the
                # matching dimension and period. Right value in the wrong month
                # counts as unsupported.
                if not self.enable_evidence:
                    record("finish", True)
                    return finalize("success", final_answer, None)

                store = EvidenceStore()
                store.register(state.query_history)
                # The question is passed so user-stated filter thresholds
                # ("超过 1500 笔") are not mistaken for facts the answer owes.
                check = store.verify(final_answer, question=state.question)
                state.repair_trace = {
                    **(state.repair_trace or {}),
                    "evidence": store.as_trace(),
                    "verification": check.as_trace(),
                }
                if check.numbers_found and check.unsupported:
                    record("finish", False, error_code="unverified_numbers")
                    if last_evidence_sql_calls == sql_calls or step >= self.max_steps:
                        # Do not emit numbers we cannot trace. The answer is
                        # withheld rather than silently shipped.
                        return fail("unverified_numbers")
                    last_evidence_sql_calls = sql_calls
                    state.last_error = (
                        "报告中出现无法由 SQL 结果支撑的数值："
                        + ", ".join(check.unsupported[:6])
                        + "。请重新查询确认后再给出结论。"
                    )[:200]
                    state.repair_hint = ""
                    continue

                record("finish", True)
                return finalize("success", final_answer, None)

            if decision.action == "execute_sql":
                if state.schema is None:
                    record("execute_sql", False, error_code="schema_required")
                    return fail("schema_required")

                if sql_calls >= self.max_sql_calls:
                    record("execute_sql", False, error_code="sql_call_limit")
                    return fail("sql_call_limit")

                if (
                    not decision.sql.strip()
                    or len(decision.sql) > 10000
                ):
                    record("execute_sql", False, error_code="invalid_sql_input")
                    return fail("invalid_sql_input")

                sql_calls += 1
                state.last_sql = decision.sql

            tool_started = perf_counter()
            try:
                if decision.action == "get_schema":
                    # Pass the question so schema retrieval can rank tables
                    # against it. Tools that take no argument still work.
                    try:
                        result = self.schema_tool(state.question)
                    except TypeError:
                        result = self.schema_tool()
                else:
                    result = self.sql_tool(decision.sql)
            except Exception:
                logger.exception("Agent tool execution failed")
                tool_duration_ms = max(
                    0, round((perf_counter() - tool_started) * 1000)
                )
                record(
                    decision.action,
                    False,
                    duration_ms=tool_duration_ms,
                    error_code="internal_tool_error",
                )
                return fail("internal_tool_error")

            tool_duration_ms = max(
                0, round((perf_counter() - tool_started) * 1000)
            )
            record(
                decision.action,
                result.ok,
                duration_ms=tool_duration_ms,
                error_code=result.error_code,
                safe_message=result.safe_message if not result.ok else None,
            )

            if result.ok:
                state.last_error = None
                state.repair_hint = ""

                # Attach what retrieval actually returned, so the integration is
                # auditable from the persisted run rather than from a log line.
                if decision.action == "get_schema" and isinstance(result.data, dict):
                    state.traces[-1].retrieval = result.data.get("retrieval")

                if decision.action == "get_schema":
                    state.schema = result.data
                else:
                    state.query_result = result.data
                    rows = result.data.get("rows", [])
                    state.query_history.append(
                        {
                            "sql": (
                                result.data.get("executed_sql")
                                or decision.sql
                            ),
                            "row_count": result.data.get("row_count"),
                            # Store up to 100 returned rows for calculations.
                            # Display/LLM previews are separately limited to 10.
                            "rows": rows[:100],
                            "truncated": (
                                bool(result.data.get("truncated", False))
                                or len(rows) > 100
                                or (
                                    type(result.data.get("row_count")) is int
                                    and result.data["row_count"] > len(rows)
                                )
                            ),
                        }
                    )
                continue

            # 不向模型暴露数据库原始异常、调用栈等内部信息
            state.last_error = result.safe_message[:200] or "工具执行失败"

            # Classify the failure and, if it is repairable, build a targeted
            # hint (candidate columns, real join keys, type list...). Security
            # rejections get no hint and fall through to the terminal branch.
            if not self.enable_repair:
                # Repair off: keep the raw error, no classification, no retry
                # guidance. Fail exactly as the pre-P1 agent did.
                state.repair_hint = ""
                return fail(result.error_code or "tool_failed")

            ctx = repair.build(
                result.error_code,
                result.safe_message or "",
                decision.sql,
                # The tool attaches the schema object when it can; otherwise the
                # hint degrades to the class + message, never to a wrong guess.
                (result.data or {}).get("_schema") if isinstance(result.data, dict) else None,
            )
            state.repair_trace = ctx.as_trace()
            state.repair_hint = ctx.render() if ctx.retryable else ""
            if not ctx.retryable:
                return fail(result.error_code or "tool_failed")

            if decision.action == "get_schema":
                return fail(result.error_code or "schema_failed")

            # 既有规则：安全校验失败不允许自动重试
            if result.error_code == "validation_failed":
                return fail("validation_failed")

            # 仅对已归类为可修复的数据库执行错误进行有限重试
            if result.error_code not in {"execution_failed", "sql_rewrite_required"}:
                return fail(result.error_code or "tool_failed")

        verified_country_answer = render_if_verified(question, state.query_history)
        if verified_country_answer is not None:
            state.traces.append(StepTrace(
                step=len(state.traces) + 1,
                action="finish",
                success=True,
                duration_ms=0,
                planner_duration_ms=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
            ))
            return finalize("success", verified_country_answer, None)
        return fail("max_steps_exceeded")
