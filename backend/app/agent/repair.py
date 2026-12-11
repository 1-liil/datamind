"""Error classification and targeted repair context.

Current behaviour (before this module): the tool error text is truncated to 200
characters and stuffed into `last_error`; the planner prompt has one generic line
telling it to try fixing. That works for obvious mistakes and fails for
everything else, because the model is not told WHAT is wrong.

This module classifies a failure and assembles a targeted repair block:

    unknown_column   -> the legal candidate columns for the tables in play
    unknown_table    -> the authorized tables, and the ones actually referenced
    type_mismatch    -> the column types involved
    syntax           -> the parser message and the allowed statement shape
    join             -> the real foreign keys, so the model stops guessing
    aggregate        -> the GROUP BY / aggregate mismatch
    no_table_ref     -> a reminder that the table must be qualified
    timeout          -> a complexity hint plus "do not retry the same shape"

Security rejections are NOT repairable and never receive a repair block: giving
the model a "how to fix it" hint for a forbidden query is how a guard gets
circumvented.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.schema.model import DatasetSchema

# codes that may be retried at all (must match tools._guard_rejection)
REPAIRABLE = {
    "unknown_column",
    "unknown_table_alias",
    "syntax_error",
    "unqualified_table",
    "no_table_reference",
    "sql_rewrite_required",
    "execution_failed",
}

# sub-categories used for reporting
ERROR_CLASSES = (
    "unknown_column",
    "unknown_table",
    "type_mismatch",
    "syntax",
    "join",
    "aggregate",
    "timeout",
    "security",
    "other",
)


@dataclass
class RepairContext:
    error_class: str
    hint: str
    candidates: list[str] = field(default_factory=list)
    retryable: bool = True

    def render(self) -> str:
        lines = [f"【上一次 SQL 失败：{self.error_class}】"]
        if self.hint:
            lines.append(self.hint)
        if self.candidates:
            preview = ", ".join(self.candidates[:40])
            lines.append(f"当前数据集中可用的字段（仅可使用这些）：{preview}")
        lines.append("请只做最小修改，不要重写整条 SQL，也不要重复提交同一条 SQL。")
        return "\n".join(lines)

    def as_trace(self) -> dict:
        return {
            "error_class": self.error_class,
            "retryable": self.retryable,
            "n_candidates": len(self.candidates),
        }


_TYPE_WORDS = re.compile(
    r"(type|类型|cannot|invalid input syntax|operator does not exist|"
    r"numeric|integer|date|timestamp|boolean)",
    re.IGNORECASE,
)
_AGG_WORDS = re.compile(r"(group by|aggregate|聚合|must appear)", re.IGNORECASE)
_JOIN_WORDS = re.compile(r"(join|relation|ambiguous|column reference)", re.IGNORECASE)
_TIMEOUT_WORDS = re.compile(r"(timeout|timed out|超时|statement timeout)", re.IGNORECASE)


def classify(code: str | None, message: str, sql: str) -> str:
    """Map a tool error code + message into one reporting class."""
    if code == "validation_failed":
        return "security"
    text = f"{code or ''} {message or ''}"

    if code == "unknown_column":
        return "unknown_column"
    if code == "unknown_table_alias":
        return "unknown_table"
    if _TIMEOUT_WORDS.search(text):
        return "timeout"
    if code == "syntax_error":
        return "syntax"
    if _AGG_WORDS.search(message or ""):
        return "aggregate"
    if code == "unqualified_table" or code == "no_table_reference":
        return "unknown_table"
    if _TYPE_WORDS.search(message or ""):
        return "type_mismatch"
    if _JOIN_WORDS.search(message or ""):
        return "join"
    return "other"


def build(
    code: str | None,
    message: str,
    sql: str,
    schema: DatasetSchema | None,
) -> RepairContext:
    """Assemble the repair block for one failure."""
    cls = classify(code, message, sql)

    if cls == "security":
        return RepairContext("security", "", [], retryable=False)

    retryable = code in REPAIRABLE or cls in {
        "unknown_column", "unknown_table", "type_mismatch",
        "syntax", "join", "aggregate", "timeout", "other",
    }

    all_columns: list[str] = []
    all_tables: list[str] = []
    if schema is not None:
        for t in schema.tables.values():
            all_tables.append(t.name)
            all_columns.extend(f"{t.name}.{c.name}" for c in t.columns)

    if cls == "unknown_column":
        missing = message.strip() if message and " " not in message.strip() else ""
        hint = "SQL 引用了当前数据集中不存在的字段。请从下面的字段中选一个语义最接近的。"
        if missing:
            similar = _similar(missing, all_columns)
            return RepairContext(cls, hint, similar or all_columns, retryable)
        return RepairContext(cls, hint, all_columns, retryable)

    if cls == "unknown_table":
        hint = ("SQL 使用了未授权或不存在的表/别名。只能使用下面的表，并且必须写成 "
                "analytics.<表名>；CTE 与别名必须在 FROM 中真实定义。")
        return RepairContext(cls, hint, all_tables, retryable)

    if cls == "type_mismatch":
        typed = []
        if schema is not None:
            typed = [f"{t.name}.{c.name}:{c.pg_type}"
                     for t in schema.tables.values() for c in t.columns]
        return RepairContext(
            cls,
            "字段类型与运算不匹配。数值聚合只能作用于数值字段；"
            "日期比较请使用 DATE 字面量或字符串。",
            typed, retryable)

    if cls == "syntax":
        return RepairContext(
            cls,
            f"PostgreSQL 语法错误：{(message or '')[:150]}。"
            "只允许单条 SELECT，可用 JOIN / CTE / 子查询 / 窗口函数。",
            [], retryable)

    if cls == "join":
        rels = [r.document() for r in schema.relations] if schema else []
        hint = "多表查询必须显式 JOIN，并使用下面这些真实关联字段，不要凭猜测连接。"
        return RepairContext(cls, hint, rels or all_tables, retryable)

    if cls == "aggregate":
        hint = ("聚合查询中，非聚合字段必须全部出现在 GROUP BY 中；"
                "不要 SELECT 未分组的原始字段。")
        return RepairContext(cls, hint, [], retryable)

    if cls == "timeout":
        return RepairContext(
            cls,
            "查询超时。请减少扫描量：加更严格的 WHERE、先聚合再关联、避免大表笛卡尔积。"
            "不要原样重试。",
            [], retryable)

    return RepairContext(cls, (message or "")[:150], [], retryable)


def _similar(name: str, candidates: list[str], limit: int = 20) -> list[str]:
    """Cheap similarity so the hint surfaces the likely intended fields first."""
    token = name.split(".")[-1].lower()
    scored = []
    for c in candidates:
        col = c.split(".")[-1].lower()
        score = 0
        if col == token:
            score = 100
        elif token in col or col in token:
            score = 60
        else:
            shared = len(set(token) & set(col))
            score = shared
        scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    return [c for s, c in scored[:limit] if s > 0] or candidates[:limit]
