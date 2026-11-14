
"""DataMind Agent - 真实数据库工具。

复用现有的数据集权限、SQL 安全校验和只读执行器。
"""

import logging
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import inspect
from sqlmodel import Session, select

from app.agent.orchestrator import ToolResult
from app.core.sql_guard import UnsafeSQL, validate_sql
from app.models import Dataset, User


logger = logging.getLogger(__name__)


class DatasetAgentTools:
    def __init__(
        self,
        *,
        dataset_id: UUID,
        session: Session,
        current_user: User,
    ):
        self.dataset_id = dataset_id
        self.session = session
        self.current_user = current_user

    def _load_dataset(self) -> Dataset | None:
        """只允许访问当前用户自己的数据集。"""
        return self.session.exec(
            select(Dataset).where(
                Dataset.id == self.dataset_id,
                Dataset.owner_id == self.current_user.id,
            )
        ).first()

    def get_schema(self) -> ToolResult:
        """读取当前数据集在 PostgreSQL 中的真实字段。"""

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

            # 使用经过权限验证的数据集 ID 构造表名
            table_name = f"ds_{dataset.id.hex}"
            inspector = inspect(self.session.connection())

            if not inspector.has_table(
                table_name,
                schema="analytics",
            ):
                return ToolResult(
                    ok=False,
                    error_code="schema_failed",
                    safe_message="分析数据表不存在",
                )

            columns = [
                {
                    "name": column["name"],
                    "type": str(column["type"]),
                }
                for column in inspector.get_columns(
                    table_name,
                    schema="analytics",
                )
            ]

            if not columns:
                return ToolResult(
                    ok=False,
                    error_code="schema_failed",
                    safe_message="未找到可查询的字段",
                )

            return ToolResult(
                ok=True,
                data={
                    "table": f"analytics.{table_name}",
                    "table_name": table_name,
                    "columns": columns,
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
            # The SQL guard stays authoritative. Only syntactic/schema mistakes
            # get a bounded opportunity to be rewritten by the Planner.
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
