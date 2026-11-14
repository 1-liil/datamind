"""Evidence-gated report generation (V1), for two-month retail sales comparisons.

Only activates when the question explicitly requests 2 months AND all three
(region / category / channel) comparisons. The trusted numeric report is rendered
from reconciled, successful SQL evidence; LLM prose is not used for those facts.
This is NOT a general semantic or causal claim validator.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.agent.analysis_evidence import build_sales_comparison_evidence

MONTH = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])月")
YEAR = re.compile(r"(?<!\d)(20\d{2})年")
DIMENSION_LABELS = {"region": "地区", "category": "商品类别", "channel": "销售渠道"}


@dataclass(frozen=True)
class ReportDecision:
    applicable: bool
    ok: bool
    answer: str | None = None
    error_code: str | None = None
    safe_message: str = ""


def _expected_months(question: str) -> list[str] | None:
    """V1 requires one explicit calendar year and exactly two distinct months."""
    years = set(YEAR.findall(question))
    months = {int(m) for m in MONTH.findall(question)}
    if len(years) != 1 or len(months) != 2:
        return None
    year = next(iter(years))
    return [f"{year}-{month:02d}" for month in sorted(months)]


def _requires_full_report(question: str) -> bool:
    return (
        "销售额" in question
        and any(word in question for word in ("地区", "区域"))
        and any(word in question for word in ("商品类别", "品类", "商品分类"))
        and "渠道" in question
        and _expected_months(question) is not None
    )


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _currency(value: str) -> str:
    return f"{Decimal(value):,.2f}"


def _signed_pct(value: str | None) -> str:
    if value is None:
        return "无法计算（基期为零）"
    num = Decimal(value)
    return f"{num:+.2f}%"


def _render(facts: dict[str, Any]) -> str:
    before, after = facts["periods"]
    overall = facts["overall"]
    decline = -Decimal(overall["change_amount"])
    # Caller only invokes _render if the two-month data show a net decline.
    lines = [
        "## 销售额变化分析（经 SQL 证据对账）",
        "",
        "### 一、总体变化",
        f"- {before} 销售额：**{_currency(overall['previous_sales'])}** 元",
        f"- {after} 销售额：**{_currency(overall['current_sales'])}** 元",
        f"- 减少：**{_currency(str(decline))}** 元；环比变化：**{_signed_pct(overall['change_percent'])}**",
        "",
        "### 二、分维度分析",
    ]
    for dimension, title in DIMENSION_LABELS.items():
        data = facts["dimensions"][dimension]
        lines += [
            "",
            f"**{title}**",
            "",
            f"| {title} | {before}（元） | {after}（元） | 变化额（元） | 变化率 | 对总净下降贡献率 |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for group in data["groups"]:
            name = _escape_cell(group["name"])
            lines.append(
                f"| {name} | {_currency(group['previous_sales'])} | "
                f"{_currency(group['current_sales'])} | "
                f"{_currency(group['change_amount'])} | "
                f"{_signed_pct(group['change_percent'])} | "
                f"{_signed_pct(group['net_decline_contribution_percent'])} |"
            )
        if data["largest_decline"]:
            lines.append(
                f"\n本维度下降金额最大的分组：**{_escape_cell(data['largest_decline'])}**。"
            )
        lines.append(f"证据来源：本次任务第 {data['source_query_index'] + 1} 条成功 SQL。")

    best = [
        f"{title}为**{_escape_cell(facts['dimensions'][dim]['largest_decline'])}**"
        for dim, title in DIMENSION_LABELS.items()
    ]
    lines += [
        "",
        "### 三、综合结论",
        "- " + "，".join(best) + "，分别是各自维度的最大下降分组。",
        "- 三个维度是对同一批交易数据的不同分类，**贡献率不可跨维度相加**，也不能仅凭汇总数据证明下降原因。",
        "",
        "### 四、局限性与后续核查",
        "- 本报告**仅使用本次 SQL 已查询的销售额汇总结果**，不是说原始数据集只有销售额字段。",
        "- 可以继续查询订单数量、单价、成本、利润等已存在的字段（若 Schema 支持），以区分数量变化和金额变化。",
        "- 区域需求、促销、库存或渠道调整等解释尚无本轮查询证据，不能视为已证实的因果原因。",
        "- 贡献率以整体净下降额为分母；增长分组可能出现负贡献率。",
    ]
    return "\n".join(lines)


def validate_and_render_sales_report(
    question: str,
    query_history: list[dict[str, Any]],
) -> ReportDecision:
    """Check completeness and render numeric facts for an explicitly scoped case.

    For unrelated questions, return applicable=False: original Agent behavior stays.
    For this supported scenario, never announce success without all 4 reconciled
    evidence groups. This is NOT an LLM-generated text validator.
    """
    if not _requires_full_report(question):
        return ReportDecision(applicable=False, ok=True)

    expected = _expected_months(question)
    facts = build_sales_comparison_evidence(query_history)
    if facts is None:
        return ReportDecision(
            applicable=True, ok=False, error_code="report_evidence_incomplete",
            safe_message="缺少两个月的完整销售额汇总证据；请先执行月度 SUM(sales) 查询。",
        )
    if facts["periods"] != expected:
        return ReportDecision(
            applicable=True, ok=False, error_code="report_period_mismatch",
            safe_message=f"月份不匹配。需要查询：{', '.join(expected or [])}。",
        )
    if Decimal(facts["overall"]["change_amount"]) >= 0:
        return ReportDecision(
            applicable=True, ok=False, error_code="report_no_net_decline",
            safe_message="查询结果不是净下降，不能生成下降贡献率报告，请说明实际趋势。",
        )
    missing = [label for dim, label in DIMENSION_LABELS.items() if dim not in facts["dimensions"]]
    if missing:
        return ReportDecision(
            applicable=True, ok=False, error_code="report_evidence_incomplete",
            safe_message=(
                "缺少可与整体销售额精确对账的维度证据："
                + "、".join(missing)
                + "。请分别查询 month + 对应维度 + SUM(sales) AS total_sales；"
                  "每个月和分组都要完整，且不得截断。"
            ),
        )
    return ReportDecision(applicable=True, ok=True, answer=_render(facts))
