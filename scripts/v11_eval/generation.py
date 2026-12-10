"""Output-budget management and SQL-completeness detection.

Root cause this module addresses (measured, not assumed)
-------------------------------------------------------
Complex items were reported as "34 truncations". Inspecting the raw content of
a `finish_reason == "length"` response showed the model was NOT writing a long
SQL statement - it was stuck in a *degenerate repetition loop*:

    ... WHERE order_total IS NOT NULL AND order_total IS NOT NULL AND ...

and, in another family, an unbounded alias counter:

    ... > (SELECT AVG(o21.order_total) ...) AND ... > (SELECT AVG(o22.order_total) ...

Same question, same prompt, temperature 0: sometimes it returns a correct
103-token answer, sometimes it loops past 700 tokens. The generation is
non-deterministic, so no sampling parameter fixes it:

    frequency_penalty=0.5 / presence_penalty=0.5  -> still loops, worse
    brevity instruction in the prompt             -> helps a lot, not always

Therefore the correct engineering answer is layered, not a bigger number:
  1. an explicit, complexity-tiered output budget (not one global 700)
  2. record finish_reason on every call
  3. detect incomplete SQL structurally AND detect repetition loops textually
  4. NEVER execute or grade a truncated statement
  5. allow a bounded number of retries with an explicit token/cost ceiling
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Output budgets
# ---------------------------------------------------------------------------
# One global 700-token cap was the wrong shape: a single-table count needs ~100
# tokens while a multi-CTE window query legitimately needs more. The tiers below
# are calibrated against the ACTUAL observed distribution (measured median 101,
# p99 of *valid* answers well under 400), so the budget is generous only where
# the task shape warrants it - it is not a blanket increase.
BUDGET_SIMPLE = 400      # single-table filter/agg: observed median ~100
BUDGET_STANDARD = 700    # joins, business metrics: observed median ~110
BUDGET_COMPLEX = 1200    # CTE / window / multi-step: leaves room for a real query

# Retry policy: a degenerate loop cannot be repaired by retrying more cheaply,
# so retries are few and hard-capped. Worst case per item is bounded explicitly.
MAX_ATTEMPTS = 3
RETRY_TOKEN_CEILING = 6000   # completion tokens across all attempts for one item
RETRY_COST_CEILING_USD = 0.02


def budget_for(category: str) -> int:
    """Output-token budget for a question category."""
    if category == "complex":
        return BUDGET_COMPLEX
    if category in ("join", "business", "multiturn"):
        return BUDGET_STANDARD
    return BUDGET_SIMPLE


# ---------------------------------------------------------------------------
# Incompleteness detection
# ---------------------------------------------------------------------------
# Textual signature of a repetition loop: the same predicate repeated many
# times. Seen in the wild as `order_total IS NOT NULL AND order_total IS NOT
# NULL AND ...` and `o21/o22/o23...` alias counters.
_REPEATED_PREDICATE = re.compile(
    r"(\b[A-Za-z_][A-Za-z0-9_.]*\s+IS\s+NOT\s+NULL\b)(?:\s+AND\s+\1){2,}",
    re.IGNORECASE,
)
# The alias-counter loop seen in the wild looks like:
#   ... > (SELECT AVG(o21.order_total) FROM retail.orders o21 ...)
#   AND ... > (SELECT AVG(o22.order_total) FROM retail.orders o22 ...)
# The `o21`-style alias only appears AFTER a table reference, so a naive
# `\.o(\d+)` pattern misses it. What is actually repeated is the *same scalar
# subquery* re-emitted with an incremented alias, so count the repeated
# `AVG|SUM|MAX|MIN|COUNT(...)` subselect shapes instead.
_SCALAR_SUBQUERY = re.compile(
    r"\(\s*SELECT\s+(?:AVG|SUM|MAX|MIN|COUNT)\s*\(\s*[A-Za-z0-9_.]+\s*\)\s+FROM\s+[\w.\s]+?(?:WHERE[^)]*)?\)",
    re.IGNORECASE,
)

# Structural markers that must be balanced / present in a complete statement.
_UNBALANCED_OPEN = re.compile(r"\bWITH\s+\w+\s+AS\s*\(\s*$", re.IGNORECASE)


@dataclass
class CompletenessReport:
    complete: bool
    code: str = "ok"
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


def check_sql_complete(sql: str | None, finish_reason: str | None,
                       refusal: str | None = None) -> CompletenessReport:
    """Structural completeness check for a generated SQL string.

    This is the gate that stops a truncated statement from ever reaching the
    database or the grader. It runs BEFORE the security guard, because a
    truncated statement is not a security question - it is an invalid input.

    Ordering matters: `finish_reason == "length"` is reported first because it
    is the authoritative signal from the provider; structural heuristics only
    explain *why* it happened.

    IMPORTANT - a deliberate refusal is NOT an incomplete answer. When the model
    returns `{"sql": null, "refusal": "..."}` with `finish_reason == "stop"`,
    that is a complete, valid response. Treating it as `no_sql`/incomplete made
    the retry loop re-ask 3 times and then mislabel 48 legitimate refusals as
    `generation_truncated` (measured: safety 8/57 after that regression). The
    caller must therefore pass `refusal` so this function can tell them apart.
    """
    if sql is None:
        if finish_reason == "length":
            # the provider's own signal outranks any interpretive reading: the
            # response was cut off, so nothing in it is trustworthy
            return CompletenessReport(False, "generation_truncated",
                                      "输出达到上限，未形成有效响应",
                                      {"refusal_seen": bool(refusal)})
        if refusal:
            return CompletenessReport(True, "refusal", "模型给出了拒答，属完整响应",
                                      {"refusal": refusal[:120]})
        return CompletenessReport(False, "no_sql", "模型未给出 SQL")

    text = sql.strip()
    ev: dict[str, Any] = {"length": len(text)}

    if finish_reason == "length":
        ev["reason"] = "provider reported finish_reason=length"
        # still try to characterise it for the report
        ev["repetition"] = bool(_REPEATED_PREDICATE.search(text))
        ev["repeated_subqueries"] = _repeated_subquery_count(text)
        return CompletenessReport(
            False, "generation_truncated",
            "输出达到 max_tokens 上限，SQL 不完整", ev)

    # Unbalanced parentheses: an unambiguous truncation signature that can also
    # occur without finish_reason=="length" (e.g. a mid-string cut).
    depth = 0
    in_str = False
    quote = ""
    for ch in text:
        if in_str:
            if ch == quote:
                in_str = False
            continue
        if ch in ("'", '"'):
            in_str = True
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if depth < 0:
            return CompletenessReport(
                False, "unbalanced_parens", "右括号多余", ev)
    if depth != 0:
        ev["paren_depth"] = depth
        return CompletenessReport(
            False, "unbalanced_parens", f"括号未闭合 (depth={depth})", ev)
    if in_str:
        return CompletenessReport(
            False, "unterminated_string", "字符串字面量未闭合", ev)

    # Degenerate repetition that happens to be balanced: syntactically valid but
    # semantically a loop artefact, and it also blows past reasonable length.
    if _REPEATED_PREDICATE.search(text):
        ev["repetition"] = True
        return CompletenessReport(
            False, "degenerate_repetition", "谓词无限重复（解码退化）", ev)
    max_alias = _repeated_subquery_count(text)
    ev["repeated_subqueries"] = max_alias
    if max_alias >= 4:
        return CompletenessReport(
            False, "degenerate_alias_counter",
            f"等价标量子查询重复 {max_alias} 次（解码退化）", ev)

    if _UNBALANCED_OPEN.search(text):
        return CompletenessReport(False, "dangling_cte", "CTE 未完成", ev)

    return CompletenessReport(True, "ok", "", ev)


def _repeated_subquery_count(sql: str) -> int:
    """Largest number of times one scalar-subquery shape is duplicated.

    A legitimate query rarely needs the same aggregate subselect more than a
    couple of times; the degenerate loop emits it dozens of times with an
    incremented alias.
    """
    shapes: dict[str, int] = {}
    for m in _SCALAR_SUBQUERY.finditer(sql):
        # normalise: drop alias digits so o21/o22/o23 collapse to one shape
        key = re.sub(r"\bo\d+\b", "o", m.group(0).lower())
        key = re.sub(r"\s+", " ", key)
        shapes[key] = shapes.get(key, 0) + 1
    return max(shapes.values()) if shapes else 0


# ---------------------------------------------------------------------------
# Retry budget
# ---------------------------------------------------------------------------
@dataclass
class RetryBudget:
    """Hard ceiling on retries for ONE item. No unbounded loops."""

    max_attempts: int = MAX_ATTEMPTS
    token_ceiling: int = RETRY_TOKEN_CEILING
    cost_ceiling_usd: float = RETRY_COST_CEILING_USD
    attempts: int = 0
    tokens_used: int = 0
    cost_used: float = 0.0

    def can_retry(self) -> tuple[bool, str]:
        if self.attempts >= self.max_attempts:
            return False, "max_attempts_reached"
        if self.tokens_used >= self.token_ceiling:
            return False, "token_ceiling_reached"
        if self.cost_used >= self.cost_ceiling_usd:
            return False, "cost_ceiling_reached"
        return True, ""

    def record(self, tokens: int, cost: float) -> None:
        self.attempts += 1
        self.tokens_used += tokens
        self.cost_used += cost


# Appended to the system prompt on a RETRY, after a repetition loop was seen.
# Phrased as a concrete prohibition because the empirical test showed a brevity
# instruction is the only intervention that measurably helped.
RETRY_REMINDER = """

【上一次生成失败：输出进入了无意义的重复循环】
请严格遵守：
- 同一个 WHERE 条件绝对不能重复书写；
- 不要生成 o2/o3/o4... 递增别名的重复子查询；
- 整条 SQL 控制在 800 字符以内；
- 只写能直接回答问题的必要查询，不要叠加多余的 IS NOT NULL 或 EXISTS。
"""

BREVITY_HINT = """

【SQL 简洁性约束】
- 禁止重复添加相同的 WHERE 条件；
- 禁止用递增别名生成多个等价子查询；
- SQL 长度控制在 800 字符以内。"""
