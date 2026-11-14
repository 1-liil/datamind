"""Narrow, evidence-gated country sales report for two explicit calendar months.

Does not execute SQL or use an LLM. Assumes the Agent's normal SQL validation,
read-only data access and user/dataset authorization have already succeeded.
Only auto-finishes the supported question type when complete monthly and
country/month aggregates reconcile exactly.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from app.agent.country_comparison import build_country_comparison_facts

_YEAR = re.compile(r"(?<!\d)(20\d{2})\s*年")
_MONTH = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])\s*月")
_TOP_5 = re.compile(r"前\s*5\s*(?:个|名)?")
_POSITIVE = re.compile(r"\bsales\s*>\s*0(?:\.0+)?\b", re.I)
_EXTRA_GOALS = ("利润", "订单数量", "订单数", "客单价", "库存", "退货率", "商品类别", "品类", "销售渠道", "渠道分析", "同比")


def expected_months(question: str) -> list[str] | None:
    years = set(_YEAR.findall(question))
    months = {int(x) for x in _MONTH.findall(question)}
    if len(years) != 1 or len(months) != 2:
        return None
    year = next(iter(years))
    return [f"{year}-{m:02d}" for m in sorted(months)]


def applicable(question: str) -> bool:
    """Only cover the explicit R01-like sales + country decline top-five task."""
    normalized = question.lower()
    # Exclusion clauses ("do not use category/channel fields") are not extra goals.
    # Remove only explicit negative-use clauses before checking for added tasks.
    goal_text = re.sub(r"不要使用[^。；\n]*", "", question)
    return (
        expected_months(question) is not None
        and "销售额" in question
        and ("country" in normalized or "国家" in question)
        and "下降" in question
        and _TOP_5.search(question) is not None
        and "环比" in question
        and not any(goal in goal_text for goal in _EXTRA_GOALS)
    )


def _num(value: str) -> str:
    return f"{Decimal(value):,.2f}"


def _safe_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def render_if_verified(question: str, query_history: list[dict[str, Any]]) -> str | None:
    """Return a checked report, or None to leave the existing Agent flow alone."""
    if not applicable(question):
        return None
    facts = build_country_comparison_facts(query_history)
    if facts is None or facts["reconciled_to_overall"] is not True:
        return None
    if facts["periods"] != expected_months(question):
        return None

    # For explicit positive-sales tasks ensure both aggregates declare the
    # positive sales predicate; do not assume every uploaded table is prefiltered.
    if "正向" in question:
        for idx in facts["source_query_indices"]:
            if type(idx) is not int or not (0 <= idx < len(query_history)):
                return None
            sql = query_history[idx].get("sql", "")
            if not isinstance(sql, str) or not _POSITIVE.search(sql):
                return None

    earlier, later = facts["periods"]
    overall = facts["overall"]
    if overall.get("change_percent") is None:
        return None
    symbol = "£" if ("英镑" in question or "GBP" in question.upper()) else ""
    unit = "英镑" if symbol else "（与 sales 字段相同的货币单位）"
    top = facts["top_5_declining_countries"]
    largest = facts["largest_decline_country"]
    label = _safe_cell(largest) if largest else "无"

    lines = [
        "## 两个月国家销售额对比（经 SQL 证据对账）", "",
        "### 一、总体变化（数据事实）",
        f"- {earlier} 正向销售额：{symbol}{_num(overall['previous_sales'])}",
        f"- {later} 正向销售额：{symbol}{_num(overall['current_sales'])}",
        f"- 变化额：{symbol}{_num(overall['change_amount'])}；环比变化率：{Decimal(overall['change_percent']):+.2f}%", "",
        "### 二、国家下降金额前五名（数据事实）",
        f"- 已对 {facts['country_group_count']} 个国家的月份汇总与总体销售额进行对账。",
        "| 排名 | 国家 | 上月销售额 | 本月销售额 | 下降金额 |",
        "|---:|---|---:|---:|---:|",
    ]
    for rank, item in enumerate(top, start=1):
        lines.append(
            f"| {rank} | {_safe_cell(item['country'])} | "
            f"{symbol}{_num(item['previous_sales'])} | "
            f"{symbol}{_num(item['current_sales'])} | "
            f"{symbol}{_num(item['decrease_amount'])} |"
        )
    if not top:
        lines.append("| — | 无下降国家 | — | — | — |")
    lines += [
        "",
        f"下降金额最大的国家：**{label}**。" if top else "这两个月的汇总中没有销售额下降的国家。",
        "", "### 三、综合结论及解释边界",
        "- 上述变化和排名仅对应当前数据集及已执行的查询，不代表完整零售市场或全部业务月份的变化。",
        "- 各国家的金额增减是数据事实；促销、客户结构、订单集中度或需求变化等仅是待验证的可能解释，不能据此推断原因。",
        "- 国家仅出现于其中一个月时，在两个完整分组结果与总额对账一致的前提下，另一个月的该国销售额按 0 计算。",
        f"- 金额单位：{unit}。",
        "- 若需要确认销售额变化原因，还应另行分析订单数、价格、商品结构、退款和数据覆盖情况；本报告没有验证这些因素。",
    ]
    if "抽样" in question:
        lines.append("- 当前数据是抽样样本，不能以样本中的月度变化推断全量月度销售趋势。")
    return "\n".join(lines)
