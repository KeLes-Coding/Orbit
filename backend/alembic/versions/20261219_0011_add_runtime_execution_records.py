"""add runtime execution records

Revision ID: 20261219_0011
Revises: 20260509_0010
Create Date: 2026-12-19 21:08:32.297882
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261219_0011"
down_revision: str | None = "20260509_0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "runtime_turns",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("input_message_id", sa.Uuid(), nullable=True),
        sa.Column("source_turn_id", sa.Uuid(), nullable=True),
        sa.Column("root_run_id", sa.Uuid(), nullable=False),
        sa.Column("trigger", sa.String(), nullable=False),
        sa.Column("input", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("budget", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("revision", sa.BigInteger(), server_default="1", nullable=False),
        sa.Column("through_seq", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint("trigger IN ('chat', 'api', 'schedule')"),
        sa.CheckConstraint("revision > 0 AND through_seq >= 0"),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["input_message_id"],
            ["messages.id"],
        ),
        sa.ForeignKeyConstraint(["source_turn_id"], ["runtime_turns.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "id"),
    )
    op.create_index(
        "ix_turn_active",
        "runtime_turns",
        ["user_id", "conversation_id"],
        unique=False,
        postgresql_where=sa.text("closed_at IS NULL"),
    )
    op.create_table(
        "runtime_command_receipts",
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("command_id", sa.Uuid(), nullable=False),
        sa.Column("request_digest", sa.String(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("response", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["principal_id", "turn_id"],
            ["runtime_turns.user_id", "runtime_turns.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("principal_id", "command_id"),
    )
    op.create_index("ix_receipt_turn", "runtime_command_receipts", ["turn_id"], unique=False)
    op.create_table(
        "runtime_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("agent_revision", sa.String(), nullable=False),
        sa.Column("parent_run_id", sa.Uuid(), nullable=True),
        sa.Column("parent_step_id", sa.Uuid(), nullable=True),
        sa.Column("failure_policy", sa.String(), nullable=True),
        sa.Column("status", sa.String(), server_default="pending", nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("error", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint(
            "(parent_run_id IS NULL AND parent_step_id IS NULL AND failure_policy IS NULL) OR (parent_run_id IS NOT NULL AND parent_run_id <> id AND parent_step_id IS NOT NULL AND failure_policy IS NOT NULL AND failure_policy IN ('required','best_effort'))"
        ),
        sa.CheckConstraint(
            "status IN ('pending','running','waiting','interrupted','cancelling','completed','failed','cancelled')"
        ),
        sa.ForeignKeyConstraint(
            ["turn_id", "parent_run_id"],
            ["runtime_runs.turn_id", "runtime_runs.id"],
        ),
        sa.ForeignKeyConstraint(["turn_id"], ["runtime_turns.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("parent_step_id"),
        sa.UniqueConstraint("turn_id", "id"),
    )
    op.create_index(
        "uq_run_root",
        "runtime_runs",
        ["turn_id"],
        unique=True,
        postgresql_where=sa.text("parent_run_id IS NULL"),
    )
    op.create_table(
        "runtime_steps",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("call_key", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("iteration", sa.BigInteger(), nullable=True),
        sa.Column("caused_by_step_id", sa.Uuid(), nullable=True),
        sa.Column("tool_call_id", sa.String(), nullable=True),
        sa.Column("status", sa.String(), server_default="pending", nullable=False),
        sa.Column("input_summary", sa.String(), nullable=True),
        sa.Column("output_summary", sa.String(), nullable=True),
        sa.Column("error", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint(
            "(caused_by_step_id IS NULL AND tool_call_id IS NULL) OR (caused_by_step_id IS NOT NULL AND tool_call_id IS NOT NULL AND kind <> 'model' AND iteration IS NOT NULL)"
        ),
        sa.CheckConstraint("iteration > 0 AND (kind <> 'model' OR iteration IS NOT NULL)"),
        sa.CheckConstraint("kind IN ('model','tool','delegate')"),
        sa.CheckConstraint(
            "status IN ('pending','running','waiting','retrying','completed','failed','cancelled')"
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "caused_by_step_id"],
            ["runtime_steps.run_id", "runtime_steps.id"],
        ),
        sa.ForeignKeyConstraint(["run_id"], ["runtime_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("caused_by_step_id", "tool_call_id"),
        sa.UniqueConstraint("run_id", "call_key"),
        sa.UniqueConstraint("run_id", "id"),
    )
    op.create_table(
        "runtime_events",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("step_id", sa.Uuid(), nullable=True),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("seq > 0 AND (seq = 1) = (type = 'turn.created')"),
        sa.CheckConstraint("step_id IS NULL OR run_id IS NOT NULL"),
        sa.ForeignKeyConstraint(
            ["run_id", "step_id"],
            ["runtime_steps.run_id", "runtime_steps.id"],
        ),
        sa.ForeignKeyConstraint(
            ["turn_id", "run_id"],
            ["runtime_runs.turn_id", "runtime_runs.id"],
        ),
        sa.ForeignKeyConstraint(["turn_id"], ["runtime_turns.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id"),
        sa.UniqueConstraint("turn_id", "seq"),
    )
    op.create_table(
        "runtime_step_attempts",
        sa.Column("step_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(), server_default="running", nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.BigInteger(), nullable=True),
        sa.Column("result_ref", sa.String(), nullable=True),
        sa.Column("error", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("usage", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint("(status = 'running') = (finished_at IS NULL)"),
        sa.CheckConstraint("status IN ('running','completed','failed','cancelled','unknown')"),
        sa.CheckConstraint("attempt > 0"),
        sa.ForeignKeyConstraint(["step_id"], ["runtime_steps.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("step_id", "attempt"),
    )
    op.create_index(
        "uq_attempt_open",
        "runtime_step_attempts",
        ["step_id"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    op.create_foreign_key(
        "fk_turn_root",
        "runtime_turns",
        "runtime_runs",
        ["id", "root_run_id"],
        ["turn_id", "id"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.create_foreign_key(
        "fk_run_delegate",
        "runtime_runs",
        "runtime_steps",
        ["parent_run_id", "parent_step_id"],
        ["run_id", "id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_run_delegate", "runtime_runs", type_="foreignkey")
    op.drop_constraint("fk_turn_root", "runtime_turns", type_="foreignkey")
    op.drop_index(
        "uq_attempt_open",
        table_name="runtime_step_attempts",
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    op.drop_table("runtime_step_attempts")
    op.drop_table("runtime_events")
    op.drop_table("runtime_steps")
    op.drop_index(
        "uq_run_root", table_name="runtime_runs", postgresql_where=sa.text("parent_run_id IS NULL")
    )
    op.drop_table("runtime_runs")
    op.drop_index("ix_receipt_turn", table_name="runtime_command_receipts")
    op.drop_table("runtime_command_receipts")
    op.drop_index(
        "ix_turn_active", table_name="runtime_turns", postgresql_where=sa.text("closed_at IS NULL")
    )
    op.drop_table("runtime_turns")
