
"""DataMind Agent - 真实数据库工具。

复用现有的数据集权限、SQL 安全校验和只读执行器。
"""

import logging
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import inspect
from sqlmodel import Session, select

from app.agent.orchestrator import ToolResult
from app.core.multi_table_guard import (
    UnsafeMultiTableSQL,
    validate_multi_table_sql,
)
from app.core.sql_guard import UnsafeSQL, validate_sql
from app.models import Dataset, User
from app.schema import DEFAULT_STRATEGY, build_dataset_schema, retrieve


logger = logging.getLogger(__name__)


class DatasetAgentTools:
    def __init__(
        self,
        *,
        dataset_id: UUID,
        session: Session,
        current_user: User,
        retrieval_strategy: str = DEFAULT_STRATEGY,
    ):
        self.dataset_id = dataset_id
        self.session = session
        self.current_user = current_user
        # "full" by default: it scored highest on both dev (99.1%) and frozen
        # (80.9%), while truncated retrieval was lower. Other strategies exist
        # for experiments and must be opted into.
        self.retrieval_strategy = retrieval_strategy
        self.last_retrieval: dict | None = None
        # Request-scoped schema, reused by the repair hints.
        self._dataset_schema = None

    def _load_dataset(self) -> Dataset | None:
        """只允许访问当前用户自己的数据集。"""
        return self.session.exec(
            select(Dataset).where(
                Dataset.id == self.dataset_id,
                Dataset.owner_id == self.current_user.id,
            )
        ).first()

    def get_schema(self, question: str = "") -> ToolResult:
        """Read the dataset's real structure and rank it against `question`.

        Authorization comes first: `build_dataset_schema` only reads tables the
        caller may access, so retrieval cannot surface another dataset's objects.
        With a single table (the common case) retrieval is a documented no-op and
        the full DDL is returned unchanged.
        """

        try:
            dataset = self._load_dataset()

            if dataset is None:
                return ToolResult(
                    ok=False,
                    error_code="dataset_unavailable",
                    safe_message="数据集不存在或无权访问",
                )

            if dataset.status != "ready":
                return ToolResult(
                    ok=False,
                    error_code="dataset_not_ready",
                    safe_message="数据集尚未导入完成",
                )

            table_name = f"ds_{dataset.id.hex}"
            schema = build_dataset_schema(
                self.session.connection(),
                dataset_id=str(dataset.id),
                schema="analytics",
                table_name=table_name,
            )

            primary = schema.tables.get(table_name)
            if not schema.tables or primary is None or not primary.columns:
                return ToolResult(
                    ok=False,
                    error_code="schema_failed",
                    safe_message="分析数据表不存在",
                )

            self._dataset_schema = schema
            result = retrieve(schema, question, strategy=self.retrieval_strategy)
            self.last_retrieval = result.as_trace()

            return ToolResult(
                ok=True,
                data={
                    "table": f"analytics.{table_name}",
                    "table_name": table_name,
                    "columns": [
                        {"name": c.name, "type": c.pg_type}
                        for c in primary.columns
                    ],
                    # Rich context for the planner: DDL plus discovered relations.
                    "context": result.context,
                    "tables": result.tables,
                    "relations": result.relations,
                    "retrieval": result.as_trace(),
                    "multi_table": len(schema.tables) > 1 or bool(schema.relations),
                },
            )

        except Exception:
            logger.exception("Agent get_schema failed")
            return ToolResult(
                ok=False,
                error_code="schema_failed",
                safe_message="读取表结构失败",
            )

    def execute_sql(self, sql: str) -> ToolResult:
        """通过已有安全执行器运行 SQL。"""

        # 1. 再次检查数据集权限和真实 Schema
        schema_result = self.get_schema()

        if not schema_result.ok:
            return schema_result

        schema = schema_result.data

        # 2. 与原有 /query 接口保持相同的输入长度限制
        if not sql.strip() or len(sql) > 3000:
            return ToolResult(
                ok=False,
                error_code="validation_failed",
                safe_message="SQL 为空或超过长度限制",
            )

        # 3. 先进行独立的安全检查
        # 用于明确区分：安全拒绝和数据库执行错误
        #
        # One table -> the original single-table guard, byte-for-byte behaviour.
        # Several tables -> the multi-table guard, authorized by the same
        # request-scoped schema that retrieval used. Either way this runs again
        # after every repair, so a rewritten SQL cannot skip the checks its
        # first version failed.
        presanitized: str | None = None
        multi_table = bool(schema.get("multi_table"))

        if multi_table:
            guard_schema = build_dataset_schema(
                self.session.connection(),
                dataset_id=str(self.dataset_id),
                schema="analytics",
                table_name=schema["table_name"],
            )
            try:
                decision = validate_multi_table_sql(
                    sql, guard_schema.authorized_map(),
                    allowed_schema="analytics",
                )
                presanitized = decision.rewritten_sql
            except UnsafeMultiTableSQL as exc:
                rejection = self._guard_rejection(exc.code, exc.detail, guard_schema)
                rejection.data = {"_schema": guard_schema}
                return rejection
            except Exception:
                logger.exception("Agent multi-table validation failed")
                return ToolResult(
                    ok=False,
                    error_code="validation_failed",
                    safe_message="SQL 校验失败",
                )
        else:
            allowed_columns = {
                column["name"]
                for column in schema["columns"]
            }

            try:
                validate_sql(
                    sql=sql,
                    table_name=schema["table_name"],
                    allowed_columns=allowed_columns,
                )
            except UnsafeSQL as exc:
                # The SQL guard stays authoritative. Only syntactic/schema
                # mistakes get a bounded chance to be rewritten by the Planner.
                reason = str(exc)
                repairable = reason.startswith((
                    "Unsupported SQL operation:",
                    "Unknown column:",
                    "Invalid SQL syntax",
                ))
                if repairable:
                    return ToolResult(
                        ok=False,
                        error_code="sql_rewrite_required",
                        safe_message=(
                            f"SQL 不符合当前允许的查询语法：{reason[:100]}。"
                            "请仅使用当前表的单表 SELECT、GROUP BY、"
                            "SUM、COUNT、WHERE、ORDER BY 等支持的语法重写；"
                            "不要使用 CASE、JOIN、WITH、窗口函数。"
                        ),
                    )
                # Explicit security rejections remain non-retryable.
                return ToolResult(
                    ok=False,
                    error_code="validation_failed",
                    safe_message="SQL 违反当前安全访问规则，已拒绝",
                )
            except Exception:
                logger.exception("Agent SQL validation failed")
                return ToolResult(
                    ok=False,
                    error_code="validation_failed",
                    safe_message="SQL 校验失败",
                )

        # 4. 复用已有 SQL 执行代码
        # 暂时在这里导入，避免未来 API 引入工具时产生循环导入
        from app.api.routes.datasets import (
            SQLQueryRequest,
            _run_sql_query,
        )

        try:
            result = _run_sql_query(
                dataset_id=self.dataset_id,
                request=SQLQueryRequest(sql=sql),
                session=self.session,
                current_user=self.current_user,
                presanitized_sql=presanitized,
            )

        except HTTPException as exc:
            if exc.status_code in (403, 404, 409):
                return ToolResult(
                    ok=False,
                    error_code="dataset_unavailable",
                    safe_message="数据集不可访问或不可查询",
                )

            if exc.status_code == 400:
                return ToolResult(
                    ok=False,
                    error_code="execution_failed",
                    safe_message=(
                        "SQL 查询未成功，请检查字段、"
                        "数据类型和查询表达式"
                    ),
                )

            return ToolResult(
                ok=False,
                error_code="tool_failed",
                safe_message="SQL 查询服务暂不可用",
            )

        except Exception:
            logger.exception("Agent SQL execution failed")
            return ToolResult(
                ok=False,
                error_code="tool_failed",
                safe_message="数据库工具内部错误",
            )

        # 5. 限制反馈给模型的数据量
        rows = result.get("rows", [])

        if not isinstance(rows, list):
            return ToolResult(
                ok=False,
                error_code="tool_failed",
                safe_message="查询结果格式异常",
            )

        return ToolResult(
            ok=True,
            data={
                "executed_sql": result.get("executed_sql"),
                "row_count": result.get("row_count"),
                "rows": rows[:100],
                "truncated": (
                    bool(result.get("truncated", False))
                    or len(rows) > 100
                    or (
                        type(result.get("row_count")) is int
                        and result["row_count"] > len(rows)
                    )
                ),
            },
        )

    # ---------------------------------------------------------------- helpers
    def _guard_rejection(self, code: str, detail: str,
                         schema: object | None = None) -> ToolResult:
        """Map a guard code to a retryable or terminal tool error.

        Retryable: rewritable problems (missing column, syntax, unsupported
        shape). Terminal: anything security-related - retrying those is how a
        guard ends up being laundered into an answer.
        """
        # Rewritable: the planner can fix these by looking at the schema again.
        # Everything else (including any unauthorized_* access) is terminal:
        # a permission violation is never something to "try again" at.
        repairable = {
            "unknown_column", "unknown_table_alias", "syntax_error",
            "unqualified_table", "no_table_reference",
        }
        # The multi-table guard reports a misspelled column and a real but
        # unauthorized column with the same code. A column that exists NOWHERE
        # in this dataset is a typo the planner can fix; a column that exists on
        # another table is an authorization problem and must terminate.
        if code == "unauthorized_column" and schema is not None:
            known = getattr(schema, "column_lookup", None)
            if callable(known):
                if detail.lower() not in known():
                    code = "unknown_column"
        if code in repairable:
            return ToolResult(
                ok=False,
                error_code="sql_rewrite_required",
                safe_message=(
                    f"SQL 未通过校验（{code}）：{detail[:120]}。"
                    "请只使用当前数据集中已授权的表与字段重写。"
                ),
            )
        return ToolResult(
            ok=False,
            error_code="validation_failed",
            safe_message=f"SQL 违反当前安全访问规则（{code}），已拒绝",
        )
