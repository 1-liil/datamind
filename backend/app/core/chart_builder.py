
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import Any


def is_numeric(value: Any) -> bool:
    """判断一个值是不是有效数字。"""

    if isinstance(value, bool):
        return False

    if not isinstance(value, (int, float, Decimal)):
        return False

    return isfinite(float(value))


def build_chart(
    rows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    根据 SQL 查询结果生成图表配置。

    返回：
    - dict：支持生成图表
    - None：不适合生成图表
    """

    # 1. 数据太少或太多，暂不生成图表
    if not 2 <= len(rows) <= 30:
        return None

    columns = list(rows[0].keys())

    # 2. 找出数值列
    numeric_columns = [
        column
        for column in columns
        if all(is_numeric(row.get(column)) for row in rows)
    ]

    # 3. 找出非数值列
    category_columns = [
        column
        for column in columns
        if column not in numeric_columns
        and all(row.get(column) is not None for row in rows)
    ]

    if not numeric_columns or not category_columns:
        return None

    # 4. 选择 X 轴和 Y 轴
    x_key = category_columns[0]
    y_key = numeric_columns[0]

    # 5. 判断是否属于时间序列
    time_keywords = ("date", "time", "month", "year", "日期", "月份")

    is_time_series = any(
        keyword in x_key.lower()
        for keyword in time_keywords
    )

    chart_type = "line" if is_time_series else "bar"

    # 6. 整理图表数据
    chart_data = []

    for row in rows:
        x_value = row[x_key]
        y_value = row[y_key]

        if isinstance(x_value, (date, datetime)):
            x_value = x_value.isoformat()

        if isinstance(y_value, Decimal):
            y_value = float(y_value)

        chart_data.append({
            x_key: str(x_value),
            y_key: y_value,
        })

    # 7. 返回前端可直接使用的结构
    return {
        "type": chart_type,
        "title": f"{y_key} 按 {x_key} 统计",
        "x_key": x_key,
        "y_key": y_key,
        "data": chart_data,
    }
