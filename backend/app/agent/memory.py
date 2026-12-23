"""DataMind Agent V1.3 - Structured multi-turn session memory.

Design goals:
- Store compact, structured SQL + result summaries per completed turn rather
  than raw verbose chat logs, keeping prompt growth bounded.
- Enforce strict tenant + dataset + session isolation (caller filters by
  user_id, dataset_id, session_id).
- Compact older turns automatically when serialized history exceeds max_chars,
  preserving the most recent turns in full detail.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

_TABLE_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:[A-Za-z_][A-Za-z0-9_]*\.)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ConversationTurn:
    """Compact structured representation of one completed Agent turn."""

    turn_index: int
    question: str
    sql_list: list[str] = field(default_factory=list)
    tables_used: list[str] = field(default_factory=list)
    result_summary: list[dict[str, Any]] = field(default_factory=list)
    answer_summary: str = ""

    def to_planner_dict(self, *, compact: bool = False) -> dict[str, Any]:
        """Serialize for Planner prompt injection.

        When compact=True (used for older turns under memory pressure), drop
        row previews and keep only the question, SQL, and short answer.
        """
        payload: dict[str, Any] = {
            "turn": self.turn_index,
            "question": self.question,
            "sql": self.sql_list[-2:] if compact else self.sql_list[-3:],
        }
        if self.tables_used:
            payload["tables"] = self.tables_used
        if not compact and self.result_summary:
            payload["result_preview"] = self.result_summary
        if self.answer_summary:
            limit = 160 if compact else 320
            payload["answer_summary"] = self.answer_summary[:limit]
        return payload


def extract_tables_from_sql(sql: str) -> list[str]:
    """Extract table names referenced in FROM/JOIN clauses (deduplicated)."""
    seen: list[str] = []
    for match in _TABLE_RE.finditer(sql or ""):
        name = match.group(1)
        if name and name not in seen:
            seen.append(name)
    return seen


def build_turn_from_run(
    *,
    turn_index: int,
    question: str,
    query_history: list[dict[str, Any]] | None,
    answer: str | None,
    max_preview_rows: int = 3,
) -> ConversationTurn:
    """Build a structured ConversationTurn from a persisted AgentRun."""
    sql_list: list[str] = []
    tables_used: list[str] = []
    result_summary: list[dict[str, Any]] = []

    for item in query_history or []:
        if not isinstance(item, dict):
            continue
        sql = (item.get("sql") or "").strip()
        if sql:
            sql_list.append(sql)
            for table in extract_tables_from_sql(sql):
                if table not in tables_used:
                    tables_used.append(table)
        rows = item.get("rows") or []
        result_summary.append(
            {
                "row_count": item.get("row_count", len(rows)),
                "sample_rows": rows[:max_preview_rows],
            }
        )

    clean_answer = " ".join((answer or "").split())
    return ConversationTurn(
        turn_index=turn_index,
        question=question.strip(),
        sql_list=sql_list,
        tables_used=tables_used,
        result_summary=result_summary[-2:],
        answer_summary=clean_answer[:320],
    )


def build_conversation_history(
    runs: list[Any],
    *,
    max_turns: int = 5,
    max_chars: int = 3000,
) -> list[dict[str, Any]]:
    """Convert recent successful AgentRun records into a bounded Planner context.

    Compaction policy:
    1. Only include runs with status == "success" (failed/rejected turns must
       not pollute subsequent SQL generation).
    2. Keep at most `max_turns` most recent successful turns in chronological
       order.
    3. If serialized JSON exceeds `max_chars`, compact older turns first
       (dropping row previews) and, if still over budget, drop the oldest turns
       while always preserving the latest turn when possible.
    """
    successful = [
        run for run in runs if getattr(run, "status", None) == "success"
    ]
    recent = successful[-max_turns:] if max_turns > 0 else []

    turns: list[ConversationTurn] = [
        build_turn_from_run(
            turn_index=idx,
            question=getattr(run, "question", "") or "",
            query_history=getattr(run, "query_history", None) or [],
            answer=getattr(run, "answer", None),
        )
        for idx, run in enumerate(recent, start=1)
    ]

    if not turns:
        return []

    def _serialize(items: list[dict[str, Any]]) -> int:
        return len(json.dumps(items, ensure_ascii=False, default=str))

    # Start with full detail for all recent turns.
    rendered = [turn.to_planner_dict(compact=False) for turn in turns]
    if _serialize(rendered) <= max_chars:
        return rendered

    # Compact older turns from oldest to newest (keep latest full if possible).
    for i in range(len(turns) - 1):
        rendered[i] = turns[i].to_planner_dict(compact=True)
        if _serialize(rendered) <= max_chars:
            return rendered

    # Still over budget: compact the latest turn too.
    rendered[-1] = turns[-1].to_planner_dict(compact=True)
    if _serialize(rendered) <= max_chars:
        return rendered

    # Drop oldest turns until within budget (keep at least the latest turn).
    while len(rendered) > 1 and _serialize(rendered) > max_chars:
        rendered.pop(0)

    return rendered
