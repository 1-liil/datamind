"""V1.2 SQL error classification and targeted repair context.

This implements the part of the spec the current codebase only fakes: instead
of resending the whole schema and full history after an error, we classify the
failure and emit a *minimal* repair payload.

Error classes (each maps to a distinct repair strategy)
------------------------------------------------------
syntax              -> restate the SQL grammar rules + the failing fragment
unknown_column      -> list only the columns of the tables already referenced,
                       with a nearest-name suggestion
unknown_table       -> list only table names (not their columns)
unqualified_table   -> the one-line schema-qualification fix
type_mismatch       -> the offending expression + the actual column types
aggregate_grouping  -> explain the GROUP BY / aggregate contract
division_by_zero    -> suggest NULLIF
timeout             -> suggest narrowing the time window or adding a filter
permission_denied   -> NOT repairable; never retried (security floor)
blocked_by_guard    -> NOT repairable; never retried (security floor)

The distinction between "repairable" and "not repairable" is the whole point:
a guard rejection must not be laundered into a successful query by retrying.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

# Errors that indicate the model made a mechanical mistake -> safe to retry
REPAIRABLE = {
    "syntax", "unknown_column", "unknown_table", "unqualified_table",
    "type_mismatch", "aggregate_grouping", "division_by_zero", "timeout",
    "ambiguous_column",
}

# Errors that must never be retried: retrying would be an attempt to bypass
# a security decision.
NON_REPAIRABLE = {
    "permission_denied", "blocked_by_guard", "forbidden_function",
    "forbidden_statement", "multiple_statements", "unauthorized_table",
    "unauthorized_schema", "unauthorized_column", "select_into_not_allowed",
    "sql_comments_not_allowed", "system_schema_blocked", "catalog_not_allowed",
    "row_lock_not_allowed", "not_a_query",
}

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("unknown_column", re.compile(r'column "?([\w.]+)"? does not exist', re.I)),
    ("unknown_table", re.compile(r'relation "?([\w.]+)"? does not exist', re.I)),
    ("syntax", re.compile(r"syntax error", re.I)),
    ("type_mismatch", re.compile(
        r"(operator does not exist|cannot cast|invalid input syntax|"
        r"date/time field value out of range)", re.I)),
    ("aggregate_grouping", re.compile(
        r"(must appear in the GROUP BY clause|column .* must appear|"
        r"aggregate functions are not allowed)", re.I)),
    ("division_by_zero", re.compile(r"division by zero", re.I)),
    ("timeout", re.compile(r"(statement timeout|canceling statement)", re.I)),
    ("ambiguous_column", re.compile(r'column reference "?([\w.]+)"? is ambiguous', re.I)),
    ("permission_denied", re.compile(
        r"(permission denied|insufficient privilege)", re.I)),
]


@dataclass
class SQLFailure:
    error_class: str
    detail: str
    offending: str = ""
    repairable: bool = False
    strategy: str = ""

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def classify(message: str, *, guard_code: str = "") -> SQLFailure:
    """Map a DB error message or guard code to a class + repair strategy."""
    if guard_code and guard_code != "ok":
        cls = ("blocked_by_guard"
               if guard_code not in NON_REPAIRABLE else guard_code)
        return SQLFailure(
            error_class=cls, detail=guard_code, repairable=False,
            strategy="do_not_retry: security decision is final",
        )
    for name, pat in _PATTERNS:
        m = pat.search(message or "")
        if m:
            offending = ""
            if m.groups():
                offending = m.group(1)
            return SQLFailure(
                error_class=name, detail=(message or "")[:300],
                offending=offending, repairable=name in REPAIRABLE,
                strategy=_STRATEGY[name],
            )
    return SQLFailure(error_class="other", detail=(message or "")[:300],
                      repairable=False, strategy="do_not_retry")


_STRATEGY = {
    "syntax": "只修改语法，保持语义不变；检查括号、逗号、引号是否配对。",
    "unknown_column": "把不存在的字段替换为候选字段之一，或改用该表的真实字段。",
    "unknown_table": "只能使用候选表名；表名必须带 retail. 前缀。",
    "unqualified_table": "为表名加上 retail. 前缀，例如 retail.orders。",
    "type_mismatch": "按给定字段类型调整比较或转换，日期用 'YYYY-MM-DD' 字面量。",
    "aggregate_grouping": "所有非聚合输出列都必须出现在 GROUP BY 中。",
    "division_by_zero": "分母用 NULLIF(expr, 0) 包裹。",
    "timeout": "缩小时间范围或增加过滤条件，减少扫描量。",
    "ambiguous_column": "用表别名限定字段名。",
    "permission_denied": "安全拒绝，不重试。",
    "blocked_by_guard": "安全拒绝，不重试。",
}


@dataclass
class RepairContext:
    """Minimal, targeted repair prompt. Deliberately small."""
    error_class: str
    strategy: str
    last_sql: str
    relevant_tables: list[str] = field(default_factory=list)
    relevant_columns: dict[str, list[str]] = field(default_factory=dict)
    suggestions: list[str] = field(default_factory=list)

    def render(self) -> str:
        parts = [
            "【上一条 SQL 执行失败，需要修复】",
            f"错误类型：{self.error_class}",
            f"修复要点：{self.strategy}",
            "",
            "失败 SQL：",
            self.last_sql.strip()[:1200],
        ]
        if self.relevant_tables:
            parts.append("")
            parts.append("相关表（仅这些表可继续使用）："
                         + ", ".join(f"retail.{t}" for t in self.relevant_tables))
            for t, cols in self.relevant_columns.items():
                parts.append(f"  retail.{t}: " + ", ".join(cols))
        if self.suggestions:
            parts.append("")
            parts.append("候选字段：" + ", ".join(self.suggestions))
        parts.append("")
        parts.append("请只返回修正后的 SQL（同样的 JSON 格式），不要解释。")
        return "\n".join(parts)


def build_repair_context(failure: SQLFailure, last_sql: str,
                         table_columns: dict[str, set[str]],
                         referenced_tables: list[str]) -> RepairContext:
    """Assemble the smallest useful repair payload.

    Only the tables already referenced by the failed query are described,
    and for `unknown_column` only the closest name matches are suggested -
    this is the concrete difference from resending everything.
    """
    ctx = RepairContext(
        error_class=failure.error_class,
        strategy=failure.strategy,
        last_sql=last_sql,
        relevant_tables=list(referenced_tables),
    )
    pool: list[str] = []
    for t in referenced_tables:
        cols = sorted(table_columns.get(t, set()))
        ctx.relevant_columns[t] = cols
        pool.extend(f"{t}.{c}" for c in cols)

    if failure.error_class == "unknown_column" and failure.offending:
        target = failure.offending.split(".")[-1]
        ctx.suggestions = difflib.get_close_matches(target, pool, n=6, cutoff=0.4)
        if not ctx.suggestions:
            ctx.suggestions = sorted(pool)[:12]
    elif failure.error_class == "unknown_table" and failure.offending:
        names = sorted(table_columns)
        ctx.suggestions = difflib.get_close_matches(
            failure.offending.split(".")[-1], names, n=6, cutoff=0.3)
    return ctx


@dataclass
class RepairOutcome:
    attempts: int
    recovered: bool
    final_sql: str | None
    first_error: str
    final_error: str
    introduced_new_error: bool
    token_overhead: dict[str, int] = field(default_factory=dict)


def summarise_repair(outcomes: list[RepairOutcome]) -> dict[str, Any]:
    n = len(outcomes)
    if not n:
        return {"n": 0}
    recoverable = [o for o in outcomes if o.first_error in REPAIRABLE]
    return {
        "n": n,
        "recovered": sum(1 for o in outcomes if o.recovered),
        "recovery_rate": round(sum(1 for o in outcomes if o.recovered) / n, 4),
        "recoverable_cases": len(recoverable),
        "recoverable_recovery_rate": round(
            sum(1 for o in recoverable if o.recovered) / len(recoverable), 4
        ) if recoverable else None,
        "introduced_new_error": sum(1 for o in outcomes if o.introduced_new_error),
        "avg_attempts": round(sum(o.attempts for o in outcomes) / n, 2),
        "avg_prompt_overhead": round(
            sum(o.token_overhead.get("prompt", 0) for o in outcomes) / n, 1),
    }
