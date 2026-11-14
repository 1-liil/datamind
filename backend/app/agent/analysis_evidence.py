"""从已成功执行的 SQL 结果中计算销售额对比证据（V1）。

范围：接受长表形式的两个月 SUM(sales) 汇总结果：
  {month: 'YYYY-MM', total_sales: number}
  {month: 'YYYY-MM', region/category/channel: str, total_sales: number}

只在证据完整且各维度能与总额对账时输出结果；不执行 SQL、不使用 LLM。
任何不符合条件的查询都被忽略，不对缺失结果补零或猜测。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

CENTS = Decimal("0.01")
PCT = Decimal("0.01")
DIMENSIONS = ("region", "category", "channel")
MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
# 避免把明细行中名为 total_sales 的字段误认成聚合结果。
SUM_SALES_RE = re.compile(r"\bSUM\s*\(\s*(?:\w+\.)?\"?sales\"?\s*\)", re.I)


def _amount(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            return None
        return result.quantize(CENTS, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _money(value: Decimal) -> str:
    return f"{value.quantize(CENTS, rounding=ROUND_HALF_UP):.2f}"


def _percentage(numerator: Decimal, denominator: Decimal) -> str | None:
    if denominator == 0:
        return None
    return _money((numerator * 100 / denominator).quantize(PCT, rounding=ROUND_HALF_UP))


def _extract(item: dict[str, Any], dimension: str | None) -> dict[tuple[str, str], Decimal] | None:
    """提取一个完整查询结果；dimension=None 对应全表月度汇总。"""
    if item.get("truncated") is True:
        return None
    sql = item.get("sql")
    if not isinstance(sql, str) or not SUM_SALES_RE.search(sql):
        return None
    rows = item.get("rows")
    if not isinstance(rows, list) or not rows:
        return None
    count = item.get("row_count")
    if isinstance(count, int) and count != len(rows):
        return None
    if isinstance(count, bool):
        return None

    extracted: dict[tuple[str, str], Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        month = row.get("month")
        if not isinstance(month, str) or not MONTH_RE.fullmatch(month):
            return None
        if "total_sales" not in row:
            return None
        # 一个查询中不能同时包含多个维度，否则可能发生交叉维度误用。
        present_dimensions = [key for key in DIMENSIONS if key in row]
        if dimension is None:
            if present_dimensions:
                return None
            label = "_overall"
        else:
            if present_dimensions != [dimension]:
                return None
            label = row.get(dimension)
            if not isinstance(label, str) or not label.strip():
                return None

        value = _amount(row["total_sales"])
        if value is None:
            return None
        key = (month, label)
        if key in extracted:
            return None
        extracted[key] = value
    return extracted


def build_sales_comparison_evidence(
    query_history: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """返回可核验的数值证据；不符合两个月销售额场景时返回 None。

    输出的金额、百分比均为**字符串**，保留两位小数，避免再次引入浮点误差。
    """
    if not isinstance(query_history, list):
        return None

    overall: dict[tuple[str, str], Decimal] | None = None
    overall_index: int | None = None
    for index, item in enumerate(query_history):
        if not isinstance(item, dict):
            continue
        values = _extract(item, None)
        if values and len(values) == 2 and len({m for m, _ in values}) == 2:
            overall, overall_index = values, index

    if overall is None:
        return None

    months = sorted(m for m, _ in overall)
    old_month, new_month = months
    old_total = overall[(old_month, "_overall")]
    new_total = overall[(new_month, "_overall")]
    change = new_total - old_total
    net_decline = old_total - new_total

    evidence: dict[str, Any] = {
        "kind": "two_month_sales_comparison",
        "periods": months,
        "overall": {
            "previous_sales": _money(old_total),
            "current_sales": _money(new_total),
            "change_amount": _money(change),
            "change_percent": _percentage(change, old_total),
        },
        "dimensions": {},
        "source_query_index": overall_index,
        "units": {"amount": "与 sales 字段相同", "percent": "%"},
    }

    for dimension in DIMENSIONS:
        # 如同一维度出现多次，选择最新一份能完整对账的证据。
        selected = None
        selected_index = None
        for index, item in enumerate(query_history):
            if not isinstance(item, dict):
                continue
            data = _extract(item, dimension)
            if not data or {m for m, _ in data} != set(months):
                continue
            labels = {label for _, label in data}
            # 不猜测缺失类别的销售额是 0；要求每个分组在两个期间均有结果。
            if any((month, label) not in data for label in labels for month in months):
                continue
            # 两个月的每个分组之和必须与整体汇总精确对账。
            if any(sum(data[(month, label)] for label in labels) != overall[(month, "_overall")]
                   for month in months):
                continue
            selected, selected_index = data, index

        if selected is None:
            continue

        labels = {label for _, label in selected}
        groups = []
        for label in labels:
            previous = selected[(old_month, label)]
            current = selected[(new_month, label)]
            delta = current - previous
            groups.append({
                "name": label,
                "previous_sales": _money(previous),
                "current_sales": _money(current),
                "change_amount": _money(delta),
                "change_percent": _percentage(delta, previous),
                # 正贡献代表拉低总额，负贡献代表抵消下降。
                "net_decline_contribution_percent": (
                    _percentage(-delta, net_decline) if net_decline > 0 else None
                ),
            })
        groups.sort(key=lambda g: (Decimal(g["change_amount"]), g["name"]))
        # 只有实际下降的组才能称为“下降贡献最大”。
        declining = [g for g in groups if Decimal(g["change_amount"]) < 0]
        evidence["dimensions"][dimension] = {
            "groups": groups,
            "largest_decline": declining[0]["name"] if declining else None,
            "reconciled_to_overall": True,
            "source_query_index": selected_index,
        }

    return evidence
