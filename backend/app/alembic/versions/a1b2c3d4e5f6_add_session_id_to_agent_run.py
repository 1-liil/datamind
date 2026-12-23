"""add session_id to agent_run for multi-turn memory

Revision ID: a1b2c3d4e5f6
Revises: fd336e0c9993
Create Date: 2026-12-23 11:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "a1b2c3d4e5f6"
down_revision = "fd336e0c9993"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "agent_run",
        sa.Column("session_id", sa.Uuid(), nullable=True),
    )
    op.create_index(
        op.f("ix_agent_run_session_id"),
        "agent_run",
        ["session_id"],
        unique=False,
    )


def downgrade():
    op.drop_index(op.f("ix_agent_run_session_id"), table_name="agent_run")
    op.drop_column("agent_run", "session_id")
