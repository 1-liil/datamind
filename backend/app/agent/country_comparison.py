"""Two-month country sales evidence from complete, successful SQL aggregates.

This module never executes SQL or calls a model. An absent country/month pair is
zero only when both complete aggregate results reconcile to the overall totals.
It does not imply unobserved countries or unsampled business periods have zero sales.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from app.agent.analysis_evidence import _amount, _money, _percentage, SUM_SALES_RE, MONTH_RE

_GROUP_RE = re.compile(r"\bGROUP\s+BY\b", re.IGNORECASE)


def _records(item: dict[str, Any], kind: str) -> dict[tuple[str, str], Decimal] | None:
    if item.get("truncated") is True:
        return None
    sql = item.get("sql")
    if not isinstance(sql, str) or not SUM_SALES_RE.search(sql) or not _GROUP_RE.search(sql):
        return None
    rows = item.get("rows")
    n = item.get("row_count")
    if not isinstance(rows, list) or not rows or type(n) is not int or n != len(rows):
        return None
    values: dict[tuple[str, str], Decimal] = {}
    for row in rows:
        if not isinstance(row, dict) or "total_sales" not in row:
            return None
        month = row.get("month")
        if not isinstance(month, str) or not MONTH_RE.fullmatch(month):
            return None
        if kind == "overall":
            # Do not mistake a multi-dimension query for the overall monthly total.
            if any(k in row for k in ("region", "category", "channel", "country")):
                return None
            label = "_overall"
        else:
            if any(k in row for k in ("region", "category", "channel")):
                return None
            label = row.get("country")
            if not isinstance(label, str) or not label.strip():
                return None
        amount = _amount(row["total_sales"])
        if amount is None:
            return None
        key = (month, label)
        if key in values:
            return None
        values[key] = amount
    return values


def build_country_comparison_facts(history: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return checked country ranking and totals, or None if any evidence is incomplete.

    This narrow V1 accepts exactly two months with SUM(sales) grouped by month,
    and a complete SUM(sales) grouped by country and month.
    """
    if not isinstance(history, list):
        return None
    overall = None
    overall_index = None
    for index, item in enumerate(history):
        if not isinstance(item, dict):
            continue
        values = _records(item, "overall")
        if values and len(values) == 2 and len({month for month, _ in values}) == 2:
            overall, overall_index = values, index
    if not overall:
        return None
    before, after = sorted(month for month, _ in overall)
    old_total = overall[(before, "_overall")]
    new_total = overall[(after, "_overall")]

    selected = None
    selected_index = None
    for index, item in enumerate(history):
        if not isinstance(item, dict):
            continue
        data = _records(item, "country")
        if not data or {month for month, _ in data} != {before, after}:
            continue
        # All returned country/month groups must match total revenue for each month.
        if any(
            sum(amount for (m, _), amount in data.items() if m == month) != total
            for month, total in ((before, old_total), (after, new_total))
        ):
            continue
        selected, selected_index = data, index
    if not selected:
        return None

    labels = sorted({label for _, label in selected})
    countries = []
    for label in labels:
        old = selected.get((before, label), Decimal("0.00"))
        new = selected.get((after, label), Decimal("0.00"))
        delta = new - old
        countries.append({
            "country": label,
            "previous_sales": _money(old),
            "current_sales": _money(new),
            "change_amount": _money(delta),
            "change_percent": _percentage(delta, old),
            "decrease_amount": _money(-delta) if delta < 0 else "0.00",
        })
    # Exact arithmetic before sorting; negative delta indicates a decrease.
    decreasing = sorted(
        (x for x in countries if Decimal(x["change_amount"]) < 0),
        key=lambda x: (Decimal(x["change_amount"]), x["country"]),
    )
    delta_total = new_total - old_total
    return {
        "kind": "two_month_country_sales_comparison",
        "periods": [before, after],
        "overall": {
            "previous_sales": _money(old_total),
            "current_sales": _money(new_total),
            "change_amount": _money(delta_total),
            "change_percent": _percentage(delta_total, old_total),
        },
        "country_group_count": len(labels),
        "declining_country_count": len(decreasing),
        "largest_decline_country": decreasing[0]["country"] if decreasing else None,
        "top_5_declining_countries": decreasing[:5],
        "source_query_indices": [overall_index, selected_index],
        "reconciled_to_overall": True,
        "units": {"amount": "与 sales 字段相同", "percent": "%"},
    }
