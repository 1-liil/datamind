
import pytest

from app.core.sql_guard import UnsafeSQL, validate_sql


TABLE = "ds_c8c233306f5c490294e5ac44dfa10d4f"
COLUMNS = {"month", "product", "sales"}


def test_valid_aggregate():
    """正常的销售统计 SQL 应当通过。"""

    sql = (
        f"SELECT product, SUM(sales) AS total_sales "
        f"FROM analytics.{TABLE} "
        f"GROUP BY product "
        f"ORDER BY total_sales DESC"
    )

    result = validate_sql(sql, TABLE, COLUMNS)

    assert "SUM(sales)" in result
    assert "LIMIT 100" in result


def test_limit_is_capped():
    """请求超过 100 行时，自动限制为 100。"""

    sql = f"SELECT product FROM analytics.{TABLE} LIMIT 10000"

    result = validate_sql(sql, TABLE, COLUMNS)

    assert result.upper().endswith("LIMIT 100")


@pytest.mark.parametrize(
    "sql",
    [
        # 禁止删除数据
        f"DELETE FROM analytics.{TABLE}",

        # 禁止访问系统用户表
        'SELECT * FROM public."user"',

        # 禁止使用不存在的字段
        f"SELECT salary FROM analytics.{TABLE}",

        # 禁止调用任意数据库函数
        f"SELECT pg_sleep(10) FROM analytics.{TABLE}",

        # 禁止执行多条 SQL
        "SELECT 1; SELECT 2",

        # 禁止子查询
        (
            f"SELECT * FROM "
            f"(SELECT product FROM analytics.{TABLE}) AS t"
        ),

        # 第一版禁止 JOIN
        (
            f"SELECT a.product FROM analytics.{TABLE} a "
            f"JOIN analytics.{TABLE} b ON a.product = b.product"
        ),
    ],
)
def test_unsafe_sql_is_rejected(sql):
    """不允许的 SQL 必须抛出 UnsafeSQL。"""

    with pytest.raises(UnsafeSQL):
        validate_sql(sql, TABLE, COLUMNS)
