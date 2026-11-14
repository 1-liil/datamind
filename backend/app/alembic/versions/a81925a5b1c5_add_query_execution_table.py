
"""add query execution table

Revision ID: a81925a5b1c5
Revises: b82df14ac690
"""

from alembic import op
import sqlalchemy as sa


revision = "a81925a5b1c5"
down_revision = "b82df14ac690"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "query_execution",

        sa.Column(
            "id",
            sa.Uuid(),
            nullable=False,
        ),

        sa.Column(
            "dataset_id",
            sa.Uuid(),
            nullable=False,
        ),

        sa.Column(
            "user_id",
            sa.Uuid(),
            nullable=False,
        ),

        sa.Column(
            "question",
            sa.String(length=4000),
            nullable=False,
        ),

        sa.Column(
            "generated_sql",
            sa.String(),
            nullable=True,
        ),

        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
        ),

        sa.Column(
            "total_duration_ms",
            sa.Integer(),
            nullable=True,
        ),

        sa.Column(
            "row_count",
            sa.Integer(),
            nullable=True,
        ),

        sa.Column(
            "error_message",
            sa.String(),
            nullable=True,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
        ),

        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["dataset.id"],
            ondelete="CASCADE",
        ),

        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            ondelete="CASCADE",
        ),

        sa.PrimaryKeyConstraint("id"),
    )

    op.create_index(
        "ix_query_execution_dataset_id",
        "query_execution",
        ["dataset_id"],
    )

    op.create_index(
        "ix_query_execution_user_id",
        "query_execution",
        ["user_id"],
    )

    op.create_index(
        "ix_query_execution_status",
        "query_execution",
        ["status"],
    )

    op.create_index(
        "ix_query_execution_created_at",
        "query_execution",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_query_execution_created_at",
        table_name="query_execution",
    )

    op.drop_index(
        "ix_query_execution_status",
        table_name="query_execution",
    )

    op.drop_index(
        "ix_query_execution_user_id",
        table_name="query_execution",
    )

    op.drop_index(
        "ix_query_execution_dataset_id",
        table_name="query_execution",
    )

    op.drop_table("query_execution")
