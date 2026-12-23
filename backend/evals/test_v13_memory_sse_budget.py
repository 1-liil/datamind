"""V1.3 unit & integration tests: Multi-turn Memory, Online Budget Guardrails,
and SSE Event Streaming / Cancellation.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.agent.budget import BudgetTracker, RunBudget
from app.agent.memory import build_conversation_history, extract_tables_from_sql
from app.agent.orchestrator import AgentDecision, AgentHarness, AgentState, ToolResult


def _fake_run(
    *,
    question: str,
    sql: str,
    rows: list[dict],
    answer: str,
    status: str = "success",
):
    return SimpleNamespace(
        status=status,
        question=question,
        query_history=[{"sql": sql, "row_count": len(rows), "rows": rows}],
        answer=answer,
    )


def test_memory_excludes_failed_turns_and_extracts_tables():
    runs = [
        _fake_run(
            question="2026年9月总销售额是多少？",
            sql="SELECT SUM(amount) AS total FROM analytics.ds_abc WHERE month = '2026-09'",
            rows=[{"total": 12345.67}],
            answer="2026年9月总销售额为 12,345.67 元。",
            status="success",
        ),
        _fake_run(
            question="非法查询",
            sql="DELETE FROM analytics.ds_abc",
            rows=[],
            answer="",
            status="failed",
        ),
    ]
    history = build_conversation_history(runs)
    assert len(history) == 1
    assert history[0]["turn"] == 1
    assert history[0]["tables"] == ["ds_abc"]
    assert history[0]["result_preview"][0]["row_count"] == 1
    assert "12,345.67" in history[0]["answer_summary"]


def test_memory_compacts_older_turns_under_char_budget():
    runs = [
        _fake_run(
            question=f"第 {i} 轮问题：统计 2026 年 {i} 月各地区销售额明细",
            sql=f"SELECT region, SUM(amount) FROM analytics.ds_orders JOIN analytics.ds_cities ON id=city_id WHERE month='2026-0{i}' GROUP BY region",
            rows=[{"region": f"区域{j}", "amount": j * 1000} for j in range(1, 6)],
            answer="结果摘要 " + ("华东领先 " * 40),
        )
        for i in range(1, 6)
    ]
    history = build_conversation_history(runs, max_turns=5, max_chars=900)
    serialized = json.dumps(history, ensure_ascii=False)
    assert len(history) >= 1
    assert len(serialized) <= 900
    # Latest turn is always preserved.
    assert "第 5 轮问题" in history[-1]["question"]
    # Older compacted turns drop result_preview when present.
    if len(history) > 1:
        assert "result_preview" not in history[0]


def test_extract_tables_from_join_sql():
    sql = (
        "SELECT c.province_name, SUM(o.amount) "
        "FROM analytics.ds_1_orders o "
        "JOIN analytics.ds_1_customers cu ON o.customer_id = cu.id "
        "LEFT JOIN analytics.ds_1_cities c ON cu.city_id = c.id"
    )
    assert extract_tables_from_sql(sql) == [
        "ds_1_orders",
        "ds_1_customers",
        "ds_1_cities",
    ]


def test_harness_passes_conversation_history_to_planner():
    seen_history: list[list[dict]] = []

    class MultiTurnPlanner:
        def __init__(self) -> None:
            self.call_metrics: list[dict] = []
            self.step = 0

        def __call__(self, state: AgentState) -> AgentDecision:
            seen_history.append(list(state.conversation_history))
            self.step += 1
            self.call_metrics.append(
                {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140}
            )
            if self.step == 1:
                return AgentDecision(action="get_schema")
            if self.step == 2:
                # Inherit month filter from turn 1 memory!
                assert state.conversation_history
                assert "2026-09" in state.conversation_history[-1]["sql"][0]
                return AgentDecision(
                    action="execute_sql",
                    sql="SELECT region, SUM(amount) AS total FROM analytics.ds_1 WHERE month='2026-09' GROUP BY region",
                )
            return AgentDecision(
                action="finish",
                answer="2026年9月华东销售额为 5,000 元。",
            )

    turn1_memory = build_conversation_history(
        [
            _fake_run(
                question="2026年9月总销售额是多少？",
                sql="SELECT SUM(amount) FROM analytics.ds_1 WHERE month='2026-09'",
                rows=[{"sum": 5000}],
                answer="2026年9月总销售额 5,000 元。",
            )
        ]
    )

    harness = AgentHarness(
        planner=MultiTurnPlanner(),
        schema_tool=lambda _q="": ToolResult(ok=True, data={"table": "ds_1"}),
        sql_tool=lambda sql: ToolResult(
            ok=True,
            data={
                "executed_sql": sql,
                "row_count": 1,
                "rows": [{"region": "华东", "total": 5000}],
            },
        ),
    )

    run = harness.run("按地区拆开看", conversation_history=turn1_memory)
    assert run.status == "success"
    assert run.answer == "2026年9月华东销售额为 5,000 元。"
    assert len(seen_history) == 3
    assert len(seen_history[0]) == 1


def test_budget_guardrail_stops_on_token_limit():
    class HeavyPlanner:
        def __init__(self) -> None:
            self.call_metrics: list[dict] = []

        def __call__(self, _state: AgentState) -> AgentDecision:
            self.call_metrics.append(
                {"prompt_tokens": 600, "completion_tokens": 200, "total_tokens": 800}
            )
            return AgentDecision(action="get_schema")

    events: list[dict] = []
    harness = AgentHarness(
        planner=HeavyPlanner(),
        schema_tool=lambda _q="": ToolResult(ok=True, data={"table": "ds_1"}),
        sql_tool=lambda _sql: ToolResult(ok=True, data={}),
        budget=RunBudget(max_total_tokens=500, max_cost_usd=1.0, max_elapsed_ms=60_000),
    )
    run = harness.run("统计总额", on_event=events.append)
    assert run.status == "failed"
    assert run.error == "token_budget_exceeded"
    assert run.state.budget_summary is not None
    assert run.state.budget_summary["total_tokens"] == 800
    assert any(e["event"] == "budget_exceeded" for e in events)


def test_budget_tracker_cost_limit():
    tracker = BudgetTracker(
        RunBudget(
            max_total_tokens=1_000_000,
            max_cost_usd=0.001,
            max_elapsed_ms=60_000,
        )
    )
    tracker.record_usage(prompt_tokens=2000, completion_tokens=1000, total_tokens=3000)
    exceeded, reason = tracker.check()
    assert exceeded is True
    assert reason == "cost_budget_exceeded"


def test_harness_emits_ordered_sse_events_and_supports_cancel():
    events: list[dict] = []
    cancel_flag = {"stop": False}

    class StepPlanner:
        def __init__(self) -> None:
            self.call_metrics: list[dict] = []
            self.calls = 0

        def __call__(self, _state: AgentState) -> AgentDecision:
            self.calls += 1
            self.call_metrics.append(
                {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}
            )
            if self.calls == 1:
                cancel_flag["stop"] = True
                return AgentDecision(action="get_schema")
            return AgentDecision(action="finish", answer="不会执行到这里")

    harness = AgentHarness(
        planner=StepPlanner(),
        schema_tool=lambda _q="": ToolResult(ok=True, data={"table": "ds_1"}),
        sql_tool=lambda _sql: ToolResult(ok=True, data={}),
    )
    run = harness.run(
        "测试取消",
        on_event=events.append,
        cancel_check=lambda: cancel_flag["stop"],
    )
    assert run.status == "failed"
    assert run.error == "cancelled"
    event_names = [e["event"] for e in events]
    assert event_names == [
        "step_started",
        "budget_update",
        "step_completed",
        "cancelled",
    ]


def test_sse_formatting_and_request_schema():
    import uuid
    from app.api.routes.datasets import AgentAskRequest, _format_sse

    sid = uuid.uuid4()
    req = AgentAskRequest(
        question="按华东拆开看",
        session_id=sid,
        max_total_tokens=15000,
        max_cost_usd=0.02,
        max_elapsed_ms=30000,
    )
    assert req.session_id == sid
    assert req.max_total_tokens == 15000

    frame = _format_sse("step_completed", {"step": 1, "action": "get_schema", "ok": True})
    assert frame.startswith("event: step_completed\ndata: ")
    assert frame.endswith("\n\n")
    data_line = frame.splitlines()[1].removeprefix("data: ")
    parsed = json.loads(data_line)
    assert parsed == {"step": 1, "action": "get_schema", "ok": True}


def test_planner_system_prompt_switches_for_multi_table():
    from app.agent.planner import build_planner_system_prompt

    single_prompt = build_planner_system_prompt(
        "analytics.ds_single",
        {"table": "analytics.ds_single", "tables": ["ds_single"], "multi_table": False},
    )
    assert "禁止 JOIN、子查询、CTE、UNION" in single_prompt

    multi_prompt = build_planner_system_prompt(
        "analytics.ds_orders",
        {
            "table": "analytics.ds_orders",
            "tables": ["ds_orders", "ds_orders_customers", "ds_orders_cities"],
            "multi_table": True,
        },
    )
    assert "禁止 JOIN、子查询、CTE、UNION" not in multi_prompt
    assert "允许使用 JOIN" in multi_prompt
    assert "analytics.ds_orders_cities" in multi_prompt
