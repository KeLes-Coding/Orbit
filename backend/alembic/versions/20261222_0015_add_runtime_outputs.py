"""Keep output ownership independently of event retention."""

import sqlalchemy as sa
from alembic import op

revision = "20261222_0015"
down_revision = "20261222_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_outputs",
        sa.Column("message_id", sa.Uuid(), sa.ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runtime_runs.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_runtime_outputs_run_id", "runtime_outputs", ["run_id"])
    op.execute("""
        INSERT INTO runtime_outputs (message_id, run_id)
        SELECT messages.id, outputs.run_id FROM (
            SELECT run_id, data->>'message_id' AS message_id FROM runtime_events
            WHERE type = 'message.finalized'
            UNION
            SELECT steps.run_id, substr(attempts.result_ref, 9)
            FROM runtime_step_attempts attempts
            JOIN runtime_steps steps ON steps.id = attempts.step_id
            WHERE steps.call_key = 'chat:model:1' AND attempts.result_ref LIKE 'message:%'
        ) outputs
        JOIN runtime_runs runs ON runs.id = outputs.run_id
        JOIN runtime_turns turns ON turns.id = runs.turn_id
        JOIN messages ON messages.id::text = outputs.message_id
            AND messages.conversation_id = turns.conversation_id AND messages.role = 'assistant'
    """)


def downgrade() -> None:
    op.drop_table("runtime_outputs")