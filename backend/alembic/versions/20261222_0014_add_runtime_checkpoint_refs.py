"""Store exact LangGraph recovery references per run and namespace."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0014"
down_revision = "20261222_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_checkpoint_refs",
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runtime_runs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("checkpoint_ns", sa.Text(), primary_key=True),
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_id", sa.Text(), nullable=False),
        sa.CheckConstraint("thread_id <> '' AND checkpoint_id <> ''"),
    )


def downgrade() -> None:
    op.drop_table("runtime_checkpoint_refs")