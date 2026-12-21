"""Persist pending root dispatches."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0012"
down_revision = "20261219_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_outbox",
        sa.Column("turn_id", sa.Uuid(), sa.ForeignKey("runtime_turns.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_runtime_outbox_ready", "runtime_outbox", ["created_at", "turn_id"])
    op.execute("""
        INSERT INTO runtime_outbox (turn_id, created_at)
        SELECT turns.id, turns.created_at
        FROM runtime_turns AS turns
        JOIN runtime_runs AS runs ON runs.id = turns.root_run_id
        WHERE turns.closed_at IS NULL AND runs.status = 'pending'
    """)


def downgrade() -> None:
    op.drop_table("runtime_outbox")