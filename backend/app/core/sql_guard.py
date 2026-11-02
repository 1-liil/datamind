
"""DataMind Agent：SQL 安全校验模块。"""

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError


# 最多返回 100 行查询结果
MAX_RESULT_ROWS = 100


class UnsafeSQL(ValueError):
    """SQL 不满足当前允许的查询规则。"""


# 第一版允许的 SQL 语法节点
ALLOWED_NODES = {
    # 基本查询
    exp.Select,
    exp.From,
    exp.Table,
    exp.Identifier,
    exp.Column,
    exp.Star,
    exp.Alias,
    exp.Literal,
    exp.Boolean,
    exp.Null,

    # 聚合函数
    exp.Sum,
    exp.Count,
    exp.Avg,
    exp.Min,
    exp.Max,

    # 查询条件和排序
    exp.Where,
    exp.Group,
    exp.Order,
    exp.Ordered,
    exp.Limit,

    # 条件表达式
    exp.And,
    exp.Or,
    exp.Not,
    exp.Paren,
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Is,
    exp.Between,
    exp.In,

    # 数学运算
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.Neg,
}


def validate_sql(
    sql: str,
    table_name: str,
    allowed_columns: set[str],
) -> str:
    """验证 SQL，并返回带行数限制的查询语句。"""

    # 1. 把 SQL 字符串解析为语法树
    try:
        statements = [
            statement
            for statement in sqlglot.parse(
                sql,
                read="postgres",
            )
            if statement is not None
        ]
    except ParseError as exc:
        raise UnsafeSQL("Invalid SQL syntax") from exc

    # 2. 只能有一条 SELECT 查询
    if len(statements) != 1:
        raise UnsafeSQL("Exactly one statement is allowed")

    tree = statements[0]

    if type(tree) is not exp.Select:
        raise UnsafeSQL("Only SELECT is allowed")

    # 3. 不允许嵌套 SELECT
    if len(list(tree.find_all(exp.Select))) != 1:
        raise UnsafeSQL("Subqueries are not supported")

    # 4. 检查 SQL 语法树中的每一个节点
    for node in tree.walk():
        if node.comments:
            raise UnsafeSQL("SQL comments are not supported")

        if type(node) not in ALLOWED_NODES:
            raise UnsafeSQL(
                f"Unsupported SQL operation: {type(node).__name__}"
            )

    # 5. 只能查询当前数据集对应的分析表
    tables = list(tree.find_all(exp.Table))

    if len(tables) != 1:
        raise UnsafeSQL("Exactly one table is required")

    table = tables[0]

    if (
        table.name != table_name
        or table.db != "analytics"
        or table.catalog
        or table.args.get("alias")
    ):
        raise UnsafeSQL("Unauthorized table")

    # 6. 检查所有字段是否存在
    output_aliases = {
        item.alias
        for item in tree.expressions
        if isinstance(item, exp.Alias)
    }

    for column in tree.find_all(exp.Column):
        if column.name not in allowed_columns | output_aliases:
            raise UnsafeSQL(
                f"Unknown column: {column.name}"
            )

        if column.table not in ("", table_name):
            raise UnsafeSQL("Invalid column qualifier")

        if column.db or column.catalog:
            raise UnsafeSQL(
                "Qualified columns are not supported"
            )

    # 7. 强制限制最大返回行数
    limit_node = tree.args.get("limit")

    if limit_node is None:
        limit_value = MAX_RESULT_ROWS
    else:
        limit_expression = limit_node.expression

        if (
            not isinstance(limit_expression, exp.Literal)
            or limit_expression.is_string
            or not str(limit_expression.this).isdigit()
        ):
            raise UnsafeSQL("LIMIT must be a positive integer")

        requested_limit = int(limit_expression.this)

        if requested_limit < 1:
            raise UnsafeSQL("LIMIT must be at least 1")

        limit_value = min(
            requested_limit,
            MAX_RESULT_ROWS,
        )

    tree.set(
        "limit",
        exp.Limit(
            expression=exp.Literal.number(limit_value)
        ),
    )

    # 8. 返回经过校验的 SQL
    return tree.sql(dialect="postgres")
