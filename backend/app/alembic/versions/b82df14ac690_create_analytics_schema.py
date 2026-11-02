
"""Create analytics schema.

Revision ID: b82df14ac690
Revises: 2e38c9af0dfa
"""

from collections.abc import Sequence

from alembic import op


# 当前迁移版本
revision: str = "b82df14ac690"

# 上一个迁移版本
down_revision: str | None = "2e38c9af0dfa"

branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """执行迁移：创建 analytics Schema。"""
    op.execute("CREATE SCHEMA analytics")


def downgrade() -> None:
    """回退迁移：删除空的 analytics Schema。"""
    op.execute("DROP SCHEMA analytics")
