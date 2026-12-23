from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Turn(Base):
    __tablename__ = "runtime_turns"
    __table_args__ = (
        UniqueConstraint("user_id", "id"),
        ForeignKeyConstraint(
            ["id", "root_run_id"],
            ["runtime_runs.turn_id", "runtime_runs.id"],
            name="fk_turn_root",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint("trigger IN ('chat', 'api', 'schedule')"),
        CheckConstraint("revision > 0 AND through_seq >= 0"),
        CheckConstraint(
            "lease_generation >= 0 AND ((lease_owner IS NULL AND lease_expires_at IS NULL) OR "
            "(lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_generation > 0))",
            name="ck_turn_lease",
        ),
        Index("ix_turn_lease", "user_id", "lease_expires_at",
              postgresql_where=text("lease_expires_at IS NOT NULL")),
        Index(
            "ix_turn_active",
            "user_id",
            "conversation_id",
            postgresql_where=text("closed_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    conversation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE")
    )
    input_message_id: Mapped[UUID | None] = mapped_column(ForeignKey("messages.id"))
    source_turn_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("runtime_turns.id", ondelete="SET NULL")
    )
    root_run_id: Mapped[UUID]
    trigger: Mapped[str]
    input: Mapped[dict] = mapped_column(JSONB)
    budget: Mapped[dict] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(BigInteger, server_default="1")
    through_seq: Mapped[int] = mapped_column(BigInteger, server_default="0")
    lease_owner: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_generation: Mapped[int] = mapped_column(BigInteger, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSONB)


class RuntimeOutbox(Base):
    __tablename__ = "runtime_outbox"
    __table_args__ = (Index("ix_runtime_outbox_ready", "created_at", "turn_id"),)

    turn_id: Mapped[UUID] = mapped_column(
        ForeignKey("runtime_turns.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Run(Base):
    __tablename__ = "runtime_runs"
    __table_args__ = (
        UniqueConstraint("turn_id", "id"),
        UniqueConstraint("parent_step_id"),
        Index(
            "uq_run_root", "turn_id", unique=True, postgresql_where=text("parent_run_id IS NULL")
        ),
        ForeignKeyConstraint(
            ["turn_id", "parent_run_id"], ["runtime_runs.turn_id", "runtime_runs.id"]
        ),
        ForeignKeyConstraint(
            ["parent_run_id", "parent_step_id"],
            ["runtime_steps.run_id", "runtime_steps.id"],
            name="fk_run_delegate",
            use_alter=True,
        ),
        CheckConstraint(
            "(parent_run_id IS NULL AND parent_step_id IS NULL AND failure_policy IS NULL) OR "
            "(parent_run_id IS NOT NULL AND parent_run_id <> id AND parent_step_id IS NOT NULL "
            "AND failure_policy IS NOT NULL AND failure_policy IN ('required','best_effort'))"
        ),
        CheckConstraint(
            "status IN ('pending','running','waiting','interrupted','cancelling',"
            "'completed','failed','cancelled')"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    turn_id: Mapped[UUID] = mapped_column(ForeignKey("runtime_turns.id", ondelete="CASCADE"))
    agent_id: Mapped[str]
    agent_revision: Mapped[str]
    parent_run_id: Mapped[UUID | None]
    parent_step_id: Mapped[UUID | None]
    failure_policy: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="pending")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None]
    error: Mapped[dict | None] = mapped_column(JSONB)


class RuntimeOutput(Base):
    __tablename__ = "runtime_outputs"

    message_id: Mapped[UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runtime_runs.id", ondelete="CASCADE"), index=True)


class CheckpointRef(Base):
    __tablename__ = "runtime_checkpoint_refs"
    __table_args__ = (CheckConstraint("thread_id <> '' AND checkpoint_id <> ''"),)

    run_id: Mapped[UUID] = mapped_column(ForeignKey("runtime_runs.id", ondelete="CASCADE"), primary_key=True)
    checkpoint_ns: Mapped[str] = mapped_column(Text, primary_key=True)
    thread_id: Mapped[str] = mapped_column(Text)
    checkpoint_id: Mapped[str] = mapped_column(Text)


class Step(Base):
    __tablename__ = "runtime_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "id"),
        UniqueConstraint("run_id", "call_key"),
        UniqueConstraint("caused_by_step_id", "tool_call_id"),
        ForeignKeyConstraint(
            ["run_id", "caused_by_step_id"], ["runtime_steps.run_id", "runtime_steps.id"]
        ),
        CheckConstraint("kind IN ('model','tool','delegate')"),
        CheckConstraint("iteration > 0 AND (kind <> 'model' OR iteration IS NOT NULL)"),
        CheckConstraint(
            "(caused_by_step_id IS NULL AND tool_call_id IS NULL) OR "
            "(caused_by_step_id IS NOT NULL AND tool_call_id IS NOT NULL AND kind <> 'model' "
            "AND iteration IS NOT NULL)"
        ),
        CheckConstraint(
            "status IN ('pending','running','waiting','retrying','completed','failed','cancelled')"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runtime_runs.id", ondelete="CASCADE"))
    call_key: Mapped[str] = mapped_column(Text)
    kind: Mapped[str]
    name: Mapped[str]
    iteration: Mapped[int | None] = mapped_column(BigInteger)
    caused_by_step_id: Mapped[UUID | None]
    tool_call_id: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="pending")
    input_summary: Mapped[str | None]
    output_summary: Mapped[str | None]
    error: Mapped[dict | None] = mapped_column(JSONB)


class StepAttempt(Base):
    __tablename__ = "runtime_step_attempts"
    __table_args__ = (
        CheckConstraint("attempt > 0"),
        CheckConstraint("status IN ('running','completed','failed','cancelled','unknown')"),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)"),
        Index(
            "uq_attempt_open", "step_id", unique=True, postgresql_where=text("finished_at IS NULL")
        ),
    )

    step_id: Mapped[UUID] = mapped_column(
        ForeignKey("runtime_steps.id", ondelete="CASCADE"), primary_key=True
    )
    attempt: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    status: Mapped[str] = mapped_column(server_default="running")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    result_ref: Mapped[str | None]
    error: Mapped[dict | None] = mapped_column(JSONB)
    usage: Mapped[dict | None] = mapped_column(JSONB)


class RuntimeEvent(Base):
    __tablename__ = "runtime_events"
    __table_args__ = (
        UniqueConstraint("turn_id", "seq"),
        ForeignKeyConstraint(["turn_id", "run_id"], ["runtime_runs.turn_id", "runtime_runs.id"]),
        ForeignKeyConstraint(["run_id", "step_id"], ["runtime_steps.run_id", "runtime_steps.id"]),
        CheckConstraint("seq > 0 AND (seq = 1) = (type = 'turn.created')"),
        CheckConstraint("step_id IS NULL OR run_id IS NOT NULL"),
    )

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    turn_id: Mapped[UUID] = mapped_column(ForeignKey("runtime_turns.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(BigInteger)
    run_id: Mapped[UUID | None]
    step_id: Mapped[UUID | None]
    type: Mapped[str]
    version: Mapped[int]
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(JSONB)


class RuntimeReceipt(Base):
    __tablename__ = "runtime_command_receipts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["principal_id", "turn_id"],
            ["runtime_turns.user_id", "runtime_turns.id"],
            ondelete="CASCADE",
        ),
        Index("ix_receipt_turn", "turn_id"),
    )

    principal_id: Mapped[UUID] = mapped_column(primary_key=True)
    command_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_digest: Mapped[str]
    turn_id: Mapped[UUID]
    response: Mapped[dict] = mapped_column(JSONB)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
